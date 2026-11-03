"""Reporting, tier recommendation and zero-spend discovery."""

from __future__ import annotations

import copy
import json

import pytest


# ---------------------------------------------------------------------------
# Recommendation engine
# ---------------------------------------------------------------------------


def _config(cid, tier, privacy="any", *, front="front-anon", builder="builder-anon"):
    from bench.stages import PipelineConfig, Stage

    return PipelineConfig(
        id=cid,
        label=cid,
        tier=tier,
        required_privacy=privacy,
        stages={
            "front": Stage(role="front", model=front, max_tokens=1024),
            "builder": Stage(role="builder", model=builder, max_tokens=2048),
        },
    )


def _cells():
    """Synthetic measured cells with a deliberate quality/privacy tradeoff.

    Each cell carries the per-attempt wall-clock samples the aggregator now
    pools, so Fast is ranked from a real sample rather than a per-cell maximum.
    """
    cells = [
        {
            "config": "anon-strong", "config_label": "anon strong", "tier": "best",
            "required_privacy": "any", "case": "photolith", "n": 3,
            "quality_mean": 0.91, "first_pass_mean": 0.88, "gate_pass_rate": 1.0,
            "accepted_rate": 1.0, "latency_p50": 6.0, "latency_p95": 8.0,
            "usd_total": 0.60, "successes": 3, "provenance": "measured",
        },
        {
            "config": "anon-cheap", "config_label": "anon cheap", "tier": "cheap",
            "required_privacy": "any", "case": "photolith", "n": 3,
            "quality_mean": 0.62, "first_pass_mean": 0.55, "gate_pass_rate": 0.83,
            "accepted_rate": 0.83, "latency_p50": 2.0, "latency_p95": 2.5,
            "usd_total": 0.03, "successes": 2.5, "provenance": "measured",
        },
        {
            "config": "private-strong", "config_label": "private strong", "tier": "best-private",
            "required_privacy": "private", "case": "photolith", "n": 3,
            "quality_mean": 0.84, "first_pass_mean": 0.80, "gate_pass_rate": 1.0,
            "accepted_rate": 1.0, "latency_p50": 7.0, "latency_p95": 9.0,
            "usd_total": 0.20, "successes": 3, "provenance": "measured",
        },
        {
            "config": "private-slow", "config_label": "private slow", "tier": "best-private",
            "required_privacy": "private", "case": "photolith", "n": 3,
            "quality_mean": 0.80, "first_pass_mean": 0.78, "gate_pass_rate": 1.0,
            "accepted_rate": 1.0, "latency_p50": 22.0, "latency_p95": 30.0,
            "usd_total": 0.15, "successes": 3, "provenance": "measured",
        },
    ]
    for cell in cells:
        # Three attempts per cell; the pooled median/p95 must come out as the
        # declared per-cell figures so the ranking assertions stay meaningful.
        cell["latency_samples"] = [cell["latency_p50"], cell["latency_p50"], cell["latency_p95"]]
        cell["latency_missing"] = 0
        cell["timing_basis"] = "wall_clock"
    return cells


def _config_by_id():
    return {
        "anon-strong": _config("anon-strong", "best"),
        "anon-cheap": _config("anon-cheap", "cheap"),
        "private-strong": _config("private-strong", "best-private", "private",
                                  front="private-strong", builder="private-strong"),
        "private-slow": _config("private-slow", "best-private", "private",
                                  front="private-cheap", builder="private-cheap"),
    }


def test_best_maximises_measured_quality():
    from bench.pipeline_runner import recommend_tiers

    tiers = recommend_tiers(_cells(), _config_by_id(), min_repeats=3)
    assert tiers["best"]["config"] == "anon-strong"
    assert tiers["best"]["state"] == "measured"


def test_best_private_never_picks_an_anonymised_config():
    from bench.pipeline_runner import recommend_tiers

    tiers = recommend_tiers(_cells(), _config_by_id(), min_repeats=3)
    assert tiers["best_private"]["config"] == "private-strong"
    assert tiers["best_private"]["required_privacy"] == "private"


def test_cheap_minimises_cost_per_success_and_fast_minimises_p95():
    from bench.pipeline_runner import recommend_tiers

    tiers = recommend_tiers(_cells(), _config_by_id(), min_repeats=3)
    assert tiers["cheap"]["config"] == "anon-cheap"
    assert tiers["fast"]["config"] == "anon-cheap"
    assert tiers["fast"]["config"] == tiers["cheap"]["config"], "coincidence is allowed and reported"
    notes = " ".join(tiers["cheap"].get("notes", []))
    assert "same" in notes.lower() or "coincid" in notes.lower()


def test_low_sample_cells_are_not_used_for_ranking():
    from bench.pipeline_runner import recommend_tiers

    cells = copy.deepcopy(_cells())
    for c in cells:
        c["n"] = 1
    tiers = recommend_tiers(cells, _config_by_id(), min_repeats=3)
    assert tiers["best"]["state"] == "insufficient_samples"
    assert tiers["best"]["config"] is None


def test_mock_rows_never_produce_a_measured_recommendation():
    from bench.pipeline_runner import recommend_tiers

    cells = copy.deepcopy(_cells())
    for c in cells:
        c["provenance"] = "mock"
    tiers = recommend_tiers(cells, _config_by_id(), min_repeats=3)
    for key in ("best", "best_private", "fast", "cheap"):
        assert tiers[key]["state"] == "provisional", tiers[key]
        assert tiers[key]["config"] is None


def test_hard_quality_gate_excludes_a_high_scorer_that_fails_gates():
    from bench.pipeline_runner import recommend_tiers

    cells = copy.deepcopy(_cells())
    cells[0]["accepted_rate"] = 0.34  # renders but usually rejected
    tiers = recommend_tiers(cells, _config_by_id(), min_repeats=3)
    assert tiers["best"]["config"] != "anon-strong"


def test_cost_per_success_counts_failures():
    from bench.pipeline_runner import cost_per_success

    assert cost_per_success(1.0, 2) == pytest.approx(0.5)
    assert cost_per_success(1.0, 0) is None


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _run_payload():
    return {
        "meta": {
            "campaign_id": "c1",
            "track": "pipeline",
            "started_at": "2026-10-20T10:00:00+00:00",
            "finished_at": "2026-10-20T10:30:00+00:00",
            "provenance": "measured",
            "mode": "measured",
            "phase": "compare",
            "repeats": 3,
            "harness_version": "1.1.0",
            "pipeline_version": "1.0.0",
            "catalog": {"source": "catalog.json", "sha256": "a" * 64, "fetched_at": "2026-10-20T09:00:00Z"},
            "git": {"sha": "deadbeef", "branch": "feat/x", "dirty": True, "dirty_files": 3},
            "prompt_hashes": {"front": "f" * 16, "builder": "b" * 16},
            "spend": {"usd": 1.23, "reserved_usd": 0.0, "monthly_remaining_usd": 8.77,
                      "initial_remaining_usd": 3.77, "calls": 12},
            "configs": [
                {"id": "cfg1", "label": "Cfg one", "tier": "best", "required_privacy": "any",
                 "stages": [{"role": "front", "model": "front-anon", "effort": "high",
                             "privacy": "anonymized", "fallback": []},
                            {"role": "builder", "model": "builder-anon", "effort": None,
                             "privacy": "anonymized", "fallback": ["vision-anon"]}]},
            ],
            "cases": [{"id": "photolith", "family": "static", "request": "five-stage flow"}],
            "tiers": {},
            "warnings": ["only 2 repeats", "catalog snapshot is dirty"],
        },
        "rows": [
            {
                "config": "cfg1", "case": "photolith", "rep": 0, "provenance": "measured",
                "budget_blocked": False, "usd": 0.12,
                "stage_results": {
                    "front": {"model": "front-anon", "latency_s": 1.1, "usd": 0.01,
                              "dispatched": True, "error": None},
                    "builder": {"model": "builder-anon", "latency_s": 3.4, "usd": 0.11,
                                "dispatched": True, "error": None},
                },
                "grade": {"quality": 0.85, "gates_passed": True, "accepted": True,
                          "gates": [{"name": "files_present", "passed": True, "detail": "spec.json"}],
                          "checks": {"five_stage_boxes": True}, "error": None},
                "artifacts": {"svg": "<svg xmlns='http://www.w3.org/2000/svg'><text>Run</text></svg>",
                              "svg_sha256": "c" * 64, "png_data_uri": None},
                "critic": {"findings": [], "blocking": 0, "malformed": False},
                "repair": {"attempted": False},
            }
        ],
        "summary": {"cells": [], "configs": []},
    }


def test_pipeline_report_is_self_contained_and_shows_stage_privacy(tmp_path):
    from bench.report import build_pipeline_report

    out = build_pipeline_report([_run_payload()], tmp_path / "report.html")
    text = out.read_text(encoding="utf-8")
    assert "http://" not in text.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in text
    assert "builder-anon" in text
    assert "anonymized" in text
    assert "Best private" in text or "best_private" in text
    assert "catalog.json" in text
    assert "deadbeef" in text


def test_report_flags_mock_runs_and_missing_samples(tmp_path):
    from bench.report import build_pipeline_report

    payload = _run_payload()
    payload["meta"]["provenance"] = "mock"
    payload["meta"]["warnings"] = ["mock data only"]
    for row in payload["rows"]:
        row["provenance"] = "mock"
    out = build_pipeline_report([payload], tmp_path / "report.html")
    text = out.read_text(encoding="utf-8")
    assert "mock" in text.lower()
    assert "not measured" in text.lower() or "provisional" in text.lower()


def test_report_embedded_json_is_parseable(tmp_path):
    from bench.report import build_pipeline_report, PIPELINE_DATA_MARKER

    payload = _run_payload()
    out = build_pipeline_report([payload], tmp_path / "report.html")
    text = out.read_text(encoding="utf-8")
    start = text.index(PIPELINE_DATA_MARKER) + len(PIPELINE_DATA_MARKER)
    end = text.index("</script>", start)
    data = json.loads(text[start:end].replace("<\\/", "</"))
    assert data["runs"][0]["meta"]["campaign_id"] == "c1"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _payload_two_models(price=1.0, privacy="private", max_output=8000):
    return {
        "object": "list",
        "type": "text",
        "data": [
            {
                "id": "m-one", "object": "model", "type": "text", "owned_by": "venice.ai",
                "model_spec": {
                    "name": "m-one", "privacy": privacy, "offline": False,
                    "pricing": {"input": {"usd": price}, "output": {"usd": price * 4},
                                "cache_input": {"usd": price / 10}},
                    "availableContextTokens": 100000, "maxCompletionTokens": max_output,
                    "capabilities": {"supportsVision": False, "supportsReasoningEffort": False,
                                     "supportsE2EE": False},
                },
            },
            {
                "id": "m-two", "object": "model", "type": "text", "owned_by": "venice.ai",
                "model_spec": {
                    "name": "m-two", "privacy": "anonymized", "offline": False,
                    "pricing": {"input": {"usd": 0.5}, "output": {"usd": 2.0},
                                "cache_input": {"usd": 0.05}},
                    "availableContextTokens": 100000, "maxCompletionTokens": max_output,
                    "capabilities": {"supportsVision": True, "supportsReasoningEffort": True,
                                     "reasoningEffortOptions": ["none", "high"],
                                     "supportsE2EE": False},
                },
            },
        ],
    }


def test_discovery_identical_snapshot_skips_inference(tmp_path):
    from bench.discovery import run_discovery

    first = run_discovery(payload=_payload_two_models(), state_dir=tmp_path)
    assert first["changes"]["identical"] is True
    assert first["inference_dispatched"] == 0
    assert first["skipped_reason"] == "no_changes"

    second = run_discovery(payload=_payload_two_models(), state_dir=tmp_path)
    assert second["changes"]["identical"] is True
    assert second["inference_dispatched"] == 0


def test_discovery_detects_price_and_privacy_changes(tmp_path):
    from bench.discovery import run_discovery

    run_discovery(payload=_payload_two_models(), state_dir=tmp_path)
    changed = run_discovery(payload=_payload_two_models(price=2.0, privacy="anonymized"),
                            state_dir=tmp_path)
    assert changed["changes"]["identical"] is False
    assert "m-one" in changed["changes"]["changed"]
    fields = set(changed["changes"]["changed"]["m-one"])
    assert {"input_usd", "privacy"} <= fields, fields
    # Discovery is still zero-spend; it only nominates candidates.
    assert changed["inference_dispatched"] == 0
    assert changed["candidates"]


def test_discovery_detects_added_and_removed(tmp_path):
    from bench.discovery import run_discovery

    run_discovery(payload=_payload_two_models(), state_dir=tmp_path)
    payload = _payload_two_models()
    payload["data"] = payload["data"][:1]
    payload["data"].append(copy.deepcopy(_payload_two_models()["data"][1]))
    payload["data"][1]["id"] = "m-three"
    payload["data"][1]["model_spec"]["name"] = "m-three"
    result = run_discovery(payload=payload, state_dir=tmp_path)
    assert result["changes"]["added"] == ["m-three"]
    assert result["changes"]["removed"] == ["m-two"]


def test_weekly_plan_is_dry_by_default_and_bounded(tmp_path):
    from bench.discovery import build_weekly_plan

    plan = build_weekly_plan(
        catalog=_catalog(tmp_path),
        discovery={"changes": {"identical": False, "added": ["m-three"]}},
        max_candidates=3,
    )
    assert plan["dry_run"] is True
    assert plan["dispatch_authorised"] is False
    assert len(plan["candidates"]) <= 3
    assert plan["projected_usd"] >= 0.0
    assert plan["promotion"] == "none"


def test_weekly_plan_skips_when_no_changes(tmp_path):
    from bench.discovery import build_weekly_plan

    plan = build_weekly_plan(
        catalog=_catalog(tmp_path),
        discovery={"changes": {"identical": True}},
        max_candidates=3,
    )
    assert plan["candidates"] == []
    assert plan["skipped_reason"] == "no_changes"


def _catalog(tmp_path):
    from bench.catalog import Catalog

    return Catalog.from_payload(_payload_two_models(), source="test")


def test_identical_daily_discovery_does_not_erase_a_pending_diff(tmp_path):
    """A quiet day must not hide a changed-candidate reevaluation.

    The old weekly path read only the last line of the discovery log, so one
    identical daily pass erased the pending diff and every later weekly run
    reported ``no_changes``.
    """
    from bench.discovery import load_pending, run_discovery, run_weekly

    run_discovery(payload=_payload_two_models(max_output=16384), state_dir=tmp_path)
    changed = run_discovery(payload=_payload_two_models(price=2.0, max_output=16384),
                            state_dir=tmp_path)
    assert changed["changes"]["identical"] is False
    assert changed["pending"]["written"] is True

    for _ in range(3):
        same = run_discovery(payload=_payload_two_models(price=2.0, max_output=16384),
                             state_dir=tmp_path)
        assert same["changes"]["identical"] is True
        assert same["pending"]["written"] is False, "an identical pass touched the pending diff"

    pending = load_pending(tmp_path)
    assert pending is not None
    assert pending["consumed_at"] is None
    assert pending["observations"] == 1

    plan = run_weekly(state_dir=tmp_path, dry_run=True)
    assert plan["discovery_source"] == "pending"
    assert plan["pending_discovery"]["used"] is True
    assert plan["candidates"], "the weekly plan lost the changed candidates"
    # Same shape as the real-run branch: {"consumed": False} is the dry-run answer.
    assert plan["pending_consumed"]["consumed"] is False, "a dry run must not consume the pending diff"
    assert load_pending(tmp_path)["consumed_at"] is None


def test_a_real_weekly_run_consumes_the_pending_diff_once(tmp_path):
    from bench.discovery import load_pending, run_discovery, run_weekly

    run_discovery(payload=_payload_two_models(max_output=16384), state_dir=tmp_path)
    run_discovery(payload=_payload_two_models(price=2.0, max_output=16384), state_dir=tmp_path)
    run_discovery(payload=_payload_two_models(price=2.0, max_output=16384),
                  state_dir=tmp_path)  # identical day

    real = run_weekly(state_dir=tmp_path, dry_run=False, authorised=True)
    assert real["pending_consumed"]["consumed"] is True
    assert load_pending(tmp_path)["consumed_at"]

    again = run_weekly(state_dir=tmp_path, dry_run=False, authorised=True)
    assert again["pending_consumed"]["consumed"] is False
    after = run_weekly(state_dir=tmp_path, dry_run=True)
    assert after["skipped_reason"] == "no_changes", "the consumed diff came back"
