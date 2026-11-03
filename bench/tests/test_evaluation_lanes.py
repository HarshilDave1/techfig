"""Evaluation lanes, matched coverage and pooled wall-clock timing.

The campaign mixes figure generation with critic controls, repair controls and
the clarification case. These tests pin the accounting: only figure cells are
ranked or priced, controls are reported on their own lanes, and latency is a
pooled end-to-end wall-clock sample rather than a maximum of per-cell maxima.
"""

from __future__ import annotations

import json

import pytest

from bench import scientific
from bench.pipeline_runner import (
    _percentile,
    aggregate_pipeline,
    evaluation_lane,
    recommend_tiers,
)


# ---------------------------------------------------------------------------
# Row and config helpers
# ---------------------------------------------------------------------------


def _row(
    config,
    case,
    *,
    lane="builder",
    quality=1.0,
    accepted=True,
    wall=1.0,
    usd=0.01,
    rep=0,
    config_stages=("front", "builder"),
    critic=None,
    repair=None,
    gates=None,
):
    return {
        "config": config,
        "config_label": config,
        "config_tier": "best",
        "required_privacy": "any",
        "case": case,
        "kind": "static",
        "lane": lane,
        "evaluation_lane": evaluation_lane(lane),
        "config_stages": list(config_stages),
        "rep": rep,
        "provenance": "measured",
        "budget_blocked": False,
        "budget_error": None,
        "indeterminate": False,
        "harness_error": None,
        "route_quarantine": None,
        "front_failed": False,
        "stage_results": {
            "front": {"latency_s": 0.5, "usd": usd / 2},
            "builder": {"latency_s": 0.5, "usd": usd / 2},
        },
        "calls": [],
        "grade": {
            "quality": quality,
            "gates_passed": bool(accepted),
            "accepted": bool(accepted),
            "gates": gates or [],
        },
        "first_pass_quality": quality,
        "wall_started_at": "2026-10-21T00:00:00+00:00" if wall is not None else None,
        "wall_finished_at": "2026-10-21T00:00:01+00:00" if wall is not None else None,
        "wall_elapsed_s": wall,
        "wall_timing": "measured" if wall is not None else "missing",
        "usd": usd,
        "critic": critic
        or {"findings": [], "blocking": 0, "malformed": False, "dispatched": False},
        "repair": repair or {"attempted": False},
        "artifacts": {},
    }


def _config(config_id, *, stages=("front", "builder")):
    from bench.stages import PipelineConfig, Stage

    return PipelineConfig(
        id=config_id,
        label=config_id,
        tier="best",
        required_privacy="any",
        stages={
            role: Stage(role=role, model="builder-anon", max_tokens=1024) for role in stages
        },
    )


# ---------------------------------------------------------------------------
# Lanes: figure generation only
# ---------------------------------------------------------------------------


def test_control_and_clarification_cells_never_enter_the_figure_ranking():
    rows = []
    for case in ("photolith", "oled_stack"):
        for rep in range(3):
            rows.append(_row("cfg-fig", case, rep=rep, usd=0.02))
    # A clarification row that failed: it must not drag figure acceptance down.
    rows.append(
        _row(
            "cfg-fig",
            "front_ambiguous_experiment",
            lane="front",
            quality=0.0,
            accepted=False,
            gates=[{"name": "front_clarification", "passed": False, "detail": "built anyway"}],
        )
    )
    # A *passing* critic control: it must not become a free accepted figure.
    rows.append(
        _row(
            "cfg-fig",
            "critic_control_A",
            lane="critic",
            quality=1.0,
            accepted=True,
            usd=0.50,
            config_stages=("front", "builder", "critic"),
            critic={
                "findings": [],
                "blocking": 0,
                "malformed": False,
                "dispatched": True,
                "control": {
                    "passed": True,
                    "missed": [],
                    "false_allegations": [],
                    "verdict_correct": True,
                    "fault_recall": 1.0,
                },
            },
        )
    )
    rows.append(
        _row(
            "cfg-repair",
            "repair_reflection_planted",
            lane="repair",
            usd=0.30,
            config_stages=("front", "builder", "critic", "repair"),
            repair={"attempted": True, "repair_success": True, "minimal_pass": True},
        )
    )

    summary = aggregate_pipeline(rows)

    figure = summary["lanes"]["figure_generation"]
    assert figure["scored"] is True
    assert [c["case"] for c in figure["cells"]] == ["photolith", "oled_stack"] * 1 or {
        c["case"] for c in figure["cells"]
    } == {"photolith", "oled_stack"}

    # Only the figure configuration is ranked, with figure-only denominators.
    assert [c["config"] for c in summary["configs"]] == ["cfg-fig"]
    ranked = summary["configs"][0]
    assert ranked["n"] == 6
    assert ranked["successes"] == 6
    assert ranked["quality_mean"] == 1.0
    assert ranked["cost_per_success"] == pytest.approx(0.12 / 6, rel=1e-6)

    # Controls are reported, separate, unscored and unpriced.
    for lane in ("clarification", "critic_control", "repair_control"):
        block = summary["lanes"][lane]
        assert block["scored"] is False
        assert all(c["cost_per_success"] is None for c in block["configs"])

    clarification = summary["lanes"]["clarification"]["cells"][0]
    assert clarification["lane_metrics"]["clarification_correct"] == 0
    critic = summary["lanes"]["critic_control"]["configs"][0]
    assert critic["lane_metrics"]["control_scored"] == 1
    assert critic["lane_metrics"]["control_passed"] == 1


def test_a_missing_critic_stage_is_not_measured_not_a_model_failure():
    rows = [
        _row("cfg-fig", "photolith", rep=rep) for rep in range(3)
    ] + [
        _row(
            "cfg-nocritic",
            "critic_control_A",
            lane="critic",
            quality=0.0,
            accepted=False,
            config_stages=("front", "builder"),
            critic={"findings": [], "blocking": 0, "malformed": False, "dispatched": False},
        )
    ]
    summary = aggregate_pipeline(rows)

    critic_lane = summary["lanes"]["critic_control"]
    assert critic_lane["scored"] is False
    metrics = critic_lane["configs"][0]["lane_metrics"]
    assert metrics["control_scored"] == 0
    assert metrics["not_measured_no_critic_stage"] == 1
    # And the no-critic configuration is not a ranked figure configuration.
    assert "cfg-nocritic" not in [c["config"] for c in summary["configs"]]


def test_recommend_tiers_ignores_control_cells_even_if_passed_straight_in():
    rows = [_row("cfg-fig", "photolith", rep=rep) for rep in range(3)] + [
        _row("cfg-fig", "critic_control_A", lane="critic", rep=rep, usd=0.5) for rep in range(3)
    ]
    summary = aggregate_pipeline(rows)
    tiers = recommend_tiers(
        summary["cells"],  # all lanes, deliberately
        {"cfg-fig": _config("cfg-fig")},
        min_repeats=3,
        expected_cases=summary["coverage"]["figure_cases"],
        coverage=summary["coverage"],
    )
    assert tiers["best"]["config"] == "cfg-fig"
    assert tiers["best"]["evidence"]["cases"] == 1
    assert tiers["best"]["evidence"]["n"] == 3


# ---------------------------------------------------------------------------
# Timing: pooled samples, end-to-end wall, legacy rows marked missing
# ---------------------------------------------------------------------------


def test_config_latency_is_the_pooled_quantile_not_the_max_of_cell_quantiles():
    rows = []
    # One slow cell (p95 = 10s) and six fast cells (p95 = 1s each).
    for rep, sample in enumerate([1.0, 1.0, 10.0]):
        rows.append(_row("cfg-fig", "slow-case", rep=rep, wall=sample))
    for case in ("c1", "c2", "c3", "c4", "c5", "c6"):
        for rep in range(3):
            rows.append(_row("cfg-fig", case, rep=rep, wall=1.0))

    summary = aggregate_pipeline(rows)
    config = summary["configs"][0]
    all_samples = [1.0, 1.0, 10.0] + [1.0] * 18

    assert config["latency_samples"] == 21
    assert config["latency_p95"] == _percentile(all_samples, 0.95) == 1.0
    assert config["latency_p95"] != max(
        cell["latency_p95"] for cell in summary["lanes"]["figure_generation"]["cells"]
    )
    assert config["latency_p50"] == _percentile(all_samples, 0.5)
    assert config["timing_basis"] == "pooled_wall_clock"


def test_legacy_rows_without_wall_timing_are_missing_and_never_backfilled():
    rows = [_row("cfg-fig", "photolith", rep=rep, wall=None) for rep in range(3)]
    rows[0]["latency_total_s"] = 4.5  # stage sum exists, wall clock does not

    summary = aggregate_pipeline(rows)
    cell = summary["lanes"]["figure_generation"]["cells"][0]
    assert cell["timing_basis"] == "missing"
    assert cell["latency_samples"] == []
    assert cell["latency_p50"] is None and cell["latency_p95"] is None
    assert cell["latency_missing"] == 3

    timing = summary["timing"]
    assert timing["end_to_end"]["samples"] == 0
    assert timing["end_to_end"]["p95"] is None
    assert "cfg-fig/photolith" in timing["end_to_end"]["missing_cells"]
    assert "never back-filled" in timing["legacy_rows"]

    tiers = recommend_tiers(
        summary["lanes"]["figure_generation"]["cells"],
        {"cfg-fig": _config("cfg-fig")},
        min_repeats=3,
        expected_cases=["photolith"],
        coverage=summary["coverage"],
    )
    assert tiers["fast"]["config"] is None
    assert any("wall-clock" in note for note in tiers["fast"]["notes"])


def test_pooled_stage_timing_aggregates_every_attempt():
    rows = [_row("cfg-fig", "photolith", rep=rep) for rep in range(3)]
    summary = aggregate_pipeline(rows)
    stage = summary["timing"]["stage"]["builder"]
    assert stage["samples"] == 3
    assert stage["p95"] == 0.5


# ---------------------------------------------------------------------------
# Matched coverage: >= 3 repeats on every scored figure case
# ---------------------------------------------------------------------------


def test_matched_coverage_rejects_a_configuration_that_skipped_a_case():
    rows = []
    for case in ("photolith", "oled_stack"):
        for rep in range(3):
            rows.append(_row("cfg-a", case, rep=rep))
    for rep in range(3):
        rows.append(_row("cfg-b", "photolith", rep=rep))

    summary = aggregate_pipeline(rows)
    coverage = summary["coverage"]
    assert coverage["figure_cases"] == ["oled_stack", "photolith"]
    assert coverage["matched"] is False
    assert coverage["configs"]["cfg-b"]["missing_cases"] == ["oled_stack"]
    assert coverage["matched_cases"] == ["photolith"]
    assert coverage["min_repeats"] == 3

    tiers = recommend_tiers(
        summary["lanes"]["figure_generation"]["cells"],
        {"cfg-a": _config("cfg-a"), "cfg-b": _config("cfg-b")},
        min_repeats=3,
        expected_cases=coverage["figure_cases"],
        coverage=coverage,
    )
    assert "cfg-b" in tiers["rejected"]
    assert any("coverage" in reason for reason in tiers["rejected"]["cfg-b"])
    assert tiers["best"]["config"] == "cfg-a"
    assert tiers["coverage"]["matched"] is False


def test_three_repeats_are_required_per_scored_case():
    rows = [
        _row("cfg-a", "photolith", rep=0),
        _row("cfg-a", "photolith", rep=1),
    ]
    summary = aggregate_pipeline(rows)
    coverage = summary["coverage"]
    assert coverage["configs"]["cfg-a"]["short_cases"] == {"photolith": 2}
    tiers = recommend_tiers(
        summary["lanes"]["figure_generation"]["cells"],
        {"cfg-a": _config("cfg-a")},
        min_repeats=3,
        expected_cases=["photolith"],
        coverage=coverage,
    )
    assert tiers["best"]["state"] == "insufficient_samples"


# ---------------------------------------------------------------------------
# Runner: wall timing persisted, lanes populated, gate crash is terminal
# ---------------------------------------------------------------------------


def test_runner_persists_wall_timing_and_lanes(tmp_path, catalog, pipeline_configs):
    from bench.pipeline_runner import run_campaign

    payload = run_campaign(
        configs=pipeline_configs[:1],
        cases=["photolith", "ambiguous_request"],
        repeats=2,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="lanes-wall",
        phase="compare",
        progress=False,
    )
    rows = payload["rows"]
    assert len(rows) == 4
    for row in rows:
        assert row["wall_timing"] == "measured", row
        assert row["wall_elapsed_s"] is not None and row["wall_elapsed_s"] >= 0.0
        assert row["wall_finished_at"] >= row["wall_started_at"]
    assert payload["meta"]["wall_elapsed_s"] is not None
    assert payload["meta"]["wall_elapsed_s"] > 0.0

    summary = payload["summary"]
    assert {c["case"] for c in summary["lanes"]["figure_generation"]["cells"]} == {"photolith"}
    assert {c["case"] for c in summary["lanes"]["clarification"]["cells"]} == {
        "ambiguous_request"
    }
    assert "ambiguous_request" not in summary["configs"][0]["coverage"]
    assert summary["timing"]["end_to_end"]["samples"] == 2
    assert summary["coverage"]["figure_cases"] == ["photolith"]


def test_gate_crash_halts_the_campaign_with_terminal_evidence(
    tmp_path, catalog, pipeline_configs, monkeypatch
):
    from bench import pipeline_runner

    def _boom(spec):
        raise RuntimeError("scorer bug")

    monkeypatch.setitem(scientific.CHECKS, "photolith", _boom)
    payload = pipeline_runner.run_campaign(
        configs=pipeline_configs[:1],
        cases=["photolith", "oled_stack"],
        repeats=2,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="gate-crash",
        phase="compare",
        progress=False,
    )

    assert len(payload["rows"]) == 1, "paid dispatch continued past a crashed scorer"
    row = payload["rows"][0]
    assert row["harness_fault"]["kind"] == "science_gate_crash"
    assert "science gate crashed" in row["harness_error"]
    assert row["grade"]["accepted"] is False
    # The model is not charged with the harness's crash.
    assert row["grade"]["quality"] == 0.0
    assert all(g["name"] != "semantic_science" for g in row["grade"]["gates"])

    meta = payload["meta"]
    assert meta["harness_faults"] == 1
    assert meta["harness_fault_kinds"] == ["science_gate_crash"]
    assert meta["paid_dispatch_stopped"] == "harness_attribution_error"

    on_disk = json.loads((tmp_path / "results" / "gate-crash" / "run.json").read_text())
    assert on_disk["meta"]["harness_faults"] == 1
    assert on_disk["rows"][0]["harness_fault"]["kind"] == "science_gate_crash"


def test_a_gate_crash_is_not_valid_evidence():
    from bench.pipeline_runner import _valid_as_evidence

    complete_audit = {
        "attached": True,
        "attribution": {"complete": True},
        "coverage": {"complete": True},
    }
    assert _valid_as_evidence({"mode": "measured", "audit": complete_audit}) is True
    crashed = {
        "mode": "measured",
        "harness_faults": 1,
        "harness_fault_kinds": ["science_gate_crash"],
        "audit": complete_audit,
    }
    assert _valid_as_evidence(crashed) is False


def test_report_renders_lanes_and_pooled_timing(tmp_path, catalog, pipeline_configs):
    from bench.pipeline_runner import run_campaign
    from bench.report import build_pipeline_report

    payload = run_campaign(
        configs=pipeline_configs[:1],
        cases=["photolith", "ambiguous_request"],
        repeats=2,
        mode="mock",
        catalog=catalog,
        results_dir=tmp_path / "results",
        campaign_id="report-lanes",
        phase="compare",
        progress=False,
    )
    out = build_pipeline_report([payload], tmp_path / "report.html")
    text = out.read_text(encoding="utf-8")
    assert "Figure-generation configurations only" in text
    assert "Clarification lane" in text
    assert "p50 wall" in text and "p95 wall" in text
    assert "end to end (wall)" in text
    assert "never back-filled" in text
