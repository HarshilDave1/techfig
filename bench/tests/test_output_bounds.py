"""Output-bound regressions: the request the SDK really sends, and the evidence.

The 2026-10-21 screen asked a reasoning model for ``max_tokens=8192`` and was
billed for ``completion_tokens=32768`` with ``reasoning_tokens=32771``: the
provider ignored the requested cap, the reservation was computed from that same
untrusted number, and the resulting ``ReservationUndershoot`` escaped
``run_campaign`` so no ``run.json`` and no report row were ever written.

These tests stay at the lower-SDK boundary: the production ``default_call_fn``
builds the kwargs and the real ``litellm.completion`` serialises them, with only
the HTTP transport replaced by an in-process handler. Nothing here reaches the
network and nothing here spends money.
"""

from __future__ import annotations

import json

import pytest


# ---------------------------------------------------------------------------
# Wire-level harness
# ---------------------------------------------------------------------------


def _completion_body(model: str, *, content: str = "ok", prompt: int = 100,
                     completion: int = 20, reasoning: int | None = None,
                     finish: str = "stop") -> dict:
    details = None
    if reasoning is not None:
        details = {
            "reasoning_tokens": reasoning,
            "accepted_prediction_tokens": None,
            "rejected_prediction_tokens": None,
            "audio_tokens": None,
        }
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content},
             "finish_reason": finish}
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "completion_tokens_details": details,
            "total_tokens": prompt + completion,
        },
    }


def _install_wire(monkeypatch, bodies):
    """Route the production ``call_fn`` through a real client we can inspect.

    ``litellm.completion`` still performs the parameter translation and request
    serialisation; only the socket is replaced. That is the boundary where
    ``max_tokens`` vs ``max_completion_tokens`` is decided.
    """
    import httpx
    import litellm
    from openai import OpenAI

    real_completion = litellm.main.completion
    state = {"sent": [], "bodies": []}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        state["bodies"].append(body)
        index = min(len(state["sent"]), len(bodies) - 1)
        state["sent"].append(body)
        return httpx.Response(200, json=bodies[index])

    def call_sdk(**kwargs):
        kwargs["client"] = OpenAI(
            api_key="test-key",
            base_url="https://example.invalid/v1",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        return real_completion(**kwargs)

    monkeypatch.setattr("bench.transport.sdk_completion", lambda: call_sdk)
    monkeypatch.setattr(
        "scintillate.engines.llm_defaults._api_key", lambda: "test-key"
    )
    return state


def _ledger(tmp_path, name="ledger", *, monthly=10.0):
    from bench.ledger import SpendLedger

    return SpendLedger(
        tmp_path / name, initial_usd=5.0, monthly_usd=monthly, initial_month="2026-10"
    )


def _catalog_payload(*, ceiling: int = 32768, total_usd_per_m: float = 0.7):
    return {
        "object": "list",
        "type": "text",
        "data": [
            {
                "id": "deepseek-v4-flash-0731-fast",
                "object": "model",
                "type": "text",
                "owned_by": "venice.ai",
                "model_spec": {
                    "name": "DeepSeek V4 Flash 0731 Fast",
                    "privacy": "private",
                    "offline": False,
                    "availableContextTokens": 1000000,
                    "maxCompletionTokens": ceiling,
                    "pricing": {
                        "input": {"usd": 0.35},
                        "cache_input": {"usd": 0.0875},
                        "output": {"usd": total_usd_per_m},
                    },
                    "capabilities": {
                        "supportsReasoning": True,
                        "supportsReasoningEffort": True,
                        "reasoningEffortOptions": ["none", "low", "high", "max"],
                        "defaultReasoningEffort": "high",
                    },
                },
            },
            {
                "id": "plain-model",
                "object": "model",
                "type": "text",
                "owned_by": "venice.ai",
                "model_spec": {
                    "name": "Plain",
                    "privacy": "private",
                    "offline": False,
                    "maxCompletionTokens": 4096,
                    "pricing": {"input": {"usd": 1.0}, "output": {"usd": 2.0}},
                    "capabilities": {"supportsReasoning": False},
                },
            },
        ],
    }


@pytest.fixture()
def wire_catalog():
    from bench.catalog import Catalog

    return Catalog.from_payload(_catalog_payload(), source="wire-fixture")


# ---------------------------------------------------------------------------
# Request construction
# ---------------------------------------------------------------------------


def test_reasoning_model_is_sent_max_completion_tokens_not_max_tokens(
    monkeypatch, wire_catalog, tmp_path
):
    """The wire body is what binds (or fails to bind) reasoning tokens."""
    from bench.transport import MeteredTransport

    state = _install_wire(
        monkeypatch,
        [_completion_body("deepseek-v4-flash-0731-fast", prompt=900, completion=120)],
    )
    led = _ledger(tmp_path, "wire-reasoning")
    transport = MeteredTransport(led, wire_catalog)  # production call_fn
    result = transport.complete(
        "wire/reasoning",
        model="deepseek-v4-flash-0731-fast",
        messages=[{"role": "user", "content": "draw it"}],
        max_tokens=8192,
        effort="high",
    )

    assert result.ok, result.error
    assert len(state["bodies"]) == 1
    body = state["bodies"][0]
    assert body.get("max_completion_tokens") == 8192
    assert "max_tokens" not in body, body
    assert body.get("reasoning_effort") == "high"
    # Requested limit and billable bound are recorded as different numbers.
    assert result.requested_output_tokens == 8192
    assert result.billable_output_bound == 32768
    assert result.output_limit_param == "max_completion_tokens"


def test_baseline_effort_none_wire_params(monkeypatch, wire_catalog, tmp_path):
    """``baseline-current``'s builder: effort omitted, 8192 requested.

    The wire body is the only thing that binds the provider. With ``effort``
    omitted the production call sends ``max_completion_tokens`` and *no*
    ``reasoning_effort`` / ``disable_thinking``: the harness never invents an
    effort, and it does not claim the limit was honoured just because the field
    is present. The 2026-10-21 screen billed 32768 completion plus 32769
    reasoning tokens for exactly this request shape.
    """
    from bench.transport import MeteredTransport

    state = _install_wire(
        monkeypatch,
        [_completion_body("deepseek-v4-flash-0731-fast", prompt=900, completion=120)],
    )
    led = _ledger(tmp_path, "baseline-none")
    transport = MeteredTransport(led, wire_catalog)
    result = transport.complete(
        "baseline/builder",
        model="deepseek-v4-flash-0731-fast",
        messages=[{"role": "user", "content": "build it"}],
        max_tokens=8192,
        effort=None,
    )

    assert result.ok, result.error
    body = state["bodies"][0]
    assert body.get("max_completion_tokens") == 8192
    assert "max_tokens" not in body, body
    assert "reasoning_effort" not in body, body
    venice = body.get("venice_parameters") or {}
    assert "disable_thinking" not in venice, body
    # Recorded, not inferred: the arm is an omitted-effort arm.
    assert result.effort is None
    assert result.output_limit_param == "max_completion_tokens"
    assert result.requested_output_tokens == 8192
    assert result.billable_output_bound == 32768


def test_plain_model_still_uses_max_tokens(monkeypatch, wire_catalog, tmp_path):
    from bench.transport import MeteredTransport

    state = _install_wire(monkeypatch, [_completion_body("plain-model", completion=40)])
    led = _ledger(tmp_path, "wire-plain")
    transport = MeteredTransport(led, wire_catalog)
    result = transport.complete(
        "wire/plain", model="plain-model",
        messages=[{"role": "user", "content": "draw it"}], max_tokens=64,
    )
    assert result.ok, result.error
    body = state["bodies"][0]
    assert body.get("max_tokens") == 64
    assert "max_completion_tokens" not in body
    assert result.output_limit_param == "max_tokens"


def test_reservation_uses_the_catalog_ceiling_not_the_request(wire_catalog):
    from bench.transport import estimate_reservation, output_billable_bound

    model = wire_catalog.get("deepseek-v4-flash-0731-fast")
    messages = [{"role": "user", "content": "draw it"}]
    assert output_billable_bound(model, 8192) == 32768
    requested = estimate_reservation(model, messages, 8192)
    ceiling = estimate_reservation(model, messages, 32768)
    assert ceiling > requested * 3
    # The ceiling is exactly the pre-screen reservation for this shape of call.
    assert ceiling == pytest.approx((len(json.dumps(messages, ensure_ascii=False).encode())
                                     + 256 + 16) * 0.35 / 1e6 + 32768 * 0.7 / 1e6, abs=1e-8)


def test_model_without_a_finite_ceiling_is_ineligible(wire_catalog):
    from bench.catalog import Catalog

    payload = _catalog_payload()
    payload["data"][0]["model_spec"]["maxCompletionTokens"] = None
    cat = Catalog.from_payload(payload, source="no-ceiling")
    ok, reason = cat.eligibility("deepseek-v4-flash-0731-fast", max_tokens=1024)
    assert not ok and "ceiling" in reason.lower(), reason


# ---------------------------------------------------------------------------
# The observed failure: 8192 requested, 32768 completed, 32771 reasoning
# ---------------------------------------------------------------------------


def test_observed_8192_request_32768_completion_stops_paid_dispatch(monkeypatch, tmp_path):
    """The screen's exact shape: 8192 asked, 32768 completed, 32771 reasoning.

    Precedence: the billable bound is ``max(catalog ceiling, requested)``, so
    reasoning at 32771 both ignores the 8192 request and breaches the 32768
    catalog ceiling. The tighter, budget-relevant breach is reported
    (``OutputBoundExceeded``); the audit keeps ``over_requested`` and
    ``over_billable_bound`` so neither fact is lost. The bound is never
    loosened to make the request look honoured.
    """
    from bench.audit import CallAuditor
    from bench.transport import (
        HarnessAttributionError,
        MeteredTransport,
        OutputBoundExceeded,
    )

    state = _install_wire(
        monkeypatch,
        [
            _completion_body(
                "deepseek-v4-flash-0731-fast",
                content="",
                prompt=200,
                completion=32768,
                reasoning=32771,
                finish="length",
            )
        ],
    )
    cat = wire_catalog_from(_catalog_payload())
    led = _ledger(tmp_path, "observed")
    auditor = CallAuditor(tmp_path / "calls.jsonl", "observed", catalog_sha256=cat.sha256)
    transport = MeteredTransport(led, cat, auditor=auditor, max_retries=0)

    with pytest.raises(OutputBoundExceeded) as raised:
        transport.complete(
            "screen/builder",
            model="deepseek-v4-flash-0731-fast",
            messages=[{"role": "user", "content": "build it"}],
            max_tokens=8192,
        )
    # Both facts hold; the reporting order is documented in FAULT_PRECEDENCE.
    assert isinstance(raised.value, HarnessAttributionError)
    assert raised.value.kind == "output_bound"
    # The exception is the only carrier that survives the adapter's unwind, so
    # it must carry the exact paid call, not just a sentence about it.
    fault_call = raised.value.call
    assert fault_call is not None
    assert fault_call.attempt_id == "screen/builder#a0"
    assert fault_call.output_tokens == 32768
    assert fault_call.reasoning_tokens == 32771
    assert fault_call.billable_output_tokens == 32771
    fault_model = cat.get("deepseek-v4-flash-0731-fast")
    assert fault_model is not None
    assert fault_call.usd == pytest.approx(fault_model.cost_usd(200, 32771, 0))
    assert fault_call.latency_s >= 0.0

    assert len(state["bodies"]) == 1, "a budget fault must not retry or fall back"
    record = [r for r in auditor.records() if r["kind"] == "attempt"][0]
    assert record["harness_error"].startswith("output_tokens_exceeded_billable_bound")
    assert record["output_limit"]["requested_tokens"] == 8192
    assert record["output_limit"]["billable_bound_tokens"] == 32768
    assert record["output_limit"]["over_requested"] is True
    assert record["output_limit"]["over_billable_bound"] is True
    # Reasoning above completion is billed conservatively at the larger count.
    assert record["usage"]["reasoning_tokens"] == 32771
    assert record["usage"]["billable_output_tokens"] == 32771
    assert any("reasoning_tokens" in a for a in record["usage"]["anomalies"])

    model = cat.get("deepseek-v4-flash-0731-fast")
    settle = led.state("screen/builder#a0")
    assert settle["status"] == "settled"
    # Reserved at the ceiling, so the real charge fits and is what is recorded.
    assert settle["reserved_usd"] >= model.cost_usd(200, 32771, 0)
    assert settle["charged_usd"] == pytest.approx(model.cost_usd(200, 32771, 0))
    assert settle["over_reservation"] is False


def test_nested_reasoning_anomaly_is_recorded_and_billed_conservatively(
    monkeypatch, tmp_path
):
    from bench.audit import CallAuditor
    from bench.transport import MeteredTransport

    _install_wire(
        monkeypatch,
        [_completion_body("deepseek-v4-flash-0731-fast", prompt=500,
                          completion=4000, reasoning=4001)],
    )
    cat = wire_catalog_from(_catalog_payload())
    led = _ledger(tmp_path, "anomaly")
    auditor = CallAuditor(tmp_path / "calls.jsonl", "anomaly", catalog_sha256=cat.sha256)
    transport = MeteredTransport(led, cat, auditor=auditor)
    result = transport.complete(
        "anomaly/builder", model="deepseek-v4-flash-0731-fast",
        messages=[{"role": "user", "content": "build it"}], max_tokens=8192,
    )
    # Inside every bound, so the call is usable -- but the inconsistency is
    # evidence, not something to round away.
    assert result.ok, result.error
    assert result.usage_anomalies and "reasoning_tokens" in result.usage_anomalies[0]
    assert result.billable_output_tokens == 4001
    record = [r for r in auditor.records() if r["kind"] == "attempt"][0]
    assert record["usage"]["anomalies"]


def wire_catalog_from(payload):
    from bench.catalog import Catalog

    return Catalog.from_payload(payload, source="wire-fixture")


# ---------------------------------------------------------------------------
# Terminal campaign evidence: any harness fault leaves a run.json
# ---------------------------------------------------------------------------


def _campaign_config(max_tokens: int = 8192):
    from bench.stages import PipelineConfig, Stage

    return PipelineConfig(
        id="screen-fault",
        label="screen fault",
        tier="cheap",
        required_privacy="private",
        stages={
            "front": Stage(role="front", model="deepseek-v4-flash-0731-fast",
                           max_tokens=2048, effort="none", privacy="private",
                           capabilities=("reasoning",)),
            "builder": Stage(role="builder", model="deepseek-v4-flash-0731-fast",
                             max_tokens=max_tokens, effort="high", privacy="private",
                             capabilities=("reasoning",)),
        },
    )


def _plain_config():
    """An unrelated eligible arm: non-reasoning model, no quarantine record."""
    from bench.stages import PipelineConfig, Stage

    return PipelineConfig(
        id="safe-plain",
        label="safe plain",
        tier="cheap",
        required_privacy="private",
        stages={
            "front": Stage(role="front", model="plain-model", max_tokens=1024,
                           privacy="private", capabilities=()),
            "builder": Stage(role="builder", model="plain-model", max_tokens=2048,
                             privacy="private", capabilities=()),
        },
    )


def test_run_campaign_writes_terminal_run_json_for_an_output_cap_fault(
    monkeypatch, tmp_path, static_case_dir
):
    from bench.pipeline_runner import load_pipeline_runs, run_campaign
    from bench.transport import MeteredTransport

    cat = wire_catalog_from(_catalog_payload())
    brief = (static_case_dir / "photolith.brief.json").read_text(encoding="utf-8")
    bodies = [
        _completion_body("deepseek-v4-flash-0731-fast", content=brief,
                         prompt=800, completion=300),
        # The observed failure, verbatim in shape: 8192 asked, 32768 billed,
        # 32771 reasoning, empty output at finish_reason=length.
        _completion_body("deepseek-v4-flash-0731-fast", content="", prompt=2000,
                         completion=32768, reasoning=32771, finish="length"),
    ]
    state = _install_wire(monkeypatch, bodies)

    led = _ledger(tmp_path, "campaign")
    payload = run_campaign(
        configs=[_campaign_config()],
        cases=["photolith"],
        repeats=1,
        mode="measured",
        catalog=cat,
        results_dir=tmp_path / "results",
        campaign_id="20261021T999999Z_screen",
        ledger=led,
        transport_factory=lambda l, c, auditor=None: MeteredTransport(
            l, c, max_retries=0, auditor=auditor
        ),
        progress=False,
    )

    run_json = tmp_path / "results" / "20261021T999999Z_screen" / "run.json"
    assert run_json.is_file(), "a harness fault must leave a durable run.json"
    written = json.loads(run_json.read_text(encoding="utf-8"))

    # Stopped dispatch: front paid once, builder paid once, then nothing.
    assert len(state["bodies"]) == 2
    assert written["meta"]["harness_faults"] == 1
    assert written["meta"]["paid_dispatch_stopped"] == "harness_attribution_error"
    assert written["meta"]["valid_as_evidence"] is False
    assert written["meta"]["output_budget_policy"]["reserved_output_tokens"] == (
        "catalog_max_completion_tokens_ceiling"
    )

    rows = written["rows"]
    assert len(rows) == 1, "the faulting cell is reportable, not discarded"
    row = rows[0]
    # Precedence: 32771 billable output breaches the 32768 catalog ceiling
    # reserve, which is the tighter bound; the 8192 request is also breached but
    # is strictly implied by it.
    assert row["harness_error"].startswith("output_tokens_exceeded_billable_bound")
    assert row["harness_fault"]["kind"] == "output_bound"
    assert row["harness_fault"]["stopped"] == "paid_dispatch"
    assert row["indeterminate"] is True
    assert row["grade"]["accepted"] is False
    assert row["grade"]["quality"] == 0.0
    assert any(g["name"] == "harness_attribution" and g["passed"] is False
               for g in row["grade"]["gates"])
    # The exact failure is preserved, not summarised into a model verdict.
    assert "32768" in row["harness_error"] or "billed" in row["harness_error"]

    # The audit and the ledger agree, and the run is excluded from evidence.
    audit_path = run_json.parent / "calls.jsonl"
    attempts = [json.loads(line) for line in
                audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    attempts = [a for a in attempts if a.get("kind") == "attempt"]
    assert len(attempts) == 2
    assert attempts[-1]["output_limit"]["param"] == "max_completion_tokens"
    assert attempts[-1]["output_limit"]["requested_tokens"] == 8192
    assert led.summary()["open_reservations"] == []
    assert written["meta"]["audit"]["coverage"]["complete"] is True

    # The faulting builder is in the row, not only in calls.jsonl: its exact
    # usage, charge and latency, so the row and its cost aggregate cannot
    # under-report a call the ledger already settled.
    builder_call = next(c for c in row["calls"] if c["role"] == "builder")
    assert builder_call["attempt_id"].endswith("builder#a0")
    assert builder_call["output_tokens"] == 32768
    assert builder_call["reasoning_tokens"] == 32771
    assert builder_call["billable_output_tokens"] == 32771
    assert builder_call["usd"] == pytest.approx(attempts[-1]["cost"]["charged_usd"])
    assert "builder" in row["stage_results"], "the paid faulting stage must be present"
    assert row["stage_results"]["builder"]["usd"] == pytest.approx(builder_call["usd"])
    assert row["stage_results"]["builder"]["harness_error"].startswith(
        "output_tokens_exceeded_billable_bound"
    )
    assert row["usd"] == pytest.approx(
        sum(v["usd"] for v in row["stage_results"].values())
    )
    # Row cost, campaign spend and the ledger delta are the same number.
    assert written["meta"]["spend"]["usd"] == pytest.approx(row["usd"])

    # The provider-incompatible route is quarantined with cited evidence, and
    # the run says so; nothing was rounded or retried to make it fit.
    policy_path = run_json.parent.parent / "route_policy.json"
    assert policy_path.is_file(), "a provider-incompatible route must be quarantined"
    quarantined = json.loads(policy_path.read_text(encoding="utf-8"))["quarantined"]
    assert len(quarantined) == 1
    record = quarantined[0]
    assert record["model"] == "deepseek-v4-flash-0731-fast"
    assert record["kind"] == "output_bound"
    assert record["campaign_id"] == "20261021T999999Z_screen"
    assert record["attempt_id"].endswith("builder#a0")
    assert record["output_limit_param"] == "max_completion_tokens"
    assert record["requested_output_tokens"] == 8192
    assert record["billable_output_bound_tokens"] == 32768
    assert record["catalog_ceiling_tokens"] == 32768
    assert record["observed_completion_tokens"] == 32768
    assert record["observed_reasoning_tokens"] == 32771
    assert record["observed_billable_output_tokens"] == 32771
    assert record["cleared_at"] is None
    assert record["evidence"].endswith("calls.jsonl")
    assert written["meta"]["route_policy"]["quarantined"][0]["model"] == (
        "deepseek-v4-flash-0731-fast"
    )
    assert any("quarantined for paid evaluation" in w for w in written["meta"]["warnings"])

    runs = load_pipeline_runs(tmp_path / "results")
    assert runs and runs[0]["invalid"]["reason"].startswith("attribution incomplete")


def test_run_campaign_survives_a_harness_fault_escaping_the_cell(
    monkeypatch, tmp_path
):
    """The 2026-10-21 failure mode: ReservationUndershoot out of run_campaign.

    The fault is injected at ``_run_cell`` itself, i.e. above every per-stage
    handler, so only the outer guard can catch it. That is the exact path that
    left only ``calls.jsonl`` and no ``run.json`` on the real screen.
    """
    from bench.pipeline_runner import run_campaign
    from bench.transport import MeteredTransport, ReservationUndershoot

    cat = wire_catalog_from(_catalog_payload())

    def boom(**kwargs):
        raise ReservationUndershoot("settlement_exceeded_reservation: forced",
                                    attempt_id="escaped#a0", kind="reservation")

    import bench.pipeline_runner as runner

    def exploding_cell(**kwargs):
        raise ReservationUndershoot("forced escape", attempt_id="escaped#a0",
                                    kind="reservation")

    monkeypatch.setattr(runner, "_run_cell", exploding_cell)
    monkeypatch.setattr(runner, "AppPipelineAdapter", lambda *a, **k: object())

    led = _ledger(tmp_path, "escape")
    payload = run_campaign(
        configs=[_campaign_config()],
        cases=["photolith"],
        repeats=1,
        mode="measured",
        catalog=cat,
        results_dir=tmp_path / "results",
        campaign_id="20261021T999998Z_screen",
        ledger=led,
        transport_factory=lambda l, c, auditor=None: MeteredTransport(
            l, c, call_fn=boom, max_retries=0, auditor=auditor
        ),
        progress=False,
    )

    run_json = tmp_path / "results" / "20261021T999998Z_screen" / "run.json"
    assert run_json.is_file()
    written = json.loads(run_json.read_text(encoding="utf-8"))
    assert written["meta"]["harness_faults"] == 1
    assert written["meta"]["valid_as_evidence"] is False
    assert written["meta"]["paid_dispatch_stopped"] == "harness_attribution_error"
    row = written["rows"][0]
    assert row["harness_error"] == "forced escape"
    assert row["harness_fault"]["kind"] == "reservation"
    assert row["harness_fault"]["attempt_id"] == "escaped#a0"
    assert row["harness_fault"]["stopped"] == "paid_dispatch"
    assert row["grade"]["accepted"] is False
    assert row["grade"]["quality"] == 0.0
    assert payload["meta"]["harness_faults"] == 1


def test_per_stage_harness_fault_row_carries_the_same_structured_evidence(
    monkeypatch, tmp_path
):
    """A fault caught by the per-stage handler is reportable the same way."""
    from bench.pipeline_runner import run_campaign
    from bench.transport import MeteredTransport, OutputBoundExceeded

    cat = wire_catalog_from(_catalog_payload())

    def boom(**kwargs):  # pragma: no cover - adapter raises first
        raise AssertionError("no provider call expected")

    class ExplodingAdapter:
        def plan(self, *args, **kwargs):
            raise OutputBoundExceeded(
                "output_tokens_exceeded_billable_bound: forced",
                attempt_id="stage#a0",
                kind="output_bound",
            )

        def build(self, *args, **kwargs):  # pragma: no cover - never reached
            raise AssertionError("dispatch continued after a budget fault")

    import bench.pipeline_runner as runner

    monkeypatch.setattr(runner, "AppPipelineAdapter", lambda *a, **k: ExplodingAdapter())
    led = _ledger(tmp_path, "stage")
    run_campaign(
        configs=[_campaign_config()],
        cases=["photolith"],
        repeats=1,
        mode="measured",
        catalog=cat,
        results_dir=tmp_path / "results",
        campaign_id="20261021T999997Z_screen",
        ledger=led,
        transport_factory=lambda l, c, auditor=None: MeteredTransport(
            l, c, call_fn=boom, max_retries=0, auditor=auditor
        ),
        progress=False,
    )

    written = json.loads(
        (tmp_path / "results" / "20261021T999997Z_screen" / "run.json").read_text(
            encoding="utf-8"
        )
    )
    row = written["rows"][0]
    assert row["harness_error"].startswith("output_tokens_exceeded_billable_bound")
    assert row["harness_fault"] == {
        "kind": "output_bound",
        "attempt_id": "stage#a0",
        "error": row["harness_error"],
        "stopped": "paid_dispatch",
    }
    assert written["meta"]["harness_faults"] == 1


# ---------------------------------------------------------------------------
# Quarantine: refuse the proved-unusable route, keep screening the others
# ---------------------------------------------------------------------------


def _quarantine_record(**overrides):
    from bench.route_policy import QuarantineRecord

    data: dict = dict(
        model="deepseek-v4-flash-0731-fast",
        kind="output_bound",
        reason=(
            "provider reported more billable output than the catalog completion "
            "ceiling the ledger reserved against"
        ),
        campaign_id="20261021T004345Z_screen",
        attempt_id="20261021T004345Z_screen/screen-fault/photolith/r0/builder#a0",
        harness_version="1.2.1",
        output_limit_param="max_completion_tokens",
        requested_output_tokens=8192,
        billable_output_bound_tokens=32768,
        catalog_ceiling_tokens=32768,
        observed_completion_tokens=32768,
        observed_reasoning_tokens=32769,
        observed_billable_output_tokens=32769,
        evidence="/evidence/20261021T004345Z_screen/calls.jsonl",
    )
    data.update(overrides)
    return QuarantineRecord(**data)


def test_quarantined_route_is_refused_before_dispatch_and_others_still_run(
    monkeypatch, tmp_path, static_case_dir
):
    """A screen that names the bad route must not re-pay for it.

    The refusal is pre-dispatch (no reservation, no wire call), it is reported
    in ``refused_configs`` instead of silently dropping the arm, and it does
    not stop unrelated arms -- so the controller can screen eligible candidates
    without pretending the attribution fault never happened.
    """
    from bench.pipeline_runner import run_campaign
    from bench.route_policy import RoutePolicy
    from bench.transport import MeteredTransport

    cat = wire_catalog_from(_catalog_payload())
    policy = RoutePolicy(tmp_path / "results" / "route_policy.json")
    policy.quarantine(_quarantine_record())

    brief = (static_case_dir / "photolith.brief.json").read_text(encoding="utf-8")
    state = _install_wire(
        monkeypatch,
        [
            _completion_body("plain-model", content=brief, prompt=600, completion=200),
            _completion_body("plain-model", content="{}", prompt=600, completion=50),
        ],
    )
    led = _ledger(tmp_path, "preflight")
    payload = run_campaign(
        configs=[_campaign_config(), _plain_config()],
        cases=["photolith"],
        repeats=1,
        mode="measured",
        catalog=cat,
        results_dir=tmp_path / "results",
        campaign_id="20261021T999996Z_screen",
        ledger=led,
        transport_factory=lambda l, c, auditor=None, policy=None: MeteredTransport(
            l, c, max_retries=0, auditor=auditor, policy=policy
        ),
        progress=False,
    )

    written = json.loads(
        (tmp_path / "results" / "20261021T999996Z_screen" / "run.json").read_text(
            encoding="utf-8"
        )
    )
    refused = written["meta"]["refused_configs"]
    assert "screen-fault" in refused
    assert "quarantined" in refused["screen-fault"][0]
    assert "20261021T004345Z_screen" in refused["screen-fault"][0]
    assert "safe-plain" not in refused
    assert payload["rows"] and all(r["config"] == "safe-plain" for r in payload["rows"])

    # Zero requests to the quarantined route: the refusal happened before any
    # reservation, so the ledger never saw it either.
    routed = [b.get("model") for b in state["bodies"]]
    assert "deepseek-v4-flash-0731-fast" not in routed, routed
    assert routed and set(routed) == {"plain-model"}
    assert all(not str(i).startswith("20261021T999996Z_screen")
               or "builder" in str(i) or "front" in str(i)
               for i in led.summary()["open_reservations"])


def test_transport_refuses_a_quarantined_route_before_any_reservation(
    wire_catalog, tmp_path
):
    """The transport is the meter: the backstop must cost exactly nothing."""
    from bench.route_policy import RoutePolicy
    from bench.transport import MeteredTransport, RouteQuarantined

    policy = RoutePolicy(tmp_path / "route_policy.json")
    policy.quarantine(_quarantine_record())
    led = _ledger(tmp_path, "backstop")

    def never(**kwargs):  # pragma: no cover - must not be called
        raise AssertionError("a quarantined route reached the wire")

    transport = MeteredTransport(led, wire_catalog, call_fn=never, policy=policy)
    with pytest.raises(RouteQuarantined) as raised:
        transport.complete(
            "backstop/builder",
            model="deepseek-v4-flash-0731-fast",
            messages=[{"role": "user", "content": "build it"}],
            max_tokens=8192,
        )
    assert "20261021T004345Z_screen" in str(raised.value)
    summary = led.summary()
    assert summary["dispatches"] == 0
    assert summary["lifetime_committed_usd"] == 0.0
    assert summary["open_reservations"] == []
    assert transport.dispatches == 0

