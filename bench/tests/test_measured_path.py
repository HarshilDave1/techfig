"""Measured-path regression: the production seam must reach the SDK, not itself.

The 2026-10-20T205153Z canary failed with every cell indeterminate because the
app adapters routed the app's LLM traffic by replacing the *package attribute*
``litellm.completion``. ``transport.default_call_fn`` resolved that same
attribute, so a real dispatch called the adapter router, re-entered
``MeteredTransport.complete`` with the same dispatch id and raised
``AlreadyDispatched`` -- after the reservation had already committed budget.
That is a harness fault, not two model failures, and it is invisible to any
test that injects a ready-made ``call_fn``.

These tests keep the production ``call_fn`` and stub one level lower, at the SDK
entry point (``litellm.main.completion``), so the only thing replaced is the
network call itself. No test here reaches the network or spends money.
"""

from __future__ import annotations

import json

import pytest

MESSAGES = [{"role": "user", "content": "draw a two-box figure"}]


class _Msg:
    def __init__(self, text):
        self.content = text


class _Choice:
    def __init__(self, text):
        self.message = _Msg(text)
        self.finish_reason = "stop"


class _Usage:
    def __init__(self, prompt, completion):
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = prompt + completion
        self.prompt_tokens_details = None


class _Response:
    def __init__(self, text, prompt=120, completion=80, model="private-strong"):
        self.choices = [_Choice(text)]
        self.usage = _Usage(prompt, completion)
        self.model = model


def _stub_sdk(monkeypatch, replies):
    """Replace the network call, nothing above it. Returns the call log."""
    import litellm

    calls = []

    def stub(**kwargs):
        calls.append(kwargs)
        text, prompt, completion = replies.pop(0)
        # Echo the requested id the way a well-behaved provider does; the
        # attribution tests below deliberately return something else.
        return _Response(text, prompt, completion, model=str(kwargs.get("model") or ""))

    monkeypatch.setattr(litellm.main, "completion", stub)
    return calls


def _ledger(tmp_path, name="ledger"):
    from bench.ledger import SpendLedger

    return SpendLedger(
        tmp_path / name, initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10"
    )


# ---------------------------------------------------------------------------
# Seam
# ---------------------------------------------------------------------------


def test_seam_ignores_a_patched_package_attribute(monkeypatch, catalog, tmp_path):
    """The exact root cause: patching ``litellm.completion`` must not recurse."""
    import litellm

    def trap(**kwargs):  # pragma: no cover - only runs if the seam regresses
        raise AssertionError("metered seam called the patched package attribute")

    monkeypatch.setattr(litellm, "completion", trap)
    calls = _stub_sdk(monkeypatch, [("hello", 120, 80)])

    from bench.transport import MeteredTransport

    led = _ledger(tmp_path, "seam")
    transport = MeteredTransport(led, catalog)  # production default_call_fn
    result = transport.complete(
        "seam/one", model="private-strong", messages=MESSAGES, max_tokens=200
    )

    assert result.ok, result.error
    assert result.text == "hello"
    assert len(calls) == 1, "exactly one backend call"
    state = led.state("seam/one#a0")
    assert state["status"] == "settled" and state["usage_based"] is True
    expected = catalog.get("private-strong").cost_usd(120, 80, 0)
    assert state["charged_usd"] == pytest.approx(expected)


def test_seam_prefers_the_sdk_implementation_object(monkeypatch):
    import litellm

    from bench.transport import sdk_completion

    assert sdk_completion() is litellm.main.completion

    monkeypatch.setattr(litellm, "completion", lambda **kw: "not the sdk")
    assert sdk_completion() is litellm.main.completion


# ---------------------------------------------------------------------------
# End to end through the real app functions
# ---------------------------------------------------------------------------


def _app_adapter(led, catalog):
    from bench.adapters import AppPipelineAdapter

    return AppPipelineAdapter(led, catalog)


def test_measured_path_one_backend_call_per_stage(monkeypatch, catalog, tmp_path, static_case_dir):
    from bench.stages import Stage
    from bench.static_track import load_cases
    from bench.transport import MeteredTransport

    cases = {c.id: c for c in load_cases()}
    case = cases["oled_stack"]

    brief = json.loads((static_case_dir / "oled_stack.brief.json").read_text(encoding="utf-8"))
    spec = json.loads((static_case_dir / "oled_stack.good.json").read_text(encoding="utf-8"))

    import litellm

    original_completion = litellm.completion
    calls = _stub_sdk(
        monkeypatch,
        [
            (json.dumps(brief), 900, 300),
            (json.dumps(spec), 1400, 2200),
        ],
    )

    led = _ledger(tmp_path, "e2e")
    transport = MeteredTransport(led, catalog)  # production default_call_env?
    adapter = _app_adapter(transport, catalog)

    front_stage = Stage(role="front", model="private-strong", max_tokens=1024, effort="high")
    plan = adapter.plan("e2e", case, front_stage)

    assert plan.ok, plan.error
    assert isinstance(plan.payload, dict) and plan.payload.get("goal"), plan.payload
    assert len(calls) == 1, "front stage must make exactly one backend call"
    assert "photolith" in json.dumps(calls[0]["messages"]).lower() or calls[0]["messages"], calls[0]
    assert calls[0]["messages"][0]["role"] == "system"
    assert "plan" in calls[0]["messages"][0]["content"].lower()

    build_stage = Stage(role="builder", model="private-strong", max_tokens=4096, effort="high")
    build = adapter.build("e2e", case, plan.payload, build_stage)

    assert build.ok, build.error
    payload = build.payload or {}
    assert payload.get("spec"), payload
    assert isinstance(payload.get("app_svg"), str) and "<svg" in payload["app_svg"].lower()
    assert payload.get("app_issues") == [], payload.get("app_issues")
    assert len(calls) == 2, "front + builder, one backend call each"

    # The builder prompt really carried the app's brief and scaffolding.
    builder_prompt = json.dumps(calls[1]["messages"])
    assert "Scintillate BUILDER agent" in builder_prompt
    assert "done_when" in builder_prompt

    # Ledger: two dispatched stages, each reserved once and settled from usage.
    entries = led.entries()
    reservations = [e for e in entries if e["kind"] == "reserve"]
    settlements = [e for e in entries if e["kind"] == "settle"]
    assert len(reservations) == 2, [e["id"] for e in reservations]
    assert len(settlements) == 2
    assert led.call_count() == 2
    assert all(e["usage_based"] for e in settlements)

    model = catalog.get("private-strong")
    expected = [
        model.cost_usd(900, 300, 0),
        model.cost_usd(1400, 2200, 0),
    ]
    charged = [e["usd"] for e in settlements]
    assert charged == pytest.approx(expected), charged
    assert led.committed() == pytest.approx(sum(expected))

    # The app's module reference is restored; the real module's package
    # attribute was never rebound (only the SDK entry was stubbed by the test).
    import web.api.main as main

    assert main.litellm is litellm
    assert litellm.completion is original_completion


def test_measured_path_front_failure_makes_no_builder_call(monkeypatch, catalog, tmp_path):
    from bench.stages import Stage
    from bench.static_track import load_cases
    from bench.transport import MeteredTransport

    case = {c.id: c for c in load_cases()}["oled_stack"]
    calls = _stub_sdk(monkeypatch, [("this is prose, not a brief", 200, 60)])

    led = _ledger(tmp_path, "front-fail")
    transport = MeteredTransport(led, catalog)
    adapter = _app_adapter(transport, catalog)

    plan = adapter.plan(
        "ff", case, Stage(role="front", model="private-strong", max_tokens=512)
    )
    assert not plan.ok
    assert len(calls) == 1, "a failed front stage must not pay for a builder"
    assert led.call_count() == 1


def test_adapter_never_rebinds_the_shared_litellm_completion(
    monkeypatch, catalog, tmp_path, static_case_dir
):
    """Routing is module-local: the adapter may not touch ``litellm.completion``.

    Before the fix the adapter set the *package attribute* to its own router
    for the duration of the app call. That is process-wide state, so the
    metered seam's own SDK call resolved back into the adapter, re-entered
    ``MeteredTransport.complete`` with the same dispatch id and raised
    ``AlreadyDispatched`` after the budget had already been committed. The
    observation below happens *inside* the dispatch, where the old adapter was
    still patched.
    """
    import litellm
    import web.api.main as main

    from bench.adapters import AppPipelineAdapter
    from bench.stages import Stage
    from bench.static_track import load_cases
    from bench.transport import MeteredTransport

    case = {c.id: c for c in load_cases()}["oled_stack"]
    brief = json.loads((static_case_dir / "oled_stack.brief.json").read_text(encoding="utf-8"))

    original_completion = litellm.completion
    sdk = litellm.main.completion
    observed = []

    def stub(**kwargs):
        # In-flight assertions: the state the pre-fix adapter created here.
        observed.append(
            {
                "package_attribute_rebound": litellm.completion is not original_completion,
                "app_reference_is_shimmed": main.litellm is not litellm,
                "sdk_is_still_the_stub": litellm.main.completion is stub,
            }
        )
        return _Response(json.dumps(brief), 900, 300, model=str(kwargs.get("model") or ""))

    monkeypatch.setattr(litellm.main, "completion", stub)
    assert sdk is not stub  # the stub is installed below/above the original entry

    led = _ledger(tmp_path, "no-rebind")
    transport = MeteredTransport(led, catalog)  # production default_call_fn
    adapter = _app_adapter(transport, catalog)

    plan = adapter.plan("nr", case, Stage(role="front", model="private-strong", max_tokens=1024))

    assert plan.ok, plan.error
    assert len(observed) == 1, observed
    assert observed[0]["package_attribute_rebound"] is False, (
        "adapter rebound the shared litellm.completion during dispatch"
    )
    assert observed[0]["app_reference_is_shimmed"] is True, (
        "app traffic should route through a module-local reference, not the real package"
    )
    assert observed[0]["sdk_is_still_the_stub"] is True

    # One meter for one dispatch: reserve + settle + one attempt id, no re-entry.
    entries = led.entries()
    reservations = [e for e in entries if e["kind"] == "reserve"]
    settlements = [e for e in entries if e["kind"] == "settle"]
    assert [e["id"] for e in reservations] == ["nr/front#a0"], reservations
    assert len(settlements) == 1
    assert led.call_count() == 1

    # And nothing was left rebound once the adapter restored the module.
    assert litellm.completion is original_completion
    assert main.litellm is litellm
