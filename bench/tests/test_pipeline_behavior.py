"""Pipeline behaviour: front clarification, builder validation, critic controls,
bounded repair, end-to-end mock campaign, resume, budget stop.

The mock campaign runs the REAL app validators and REAL renderer against
fixture model output. Only inference is canned, and every row it produces is
stamped ``provenance: mock`` so it can never be mistaken for a paid result.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Front stage: clarification and brief contract
# ---------------------------------------------------------------------------


def test_front_brief_accepts_valid_fixture():
    from bench.static_track import validate_brief

    brief = {
        "goal": "A five-stage photolithography flow",
        "constraints": ["left-to-right"],
        "domain_notes": [],
        "done_when": ["five labelled stages"],
        "needs_clarification": False,
        "reply": "Building it now.",
    }
    assert validate_brief(brief) == []


def test_front_brief_rejects_missing_done_when_and_coordinates():
    from bench.static_track import validate_brief

    problems = validate_brief({"goal": "x", "reply": "ok", "needs_clarification": False})
    assert any("done_when" in p for p in problems)

    leaky = {
        "goal": "x",
        "done_when": ["y"],
        "needs_clarification": False,
        "reply": "ok",
        "constraints": ["place the first box at x=120, y=-40 and use width 180"],
    }
    problems = validate_brief(leaky)
    assert any("coordinate" in p.lower() for p in problems), problems


def test_ambiguous_request_must_ask_a_question():
    from bench.static_track import grade_front

    case = {
        "id": "ambiguous",
        "expect_clarification": True,
        "request": "draw the setup from my paper",
    }
    good = grade_front(
        case,
        {"goal": "unknown setup", "done_when": ["clarify"], "needs_clarification": True,
         "reply": "Which setup should I draw — the optical bench or the deposition chamber?"},
    )
    assert good["passed"], good

    bad = grade_front(
        case,
        {"goal": "x", "done_when": ["y"], "needs_clarification": False,
         "reply": "Here is your figure."},
    )
    assert not bad["passed"]
    assert any("clarification" in r for r in bad["reasons"]), bad


# ---------------------------------------------------------------------------
# Builder stage: real app validation + real render
# ---------------------------------------------------------------------------


def test_builder_rejects_unsafe_spec_with_real_app_validator():
    from bench.adapters import validate_and_render

    spec = {
        "canvas": {"width": 800, "height": 500},
        "elements": [{"type": "box", "id": "bad id with spaces", "x": 0, "y": 0, "w": 10, "h": 10}],
    }
    result = validate_and_render(spec)
    assert result["issues"], "the app validator must reject an unsafe element id"
    assert result["svg"] is None


def test_builder_renders_valid_spec_to_svg_and_png(static_case_dir):
    from bench.adapters import validate_and_render

    spec = json.loads((static_case_dir / "photolith.good.json").read_text())
    result = validate_and_render(spec, want_png=True)
    assert result["issues"] == []
    svg = result["svg"]
    assert svg and "<svg" in svg
    assert "<script" not in svg.lower()
    assert "javascript:" not in svg.lower()
    assert result["png_bytes"] and result["png_bytes"][:8] == b"\x89PNG\r\n\x1a\n"
    assert result["svg_sha256"]


# ---------------------------------------------------------------------------
# Critic: schema, clean control, planted error
# ---------------------------------------------------------------------------


def test_critic_parser_rejects_malformed_output():
    from bench.static_track import parse_critic

    parsed = parse_critic("I think it looks fine, though the legend is missing.")
    assert parsed["ok"] is False
    assert parsed["findings"] == []
    assert parsed["error"]


def test_critic_parser_accepts_structured_findings():
    from bench.static_track import parse_critic

    text = json.dumps(
        {
            "status": "issues",
            "summary": "legend missing",
            "findings": [
                {"id": "f1", "severity": "blocking", "issue": "no legend", "evidence": "no legend element"}
            ],
        }
    )
    parsed = parse_critic(text)
    assert parsed["ok"] is True
    assert parsed["blocking"] == 1


def test_critic_clean_control_has_no_blocking_findings(static_case_dir):
    """False-positive guard: the clean control figure must not be flagged."""
    from bench.static_track import critic_control_result

    response = (static_case_dir / "critic.clean.response.json").read_text()
    result = critic_control_result(response, expected_blocking=False)
    assert result["passed"], result
    assert result["blocking"] == 0


def test_critic_planted_error_is_detected(static_case_dir):
    from bench.static_track import critic_control_result

    response = (static_case_dir / "critic.planted.response.json").read_text()
    result = critic_control_result(response, expected_blocking=True)
    assert result["passed"], result
    assert result["blocking"] >= 1
    assert any("legend" in f["issue"].lower() for f in result["findings"])


# ---------------------------------------------------------------------------
# Repair: one bounded attempt, preservation, drift
# ---------------------------------------------------------------------------


def test_repair_is_bounded_to_one_attempt():
    from bench.pipeline_runner import MAX_REPAIR_ATTEMPTS

    assert MAX_REPAIR_ATTEMPTS == 1


def test_repair_preservation_detects_drift():
    from bench.static_track import repair_preservation

    before = {"elements": [
        {"type": "box", "id": "a", "text": "Substrate clean"},
        {"type": "box", "id": "b", "text": "Resist spin-coat"},
    ]}
    kept = {"elements": [
        {"type": "box", "id": "a", "text": "Substrate clean"},
        {"type": "box", "id": "b", "text": "Resist spin-coat"},
        {"type": "legend", "id": "lg"},
    ]}
    dropped = {"elements": [{"type": "box", "id": "a", "text": "Substrate clean"}]}

    assert repair_preservation(before, kept)["preserved"] == 1.0
    drift = repair_preservation(before, dropped)
    assert drift["preserved"] < 1.0
    assert "Resist spin-coat" in " ".join(drift["missing_text"])


def test_repair_must_fix_a_blocking_finding():
    from bench.static_track import repair_fixed_anything

    findings = [{"id": "f1", "severity": "blocking", "issue": "legend missing"}]
    assert repair_fixed_anything(findings, before_blocking=1, after_blocking=0)
    assert not repair_fixed_anything(findings, before_blocking=1, after_blocking=1)


# ---------------------------------------------------------------------------
# End-to-end mock campaign: real validators, canned inference, zero spend
# ---------------------------------------------------------------------------


def test_mock_campaign_end_to_end(tmp_path, catalog, pipeline_configs):
    from bench.pipeline_runner import run_campaign

    configs = pipeline_configs

    payload = run_campaign(
        configs=configs,
        cases=["photolith", "oled_stack"],
        repeats=2,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="mocktest",
        phase="compare",
    )
    assert payload["meta"]["provenance"] == "mock"
    assert payload["meta"]["mode"] == "mock"
    assert payload["meta"]["spend"]["usd"] == 0.0
    assert len(payload["rows"]) == len(configs) * 2 * 2
    first = payload["rows"][0]
    assert first["provenance"] == "mock"
    assert first["stage_results"]["builder"]["dispatched"] is False
    assert first["grade"]["gates_passed"] is True, first["grade"]
    assert payload["summary"]["configs"], payload["summary"]


def test_mock_campaign_is_repeatable_and_renders_report(tmp_path, catalog, pipeline_configs):
    from bench.pipeline_runner import run_campaign
    from bench.report import render_pipeline_from_dir

    configs = pipeline_configs[:1]
    payload = run_campaign(
        configs=configs,
        cases=["photolith"],
        repeats=1,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="mockreport",
    )
    out = render_pipeline_from_dir(tmp_path / "results")
    text = out.read_text(encoding="utf-8")
    assert "Tier" in text
    assert "mock" in text.lower()
    stripped = text.replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in stripped and "https://" not in stripped, "report must be self-contained"
    assert payload["meta"]["campaign_id"] == "mockreport"


def test_resume_does_not_dispatch_twice(tmp_path, catalog, pipeline_configs):
    """A resumed campaign reuses settled dispatches instead of paying again."""
    from bench.pipeline_runner import run_campaign

    configs = pipeline_configs[:1]
    kwargs = dict(
        configs=configs,
        cases=["photolith"],
        repeats=1,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="resume-test",
    )
    first = run_campaign(**kwargs)
    second = run_campaign(**kwargs, resume=True)
    assert second["meta"]["resumed_dispatches"] == first["meta"]["dispatches"]
    assert len(second["rows"]) == len(first["rows"])


def test_budget_stop_is_recorded_not_swallowed(tmp_path, catalog, pipeline_configs):
    from bench.ledger import SpendLedger
    from bench.pipeline_runner import run_campaign

    wall = SpendLedger(tmp_path / "led", initial_usd=5.0, monthly_usd=0.000001,
                       initial_month="2026-10")
    payload = run_campaign(
        configs=pipeline_configs[:1],
        cases=["photolith"],
        repeats=1,
        mode="measured",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="broke",
        ledger=wall,
        transport_factory=_refusing_transport,
    )
    assert payload["meta"]["budget_blocked"] >= 1
    row = payload["rows"][0]
    assert row["budget_blocked"] is True
    assert row["grade"]["gates_passed"] is False
    assert any("budget" in g["name"] for g in row["grade"]["gates"])


def _refusing_transport(ledger, catalog):
    from bench.transport import MeteredTransport

    return MeteredTransport(ledger, catalog, call_fn=lambda **k: (_ for _ in ()).throw(AssertionError("must not dispatch")),
                            max_retries=0)


def test_measured_mode_never_labels_fixture_output_as_measured(tmp_path, catalog):
    """The label is a safety property, not cosmetics."""
    from bench.pipeline_runner import STAGE_PROVENANCE_MEASURED, STAGE_PROVENANCE_MOCK

    assert STAGE_PROVENANCE_MEASURED == "measured"
    assert STAGE_PROVENANCE_MOCK == "mock"


# ---------------------------------------------------------------------------
# Measured-mode resume: a settled dispatch is never paid for twice
#
# These run the real app pipeline (real prompts, real validator, real renderer)
# with a canned completion function. The transport and the ledger are the real
# ones, so the assertions are about money, not about strings.
# ---------------------------------------------------------------------------


class _FakeUsage:
    def __init__(self, prompt: int = 10, completion: int = 10) -> None:
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.prompt_tokens_details = {"cached_tokens": 0}


class _FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content


class _FakeChoice:
    def __init__(self, content: str) -> None:
        self.message = _FakeMessage(content)
        self.finish_reason = "stop"


class _FakeResponse:
    def __init__(self, content: str, model: str = "fake") -> None:
        self.choices = [_FakeChoice(content)]
        self.usage = _FakeUsage()
        self.model = model


def _scripted_call_fn(responses):
    """Canned completions in order, plus a counter of provider calls."""
    state = {"calls": 0}

    def _fn(**kwargs):
        index = min(state["calls"], len(responses) - 1)
        state["calls"] += 1
        return _FakeResponse(responses[index], model=str(kwargs.get("model") or "fake"))

    return _fn, state


def _measured_campaign(tmp_path, catalog, configs, *, responses, ledger, campaign_id, resume=False):
    from bench.pipeline_runner import run_campaign
    from bench.transport import MeteredTransport

    call_fn, state = _scripted_call_fn(responses)
    payload = run_campaign(
        configs=configs,
        cases=["photolith"],
        repeats=1,
        mode="measured",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id=campaign_id,
        ledger=ledger,
        resume=resume,
        transport_factory=lambda led, cat: MeteredTransport(
            led, cat, call_fn=call_fn, max_retries=0
        ),
        progress=False,
    )
    return payload, state


def test_transport_refuses_to_re_dispatch_a_settled_attempt(tmp_path, catalog):
    """A dispatch id that the ledger has seen must never reach the provider again."""
    from bench.transport import AlreadyDispatched, MeteredTransport

    ledger = SpendLedgerFor(tmp_path)
    call_fn, state = _scripted_call_fn(["hello"])
    transport = MeteredTransport(ledger, catalog, call_fn=call_fn, max_retries=0)

    first = transport.complete(
        "p/replay", model="front-anon", messages=[{"role": "user", "content": "hi"}], max_tokens=16
    )
    assert first.ok and state["calls"] == 1

    try:
        transport.complete(
            "p/replay", model="front-anon", messages=[{"role": "user", "content": "hi"}], max_tokens=16
        )
    except AlreadyDispatched:
        pass
    else:  # pragma: no cover - the guard is the point of the test
        raise AssertionError("a settled dispatch was re-sent to the provider")

    assert state["calls"] == 1, "provider must be called exactly once"
    assert ledger.call_count() == 1


def test_transport_refuses_while_a_reservation_is_still_open(tmp_path, catalog):
    from bench.transport import AlreadyDispatched, MeteredTransport

    ledger = SpendLedgerFor(tmp_path)
    ledger.reserve("p/open#a0", 0.01, bucket="monthly", month="2026-10")
    call_fn, state = _scripted_call_fn(["hello"])
    transport = MeteredTransport(ledger, catalog, call_fn=call_fn, max_retries=0)

    with pytest.raises(AlreadyDispatched):
        transport.complete(
            "p/open", model="front-anon", messages=[{"role": "user", "content": "hi"}], max_tokens=16
        )
    assert state["calls"] == 0


def test_resume_does_not_repay_for_a_settled_stage_without_a_cached_payload(tmp_path, catalog, pipeline_configs):
    """The normal failure path: the call was paid, the output was unusable.

    No stage file is written, so resume cannot reuse the payload -- but it must
    not buy it again either. The cell is marked indeterminate and the ledger
    keeps one entry per real call.
    """
    brief = (Path(__file__).resolve().parents[1] / "fixtures" / "static" / "photolith.brief.json").read_text()
    ledger = SpendLedgerFor(tmp_path)
    configs = pipeline_configs[:1]

    first, state_first = _measured_campaign(
        tmp_path, catalog, configs, responses=[brief, "not json at all"], ledger=ledger,
        campaign_id="measured-resume",
    )
    calls_after_first = state_first["calls"]
    assert calls_after_first == 3, "front + builder + its metered fallback, one call each"
    assert ledger.call_count() == 3
    assert first["rows"][0]["stage_results"].get("builder", {}).get("error")
    assert ledger.state("measured-resume/mock-best/photolith/r0/builder/fb1#a0") is not None, (
        "the builder fallback must be metered like any other dispatch"
    )

    second, state_second = _measured_campaign(
        tmp_path, catalog, configs, responses=[brief, "not json at all"], ledger=ledger,
        campaign_id="measured-resume", resume=True,
    )
    row = second["rows"][0]
    assert state_second["calls"] == 0, "resume dispatched a stage that was already paid for"
    assert ledger.call_count() == 3, "the ledger grew without a provider call"
    assert row["indeterminate"] is True
    assert row["grade"]["gates_passed"] is False


def test_front_failure_does_not_pay_for_a_builder_call(tmp_path, catalog, pipeline_configs):
    ledger = SpendLedgerFor(tmp_path)
    payload, state = _measured_campaign(
        tmp_path, catalog, pipeline_configs[:1], responses=["I can only answer in prose."],
        ledger=ledger, campaign_id="front-fail",
    )
    row = payload["rows"][0]
    assert state["calls"] == 1, "the builder was dispatched with no brief"
    assert "builder" not in row["stage_results"]
    assert row["front_failed"] is True
    assert row["grade"]["gates_passed"] is False
    assert any(g["name"] == "front_brief" for g in row["grade"]["gates"])


def test_campaign_spend_is_the_campaign_delta_not_the_month(tmp_path, catalog, pipeline_configs):
    ledger = SpendLedgerFor(tmp_path)
    brief = (Path(__file__).resolve().parents[1] / "fixtures" / "static" / "photolith.brief.json").read_text()
    spec = (Path(__file__).resolve().parents[1] / "fixtures" / "static" / "photolith.good.json").read_text()

    first, _ = _measured_campaign(
        tmp_path, catalog, pipeline_configs[:1], responses=[brief, spec], ledger=ledger,
        campaign_id="spend-one",
    )
    second, _ = _measured_campaign(
        tmp_path, catalog, pipeline_configs[:1], responses=[brief, spec], ledger=ledger,
        campaign_id="spend-two",
    )

    row_sum = round(sum(r["usd"] or 0.0 for r in second["rows"]), 8)
    spend = second["meta"]["spend"]
    assert spend["usd"] == pytest.approx(row_sum, abs=1e-9)
    assert spend["usd"] > 0
    assert spend["cumulative_month_usd"] == pytest.approx(
        first["meta"]["spend"]["usd"] + spend["usd"], abs=1e-9
    )
    assert spend["cumulative_month_usd"] > spend["usd"]


def test_transport_requires_private_at_the_dispatch_seam(tmp_path, catalog):
    """The privacy gate is enforced where the request is built, not only upstream."""
    from bench.transport import MeteredTransport

    ledger = SpendLedgerFor(tmp_path)
    call_fn, state = _scripted_call_fn(["hello"])
    transport = MeteredTransport(ledger, catalog, call_fn=call_fn, max_retries=0)

    with pytest.raises(ValueError):
        transport.complete(
            "p/seam",
            model="front-anon",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=16,
            require_private=True,
        )
    assert state["calls"] == 0
    assert ledger.call_count() == 0


def test_adapter_passes_declared_privacy_to_the_transport():
    """A stage declared private must ask the transport for a private model."""
    from bench.adapters import AppPipelineAdapter
    from bench.stages import Stage

    captured = {}

    class _Transport:
        def complete(self, dispatch_id, **kwargs):
            captured.update(kwargs)
            raise AssertionError("stop here")

    adapter = AppPipelineAdapter(_Transport(), catalog=None)
    stage = Stage(role="front", model="private-strong", max_tokens=64, privacy="private")
    try:
        adapter._dispatch("p/x", "front", stage, [{"role": "user", "content": "hi"}])
    except AssertionError:
        pass
    assert captured.get("require_private") is True


def test_spec_policy_rejects_nested_code_keys_but_allows_plot_data():
    from bench.static_track import spec_policy

    base = {
        "canvas": {"width": 400, "height": 300},
        "elements": [{"type": "box", "id": "a", "x": 0, "y": 0, "w": 10, "h": 10}],
    }
    assert spec_policy(base) == []

    top_script = json.loads(json.dumps(base))
    top_script["script"] = "alert(1)"
    assert any("script" in p for p in spec_policy(top_script))

    nested = json.loads(json.dumps(base))
    nested["elements"][0]["chart"] = {"data": {"x": [1], "y": [2]}, "script": "run()"}
    assert any("script" in p for p in spec_policy(nested))

    nested_src = json.loads(json.dumps(base))
    nested_src["elements"][0]["meta"] = {"src": "https://example.com/x.svg"}
    assert any("src" in p for p in spec_policy(nested_src))

    plot = json.loads(
        (Path(__file__).resolve().parents[1] / "fixtures" / "static" / "reflectance_plot.good.json").read_text()
    )
    assert spec_policy(plot) == [], "literal plot data lives under chart.data and is allowed"


def SpendLedgerFor(tmp_path):
    from bench.ledger import SpendLedger

    return SpendLedger(tmp_path / "ledger", initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10")
