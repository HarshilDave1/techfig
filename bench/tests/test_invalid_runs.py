"""Runs whose harness failed are excluded from measurement, never averaged in.

The 2026-10-20T205153Z canary produced two indeterminate cells because the
adapters recursed into the transport. Flagging it in ``INVALID_RUNS.json`` must
keep it out of the tier cards, gallery and measured-configuration table while
still showing it -- with its reason and committed spend -- as an exclusion.
"""

from __future__ import annotations

import json
from pathlib import Path


def _run(campaign_id: str, *, started: str, config_id: str, label: str, quality: float) -> dict:
    return {
        "meta": {
            "campaign_id": campaign_id,
            "track": "pipeline",
            "mode": "measured",
            "provenance": "measured",
            "phase": "compare",
            "started_at": started,
            "finished_at": started,
            "harness_version": "1.1.0",
            "pipeline_version": "1.0.0",
            "registry_version": "1.0.0",
            "prompt_hashes": {},
            "git": {"sha": "deadbeef", "short_sha": "deadbee", "branch": "test", "dirty": False},
            "repeats": 3,
            "catalog": {"source": "test", "sha256": "0" * 64, "n_models": 1},
            "configs": [],
            "warnings": [],
            "refused_configs": {},
            "budget": {"month": "2026-10", "initial_usd": 5.0, "monthly_usd": 10.0},
            "spend": {"usd": 0.5, "cumulative_month_usd": 0.5, "calls": 3},
            # A measured run is evidence only with a complete per-attempt audit.
            # These fixtures exist to test hand-flagging, so they carry one.
            "harness_faults": 0,
            "pricing_basis": "usage_priced_estimate_from_provider_reported_tokens_not_a_provider_invoice",
            "valid_as_evidence": True,
            "audit": {
                "schema": "scintillate-call-audit-1.0",
                "version": "1.0.0",
                "required": True,
                "attached": True,
                "records": 3,
                "attribution": {"complete": True, "resolved_id": {"match": 3},
                                "usage_present": 3, "usage_missing": 0,
                                "over_reservation": 0, "harness_errors": 0},
                "coverage": {"expected": 3, "audited": 3, "missing": [], "extra": [],
                             "complete": True},
            },
            "tiers": {
                "best": {"state": "provisional"},
                "best_private": {"state": "provisional"},
                "fast": {"state": "provisional"},
                "cheap": {"state": "provisional"},
            },
        },
        "rows": [{"config": config_id, "case": "photolith", "grade": {"quality": quality}}],
        "summary": {
            "cells": [
                {
                    "config": config_id,
                    "config_label": label,
                    "tier": "cheap",
                    "required_privacy": "any",
                    "case": "photolith",
                    "n": 1,
                    "provenance": "measured",
                    "quality_mean": quality,
                    "first_pass_mean": quality,
                    "gate_pass_rate": 1.0,
                    "accepted_rate": 1.0,
                    "successes": 1,
                }
            ],
            "configs": [
                {
                    "id": config_id,
                    "label": label,
                    "tier": "cheap",
                    "required_privacy": "any",
                    "stages": [],
                }
            ],
        },
    }


def _write(results: Path, run: dict) -> None:
    campaign = run["meta"]["campaign_id"]
    target = results / campaign / "run.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(run), encoding="utf-8")


def test_invalid_run_is_excluded_but_disclosed(tmp_path):
    from bench.report import render_pipeline_from_dir

    results = tmp_path / "pipeline"
    _write(results, _run("20260101T000000Z_valid", started="2026-01-01T00:00:00+00:00",
                         config_id="cfg-valid", label="Valid config label", quality=0.8))
    _write(results, _run("20260102T000000Z_broken", started="2026-01-02T00:00:00+00:00",
                         config_id="cfg-broken", label="Broken config label", quality=0.0))
    (results / "INVALID_RUNS.json").write_text(
        json.dumps(
            {
                "version": 1,
                "runs": {
                    "20260102T000000Z_broken": {
                        "flagged_at": "2026-01-02T01:00:00+00:00",
                        "reason": "harness recursion dispatched the same id twice",
                        "committed_usd": 0.0014,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    out = render_pipeline_from_dir(results, results / "report.html")
    html = Path(out).read_text(encoding="utf-8")

    assert "20260101T000000Z_valid" in html
    assert "20260102T000000Z_broken" in html
    assert "Excluded: invalid harness runs" in html
    assert "harness recursion dispatched the same id twice" in html
    assert "Not a model result" in html

    # The broken campaign's own config must not be presented as a measurement.
    assert "Broken config label" not in html
    assert "Valid config label" in html


def test_all_invalid_runs_refuse_to_render(tmp_path):
    from bench.report import render_pipeline_from_dir

    results = tmp_path / "pipeline"
    _write(results, _run("20260102T000000Z_broken", started="2026-01-02T00:00:00+00:00",
                         config_id="cfg-broken", label="Broken", quality=0.0))
    (results / "INVALID_RUNS.json").write_text(
        json.dumps({"runs": {"20260102T000000Z_broken": {"reason": "harness fault"}}}),
        encoding="utf-8",
    )

    try:
        render_pipeline_from_dir(results, results / "report.html")
    except SystemExit as exc:
        assert "refusing to render" in str(exc)
    else:  # pragma: no cover - fail closed
        raise AssertionError("an all-invalid results dir must not render as measured")


def test_load_pipeline_runs_annotates_and_latest_run_skips_invalid(tmp_path):
    from bench.pipeline_runner import latest_run, load_pipeline_runs

    results = tmp_path / "pipeline"
    _write(results, _run("20260101T000000Z_valid", started="2026-01-01T00:00:00+00:00",
                         config_id="cfg-valid", label="Valid", quality=0.8))
    _write(results, _run("20260102T000000Z_broken", started="2026-01-02T00:00:00+00:00",
                         config_id="cfg-broken", label="Broken", quality=0.0))
    (results / "INVALID_RUNS.json").write_text(
        json.dumps({"runs": {"20260102T000000Z_broken": {"reason": "harness fault"}}}),
        encoding="utf-8",
    )

    runs = load_pipeline_runs(results)
    assert runs[0]["meta"]["campaign_id"] == "20260102T000000Z_broken"
    assert runs[0]["invalid"]["reason"] == "harness fault"
    assert "invalid" not in runs[1]
    assert latest_run(results)["meta"]["campaign_id"] == "20260101T000000Z_valid"
