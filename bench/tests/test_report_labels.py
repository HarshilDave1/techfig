"""Report labels must match the provenance and scope of the number shown.

Two defects found in review were purely labelling, but both invited a reader to
believe more than the run supports:

* a mock campaign's table was headed "Measured configurations", even though the
  page badge and tier cards correctly said NOT MEASURED;
* "Spend this campaign" printed the shared ledger's lifetime dispatch count as
  if it were this campaign's call count.

These tests render a minimal run of each kind and assert the label a human
reads, not the internal field name.
"""

from __future__ import annotations

import json
from pathlib import Path


def _run(campaign_id: str, *, started: str, provenance: str, spend: dict) -> dict:
    mock = provenance != "measured"
    return {
        "meta": {
            "campaign_id": campaign_id,
            "track": "pipeline",
            "mode": "mock" if mock else "measured",
            "provenance": provenance,
            "phase": "compare",
            "started_at": started,
            "finished_at": started,
            "harness_version": "1.1.0",
            "pipeline_version": "1.0.0",
            "registry_version": "1.0.0",
            "prompt_hashes": {},
            "git": {"sha": "deadbeef", "short_sha": "deadbee", "branch": "test", "dirty": True},
            "repeats": 3,
            "catalog": {"source": "test", "sha256": "0" * 64, "n_models": 1},
            "configs": [],
            "warnings": [],
            "refused_configs": {},
            "budget": {"month": "2026-10", "initial_usd": 5.0, "monthly_usd": 10.0},
            "spend": spend,
            "harness_faults": 0,
            "pricing_basis": (
                "mock_no_spend" if mock
                else "usage_priced_estimate_from_provider_reported_tokens_not_a_provider_invoice"
            ),
            "valid_as_evidence": True,
            "audit": {
                "schema": "scintillate-call-audit-1.0",
                "version": "1.0.0",
                "required": True,
                "attached": True,
                "records": 2,
                "attribution": {"complete": True, "resolved_id": {"match": 2},
                                "usage_present": 2, "usage_missing": 0,
                                "over_reservation": 0, "harness_errors": 0},
                "coverage": {"expected": 2, "audited": 2, "missing": [], "extra": [],
                             "complete": True},
            },
            "tiers": {
                "best": {"state": "provisional"},
                "best_private": {"state": "provisional"},
                "fast": {"state": "provisional"},
                "cheap": {"state": "provisional"},
            },
        },
        "rows": [{"config": "cfg-a", "case": "photolith", "grade": {"quality": 0.8}}],
        "summary": {
            "cells": [
                {
                    "config": "cfg-a",
                    "config_label": "Fixture config",
                    "tier": "cheap",
                    "required_privacy": "any",
                    "case": "photolith",
                    "n": 1,
                    "provenance": provenance,
                    "quality_mean": 0.8,
                    "first_pass_mean": 0.8,
                    "gate_pass_rate": 1.0,
                    "accepted_rate": 1.0,
                    "successes": 1,
                }
            ],
            "configs": [
                {
                    "id": "cfg-a",
                    "label": "Fixture config",
                    "tier": "cheap",
                    "required_privacy": "any",
                    "stages": [],
                }
            ],
        },
    }


def _render(tmp_path, run: dict) -> str:
    from bench.report import render_pipeline_from_dir

    results = tmp_path / "pipeline"
    target = results / run["meta"]["campaign_id"] / "run.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(run), encoding="utf-8")
    out = render_pipeline_from_dir(results, results / "report.html")
    return Path(out).read_text(encoding="utf-8")


def test_mock_campaign_table_is_not_headed_measured(tmp_path):
    html = _render(
        tmp_path,
        _run(
            "20260101T000000Z_mock",
            started="2026-01-01T00:00:00+00:00",
            provenance="mock",
            spend={"usd": 0.0, "cumulative_month_usd": 0.0, "calls": 0},
        ),
    )

    assert "<h2>Measured configurations</h2>" not in html
    assert "mock run — not measurements" in html.lower()
    assert "NOT MEASURED" in html


def test_campaign_spend_shows_campaign_calls_not_ledger_lifetime(tmp_path):
    html = _render(
        tmp_path,
        _run(
            "20260102T000000Z_measured",
            started="2026-01-02T00:00:00+00:00",
            provenance="measured",
            spend={
                "usd": 0.25,
                "cumulative_month_usd": 1.75,
                "calls": 2,
                "ledger_dispatches": 9,
            },
        ),
    )

    row = html.split("Spend this campaign", 1)[1].split("</tr>", 1)[0]
    assert "calls 2" in row
    assert "ledger 9" in row.lower()


def test_runner_reports_campaign_dispatch_count_separately(tmp_path):
    """The runner must not store the ledger's lifetime count as the campaign's."""
    import inspect

    from bench import pipeline_runner

    src = inspect.getsource(pipeline_runner._run_campaign) if hasattr(
        pipeline_runner, "_run_campaign"
    ) else inspect.getsource(pipeline_runner)
    # The spend block must keep the campaign-scoped number and expose the
    # shared-ledger total under its own key.
    assert "ledger_dispatches" in src
    assert "campaign_dispatches" in src or "stage_invocations" in src
