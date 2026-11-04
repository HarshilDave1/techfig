"""Per-attempt call audit: exact usage, resolved ids, durable evidence.

These are the audit regressions for the blockers found in the live canary: the
runner kept only an aggregate stage summary and threw the ``CallResult`` list
away, so a spent dollar could not be reproduced and a "model" result could not
be proven to have come from the requested model.

Everything here runs through the real app pipeline and the real transport. The
only stubbed thing is the network call, one level below the metered seam.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Doubles: a provider response, and nothing above it
# ---------------------------------------------------------------------------


class _Msg:
    def __init__(self, text: str) -> None:
        self.content = text


class _Choice:
    def __init__(self, text: str, finish: str = "stop") -> None:
        self.message = _Msg(text)
        self.finish_reason = finish


class _Usage:
    def __init__(self, prompt: int = 120, completion: int = 80) -> None:
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = prompt + completion
        self.prompt_tokens_details = None


class _Resp:
    def __init__(self, text: str, model_user: str, *, prompt=120, completion=80) -> None:
        self.choices = [_Choice(text)]
        self.usage = _Usage(prompt, completion)
        # The provider echoes whatever sdk model string it resolved. Echoing the
        # requested string is the well-behaved case; the mismatch tests below
        # deliberately return something else.
        self.model = model_user


def _brief_and_spec():
    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "static"
    return (
        (fixtures / "photolith.brief.json").read_text(encoding="utf-8"),
        (fixtures / "photolith.good.json").read_text(encoding="utf-8"),
    )


def _transport_factory(responses, state, *, attach_auditor=True):
    from bench.transport import MeteredTransport

    def _call(**kwargs):
        index = min(state["calls"], len(responses) - 1)
        state["calls"] += 1
        return _Resp(responses[index], str(kwargs.get("model") or ""), prompt=900, completion=300)

    if attach_auditor:

        def factory(led, cat, auditor=None):
            return MeteredTransport(led, cat, call_fn=_call, max_retries=0, auditor=auditor)

        return factory

    def factory(led, cat):
        return MeteredTransport(led, cat, call_fn=_call, max_retries=0)

    return factory


def _run_campaign(tmp_path, catalog, configs, *, campaign_id, responses, ledger,
                  resume=False, attach_auditor=True, cases=("photolith",)):
    from bench.pipeline_runner import run_campaign

    state = {"calls": 0}
    payload = run_campaign(
        configs=configs,
        cases=list(cases),
        repeats=1,
        mode="measured",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id=campaign_id,
        ledger=ledger,
        resume=resume,
        transport_factory=_transport_factory(responses, state, attach_auditor=attach_auditor),
        progress=False,
    )
    return payload, state


def _audit_records(payload, tmp_path):
    campaign = payload["meta"]["campaign_id"]
    path = tmp_path / "results" / campaign / "calls.jsonl"
    assert path.is_file(), f"no call audit written at {path}"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# The audit itself
# ---------------------------------------------------------------------------


def test_measured_campaign_writes_a_versioned_per_attempt_audit(
    tmp_path, catalog, pipeline_configs, ledger
):
    brief, spec = _brief_and_spec()
    payload, _state = _run_campaign(
        tmp_path, catalog, pipeline_configs[:1], campaign_id="audit-one",
        responses=[brief, spec], ledger=ledger,
    )

    meta = payload["meta"]
    audit = meta["audit"]
    assert audit["attached"] is True
    assert audit["schema"] == "scintillate-call-audit-1.0"
    assert audit["version"] == "1.0.0"
    assert audit["records"] == len(audit["attempt_ids"]) >= 2
    assert audit["attribution"]["complete"] is True
    assert audit["coverage"]["complete"] is True
    assert meta["valid_as_evidence"] is True

    records = _audit_records(payload, tmp_path)
    header = records[0]
    assert header["kind"] == "header"
    assert header["audit_schema"] == "scintillate-call-audit-1.0"
    assert header["campaign_id"] == "audit-one"
    assert header["catalog_sha256"] == catalog.sha256

    attempts = [r for r in records if r["kind"] == "attempt"]
    assert len(attempts) == audit["records"]

    # One audited attempt per ledger dispatch: no paid call without a record.
    reserved = [e["id"] for e in ledger.entries() if e["kind"] == "reserve"]
    assert sorted(r["attempt_id"] for r in attempts) == sorted(reserved)

    front = next(r for r in attempts if r["role"] == "front")
    assert front["requested"]["model"] == "front-anon"
    assert front["requested"]["sdk_model"] == "openai/front-anon"
    assert front["requested"]["provider_prefix"] == "openai"
    assert front["requested"]["max_tokens"] == 1024
    assert front["requested"]["messages_sha256"]
    assert front["resolved"]["status"] == "match"
    from bench.audit import normalize_model_id

    assert normalize_model_id(front["resolved"]["returned"]) == "front-anon"
    # Exact usage, straight from the provider block.
    assert front["usage"]["present"] is True
    assert front["usage"]["input_tokens"] == 900
    assert front["usage"]["output_tokens"] == 300
    assert front["usage"]["raw"]["prompt_tokens"] == 900
    assert front["response"]["finish_reason"] == "stop"
    assert len(front["response"]["output_sha256"]) == 64
    assert front["cost"]["pricing"]["catalog_sha256"] == catalog.sha256
    assert front["cost"]["reserved_usd"] >= front["cost"]["charged_usd"]
    assert front["cost"]["settlement"]["status"] == "settled"

    # The same evidence is in run.json, not only in the sidecar.
    row = payload["rows"][0]
    assert row["calls"] and len(row["calls"]) == len(attempts)
    assert row["call_audit"]["resolved_id_status"] == ["match"]
    stage_usage = row["stage_results"]["front"]["usage"]
    assert stage_usage["input_tokens"] == 900
    assert stage_usage["output_tokens"] == 300
    assert stage_usage["exact_for_every_attempt"] is True
    assert row["stage_results"]["front"]["attempt_ids"] == [front["attempt_id"]]


def test_audit_file_carries_no_credentials(tmp_path, catalog, pipeline_configs, ledger, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-should-never-be-written")
    brief, spec = _brief_and_spec()
    payload, _state = _run_campaign(
        tmp_path, catalog, pipeline_configs[:1], campaign_id="audit-secrets",
        responses=[brief, spec], ledger=ledger,
    )
    campaign = payload["meta"]["campaign_id"]
    raw = (tmp_path / "results" / campaign / "calls.jsonl").read_text(encoding="utf-8")
    assert "sk-should-never-be-written" not in raw
    assert "authorization" not in raw.lower()
    assert "bearer" not in raw.lower()
    for record in _audit_records(payload, tmp_path):
        endpoint = (record.get("requested") or {}).get("endpoint") or ""
        assert "?" not in endpoint and "@" not in endpoint


def test_audit_version_is_recorded_in_the_handoff_payload(tmp_path, catalog, pipeline_configs, ledger):
    brief, spec = _brief_and_spec()
    payload, _state = _run_campaign(
        tmp_path, catalog, pipeline_configs[:1], campaign_id="audit-version",
        responses=[brief, spec], ledger=ledger,
    )
    assert payload["meta"]["audit"]["version"] == "1.0.0"
    assert payload["meta"]["pricing_basis"].endswith("not_a_provider_invoice")


# ---------------------------------------------------------------------------
# Resume reuses the audit, never invents usage
# ---------------------------------------------------------------------------


def test_resume_preserves_the_audit_and_reuses_cached_calls(
    tmp_path, catalog, pipeline_configs, ledger
):
    brief, spec = _brief_and_spec()
    first, first_state = _run_campaign(
        tmp_path, catalog, pipeline_configs[:1], campaign_id="audit-resume",
        responses=[brief, spec], ledger=ledger,
    )
    records_first = _audit_records(first, tmp_path)
    first_attempts = [r for r in records_first if r["kind"] == "attempt"]

    second, second_state = _run_campaign(
        tmp_path, catalog, pipeline_configs[:1], campaign_id="audit-resume",
        responses=[brief, spec], ledger=ledger, resume=True,
    )
    assert second_state["calls"] == 0, "resume paid for a settled stage again"
    records_second = _audit_records(second, tmp_path)
    assert len(records_second) == len(records_first), "resume invented audit history"

    row = second["rows"][0]
    assert row["stage_results"]["front"]["resumed"] is True
    # The exact usage is still there, from the cached stage payload.
    assert row["stage_results"]["front"]["usage"]["input_tokens"] == 900
    assert row["calls"], "a resumed row lost its per-attempt call evidence"
    assert second["meta"]["audit"]["coverage"]["complete"] is True
    assert second["meta"]["valid_as_evidence"] is True
    assert second["meta"]["audit"]["records"] == len(first_attempts)


# ---------------------------------------------------------------------------
# A run without an attached audit is attribution-incomplete, not evidence
# ---------------------------------------------------------------------------


def test_missing_audit_sink_makes_the_run_invalid_evidence(
    tmp_path, catalog, pipeline_configs, ledger
):
    brief, spec = _brief_and_spec()
    payload, _state = _run_campaign(
        tmp_path, catalog, pipeline_configs[:1], campaign_id="audit-missing",
        responses=[brief, spec], ledger=ledger, attach_auditor=False,
    )
    audit = payload["meta"]["audit"]
    assert audit["attached"] is False
    assert audit["attribution"]["complete"] is False
    assert audit["coverage"]["complete"] is False
    assert payload["meta"]["valid_as_evidence"] is False

    from bench.pipeline_runner import load_pipeline_runs

    runs = load_pipeline_runs(tmp_path / "results")
    assert runs[0]["invalid"]["reason"].startswith("attribution incomplete")


def test_legacy_registry_marks_old_measured_runs_and_never_backfills(tmp_path):
    from bench.audit import write_legacy_registry

    results = tmp_path / "pipeline"
    old = results / "20261020T233833Z_canary"
    old.mkdir(parents=True)
    (old / "run.json").write_text(
        json.dumps(
            {
                "meta": {
                    "campaign_id": "20261020T233833Z_canary",
                    "track": "pipeline",
                    "mode": "measured",
                    "provenance": "measured",
                    "spend": {"usd": 0.00150261, "calls": 4},
                },
                "rows": [],
                "summary": {},
            }
        ),
        encoding="utf-8",
    )

    target, payload = write_legacy_registry(results)
    assert target.is_file()
    entry = payload["runs"]["20261020T233833Z_canary"]
    assert entry["status"] == "attribution_incomplete"
    assert "back-filled" in entry["note"]
    assert any("no call audit" in reason for reason in entry["reasons"])
    # The run.json is untouched: no synthesised usage was written into it.
    written = json.loads((old / "run.json").read_text(encoding="utf-8"))
    assert "audit" not in written["meta"]
    assert "calls" not in written["rows"]


# ---------------------------------------------------------------------------
# Resolved-id attribution, through the real SDK seam
# ---------------------------------------------------------------------------


def _sdk_stub(monkeypatch, *, returned_model, prompt=30, completion=10):
    import litellm

    def stub(**kwargs):
        return _Resp("a figure", returned_model, prompt=prompt, completion=completion)

    monkeypatch.setattr(litellm.main, "completion", stub)


def test_resolved_id_mismatch_stops_paid_dispatch_as_a_harness_fault(
    monkeypatch, catalog, tmp_path
):
    """The exact class of bug the canary exposed: a different model answered."""
    from bench.audit import CallAuditor
    from bench.ledger import SpendLedger
    from bench.transport import MeteredTransport, UpstreamModelMismatch

    _sdk_stub(monkeypatch, returned_model="some-other-model")
    led = SpendLedger(tmp_path / "ledger", initial_usd=5.0, monthly_usd=10.0,
                      initial_month="2026-10")
    auditor = CallAuditor(tmp_path / "calls.jsonl", "mismatch", catalog_sha256=catalog.sha256)
    transport = MeteredTransport(led, catalog, auditor=auditor)  # production call_fn

    with pytest.raises(UpstreamModelMismatch) as exc:
        transport.complete(
            "mismatch/cell/front", model="private-strong",
            messages=[{"role": "user", "content": "draw it"}], max_tokens=200,
        )
    assert "resolved_id_mismatch" in str(exc.value)

    state = led.state("mismatch/cell/front#a0")
    assert state["status"] == "settled"
    assert state["usage_based"] is False, "an unattributable call is charged at reservation"
    assert state["charged_usd"] == pytest.approx(state["reserved_usd"])

    attempts = [r for r in auditor.records() if r["kind"] == "attempt"]
    assert len(attempts) == 1
    assert attempts[0]["resolved"]["status"] == "mismatch"
    assert attempts[0]["resolved"]["returned"] == "some-other-model"
    assert attempts[0]["harness_error"].startswith("resolved_id_mismatch")
    assert attempts[0]["usage"]["present"] is True


def test_missing_resolved_id_is_also_a_harness_fault(monkeypatch, catalog, tmp_path):
    from bench.ledger import SpendLedger
    from bench.transport import MeteredTransport, UpstreamModelMismatch

    _sdk_stub(monkeypatch, returned_model="")
    led = SpendLedger(tmp_path / "ledger", initial_usd=5.0, monthly_usd=10.0,
                      initial_month="2026-10")
    transport = MeteredTransport(led, catalog)
    with pytest.raises(UpstreamModelMismatch):
        transport.complete(
            "missing/cell/front", model="private-strong",
            messages=[{"role": "user", "content": "draw it"}], max_tokens=100,
        )
    assert led.state("missing/cell/front#a0")["usage_based"] is False


def test_only_the_harness_prefix_is_normalised(monkeypatch, catalog, tmp_path):
    from bench.ledger import SpendLedger
    from bench.transport import MeteredTransport

    # ``openai/`` is the prefix the harness itself adds, so it normalises.
    _sdk_stub(monkeypatch, returned_model="openai/private-strong")
    led = SpendLedger(tmp_path / "l1", initial_usd=5.0, monthly_usd=10.0,
                      initial_month="2026-10")
    res = MeteredTransport(led, catalog).complete(
        "prefix/ok", model="private-strong",
        messages=[{"role": "user", "content": "x"}], max_tokens=64,
    )
    assert res.resolved_id_status == "match"

    # Any other prefix is a different id, not an alias.
    from bench.transport import UpstreamModelMismatch

    _sdk_stub(monkeypatch, returned_model="azure/private-strong")
    led2 = SpendLedger(tmp_path / "l2", initial_usd=5.0, monthly_usd=10.0,
                       initial_month="2026-10")
    with pytest.raises(UpstreamModelMismatch):
        MeteredTransport(led2, catalog).complete(
            "prefix/bad", model="private-strong",
            messages=[{"role": "user", "content": "x"}], max_tokens=64,
        )


def test_explicit_alias_mapping_is_exact_and_reviewed(tmp_path, monkeypatch, catalog):
    from bench.audit import classify_resolved_id, load_aliases

    aliases = {"private-strong": ("venice-private-strong",)}
    assert classify_resolved_id("private-strong", "venice-private-strong", aliases)["status"] == "alias"
    assert classify_resolved_id("private-strong", "prefix-private-strong", aliases)["status"] == "mismatch"
    assert classify_resolved_id("private-strong", "venice-private-strong-v2", aliases)["status"] == "mismatch"

    # A wildcard is not an alias; it is a rubber stamp, and it is rejected.
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"aliases": {"private-strong": "*"}}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_aliases(bad)

    # The shipped mapping is explicit and currently empty: no vetted alias has
    # been observed yet, so none is invented.
    assert load_aliases() == {}
