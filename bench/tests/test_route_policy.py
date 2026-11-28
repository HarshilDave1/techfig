"""Route-policy semantics: durable quarantine, explicit clearing, fail-closed load.

These tests are file-local: no catalog snapshot, no transport, no spend. They
pin the contract the controller relies on -- a route observed ignoring a finite
output budget stays refused (including as a fallback) until an operator clears
it with a stated reason, and a corrupt policy file is never read as "nothing
quarantined".
"""

from __future__ import annotations

import json

import pytest


def _record(**overrides):
    from bench.route_policy import QuarantineRecord

    data: dict = dict(
        model="deepseek-v4-flash-0731-fast",
        kind="output_bound",
        reason="provider reported more output than the reserved ceiling",
        campaign_id="20261021T004345Z_screen",
        attempt_id="20261021T004345Z_screen/x/photolith/r0/builder#a0",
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


def _config_with_fallback():
    from bench.stages import PipelineConfig, Stage

    return PipelineConfig(
        id="uses-quarantined-fallback",
        label="fallback uses the bad route",
        tier="cheap",
        required_privacy="private",
        stages={
            "front": Stage(role="front", model="deepseek-v4-1-flash-1017", max_tokens=1024,
                           effort="none", privacy="private",
                           capabilities=("reasoning",)),
            "builder": Stage(
                role="builder", model="deepseek-v4-1-flash-1017", max_tokens=2048,
                effort="none", privacy="private", capabilities=("reasoning",),
                fallback=(Stage(role="builder", model="deepseek-v4-flash-0731-fast",
                                max_tokens=2048, effort="none", privacy="private",
                                capabilities=("reasoning",)),),
            ),
        },
    )


def test_quarantine_survives_reload_and_clear_is_explicit(tmp_path):
    from bench.route_policy import RoutePolicy

    path = tmp_path / "route_policy.json"
    policy = RoutePolicy(path)
    assert policy.quarantined("deepseek-v4-flash-0731-fast") is None
    policy.quarantine(_record())

    reloaded = RoutePolicy.load(path)
    active = reloaded.quarantined("deepseek-v4-flash-0731-fast")
    assert active is not None
    assert active.observed_reasoning_tokens == 32769
    assert active.cleared is False

    cleared = reloaded.clear(
        "deepseek-v4-flash-0731-fast",
        by="operator",
        reason="vendor confirmed max_completion_tokens is enforced as of cert 42",
    )
    assert cleared is not None and cleared.cleared
    assert RoutePolicy.load(path).quarantined("deepseek-v4-flash-0731-fast") is None
    # The audit trail of the clearing survives, it is not deleted.
    persisted = json.loads(path.read_text(encoding="utf-8"))["quarantined"][0]
    assert persisted["cleared_by"] == "operator"
    assert "cert 42" in persisted["cleared_reason"]


def test_quarantine_is_idempotent_per_attempt(tmp_path):
    from bench.route_policy import RoutePolicy

    policy = RoutePolicy(tmp_path / "p.json")
    policy.quarantine(_record())
    policy.quarantine(_record())
    assert len(policy.records) == 1


def test_config_quarantine_issues_cover_fallback_uses(tmp_path):
    from bench.route_policy import RoutePolicy, config_quarantine_issues

    policy = RoutePolicy(tmp_path / "route_policy.json")
    policy.quarantine(_record())
    issues = config_quarantine_issues(_config_with_fallback(), policy)
    assert len(issues) == 1
    assert issues[0].startswith("builder -> deepseek-v4-flash-0731-fast")
    assert "quarantined" in issues[0]
    assert "20261021T004345Z_screen" in issues[0]

    # No policy at all (mock mode / caller without policy) refuses nothing.
    assert config_quarantine_issues(_config_with_fallback(), None) == []


def test_corrupt_policy_file_fails_closed(tmp_path):
    from bench.route_policy import RoutePolicy

    path = tmp_path / "route_policy.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        RoutePolicy.load(path)
    assert "unreadable" in str(raised.value)


def test_only_provider_incompatible_faults_create_a_record():
    from bench.route_policy import record_from_call

    call = {
        "model": "deepseek-v4-flash-0731-fast",
        "attempt_id": "c/x/builder#a0",
        "output_tokens": 32768,
        "reasoning_tokens": 32769,
        "billable_output_tokens": 32769,
        "requested_output_tokens": 8192,
        "billable_output_bound": 32768,
        "output_limit_param": "max_completion_tokens",
    }
    assert record_from_call(
        call=call, kind="reservation", campaign_id="c", harness_version="1.2.1",
        evidence="calls.jsonl",
    ) is None
    assert record_from_call(
        call=None, kind="output_bound", campaign_id="c", harness_version="1.2.1",
        evidence="calls.jsonl",
    ) is None
    record = record_from_call(
        call=call, kind="output_cap", campaign_id="c", harness_version="1.2.1",
        evidence="calls.jsonl", catalog_ceiling=32768,
    )
    assert record is not None
    assert record.kind == "output_cap"
    assert record.requested_output_tokens == 8192
    assert record.catalog_ceiling_tokens == 32768


def test_default_path_honours_the_env_override(tmp_path, monkeypatch):
    from bench.route_policy import RoutePolicy

    monkeypatch.setenv("SCINTILLATE_ROUTE_POLICY", str(tmp_path / "explicit.json"))
    assert RoutePolicy.default_path(tmp_path / "results") == tmp_path / "explicit.json"
    monkeypatch.delenv("SCINTILLATE_ROUTE_POLICY")
    assert RoutePolicy.default_path(tmp_path / "results") == tmp_path / "results" / (
        "route_policy.json"
    )
