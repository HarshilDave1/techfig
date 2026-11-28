"""Pipeline campaign runner: screen configurations, then compare shortlisted ones.

One campaign is a bounded list of (config, case, repeat) cells. Each cell runs
front -> builder -> optional critic -> at most one repair, with every stage
going through the metered transport. Rows are written after every cell so a
crash leaves usable partial results, and each stage result is cached so a
resumed campaign reuses settled dispatches instead of paying twice.

Modes:

* ``measured`` -- real provider calls through ``MeteredTransport``.
* ``mock``    -- fixture model output through the REAL validator, renderer and
  deterministic checks. Provenance is ``mock`` and the recommendation engine
  refuses to rank it, so a fixture run cannot become a fake benchmark.
"""

from __future__ import annotations

import inspect
import json
import re
import statistics
import subprocess
import traceback
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import HARNESS_VERSION
from . import scientific
from . import route_policy as route_policy_mod
from .adapters import AppPipelineAdapter, MockAdapter, validate_and_render, svg_text_summary
from .audit import (
    AUDIT_FILENAME,
    CallAuditor,
    audit_coverage,
    summarise_auditor,
)
from .catalog import Catalog, load_default_catalog
from .ledger import BudgetExceeded, SpendLedger, utc_month
from .scoring import Gate, Grade
from .stages import PipelineConfig, Stage, load_configs, registry_version, select_configs
from .static_track import (
    StaticCase,
    acceptance,
    grade_front,
    grade_static,
    parse_critic,
    repair_preservation,
    select_cases,
    spec_policy,
)
from .transport import (
    AlreadyDispatched,
    FAULT_PRECEDENCE,
    FixtureTransport,
    HarnessAttributionError,
    MeteredTransport,
    RouteQuarantined,
)

PIPELINE_VERSION = "1.3.0"

# What a campaign's USD figure is, and is not. Printed into run.json and the
# report so nobody reads a usage-priced estimate as a provider invoice.
PRICING_BASIS = "usage_priced_estimate_from_provider_reported_tokens_not_a_provider_invoice"

MAX_REPAIR_ATTEMPTS = 1
ACCEPT_MIN_QUALITY = 0.5
MIN_REPEATS_FOR_RANKING = 3
MIN_ACCEPTED_RATE = 0.6
MIN_QUALITY_GATE = 0.5
MIN_PRESERVATION = 0.8

STAGE_PROVENANCE_MEASURED = "measured"
STAGE_PROVENANCE_MOCK = "mock"

# ---------------------------------------------------------------------------
# Evaluation lanes
#
# A campaign mixes four different questions into one cell list. Only the
# builder lane measures figure generation, so only it may be ranked, priced per
# accepted figure, or read as a model failure. Critic controls, repair controls
# and the clarification case are reported on their own lanes: a no-critic
# configuration must not look like a critic failure, and a control that passes
# must not be a free "success" in the cost-per-figure denominator.
# ---------------------------------------------------------------------------

FIGURE_GENERATION_LANE = "figure_generation"
LANES = (
    FIGURE_GENERATION_LANE,
    "clarification",
    "critic_control",
    "repair_control",
    "unknown",
)

_CASE_LANE_MAP = {
    "builder": FIGURE_GENERATION_LANE,
    "front": "clarification",
    "critic": "critic_control",
    "repair": "repair_control",
}


def evaluation_lane(case_lane: Any) -> str:
    return _CASE_LANE_MAP.get(str(case_lane or "").strip(), "unknown")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RESULTS_DIR = REPO_ROOT / "bench_results" / "pipeline"
DEFAULT_LEDGER_DIR = DEFAULT_RESULTS_DIR / "ledger"

# Preflight token model for projecting a campaign *before* it runs. Deliberately
# generous on input (the builder prompt carries the whole schema reference).
PROJECTION = {
    "front": (3000, 700),
    "builder": (9000, 3500),
    "critic": (6000, 500),
    "repair": (11000, 4000),
    "vision": (2000, 300),
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Nearest-rank percentile; ``None`` for an empty sample."""
    clean = sorted(float(v) for v in values if v is not None)
    if not clean:
        return None
    if len(clean) == 1:
        return round(clean[0], 4)
    index = max(0, min(len(clean) - 1, int(round(q * (len(clean) - 1)))))
    return round(clean[index], 4)


def _mean(values: Sequence[Optional[float]]) -> Optional[float]:
    present = [float(v) for v in values if v is not None]
    return round(sum(present) / len(present), 4) if present else None


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text)[:120]


def cost_per_success(usd_total: Optional[float], successes: float) -> Optional[float]:
    """Cost of one *accepted* figure. Failures are part of the numerator."""
    if usd_total is None or not successes:
        return None
    return round(float(usd_total) / float(successes), 6)


def git_state() -> Dict[str, Any]:
    def _git(*args: str) -> str:
        try:
            return subprocess.run(
                ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=15
            ).stdout.strip()
        except Exception:
            return ""

    status = _git("status", "--porcelain")
    dirty_files = [ln for ln in status.splitlines() if ln.strip()]
    return {
        "sha": _git("rev-parse", "HEAD"),
        "short_sha": _git("rev-parse", "--short", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(dirty_files),
        "dirty_files": len(dirty_files),
        "dirty_sample": dirty_files[:10],
    }


def prompt_hashes() -> Dict[str, str]:
    """Hashes of the prompts the campaign actually used, for comparability."""
    import hashlib

    from .static_track import CRITIC_SYSTEM, REPAIR_SYSTEM

    from .prompt import PROMPT_VERSION, SYSTEM_PROMPT

    return {
        "prompt_version": PROMPT_VERSION,
        "builder_system": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()[:16],
        "critic_system": hashlib.sha256(CRITIC_SYSTEM.encode()).hexdigest()[:16],
        "repair_system": hashlib.sha256(REPAIR_SYSTEM.encode()).hexdigest()[:16],
    }


# ---------------------------------------------------------------------------
# Preflight projection
# ---------------------------------------------------------------------------


def project_config_cost(config: PipelineConfig, catalog: Catalog) -> Dict[str, Any]:
    """Upper-ish estimate of what one cell of this config costs."""
    total = 0.0
    unknown: List[str] = []
    per_stage: Dict[str, float] = {}
    for role, stage in config.stages.items():
        info = catalog.get(stage.model)
        if info is None or not info.price_known:
            unknown.append(stage.model)
            continue
        expect_in, expect_out = PROJECTION.get(role, (4000, 1000))
        assert info.input_usd is not None and info.output_usd is not None
        usd = (expect_in * info.input_usd + expect_out * info.output_usd) / 1e6
        per_stage[role] = round(usd, 6)
        total += usd
    if config.stage("critic"):
        total += total * 0.35  # critic + possible repair, rough
    return {"usd_per_cell": round(total, 6), "per_stage": per_stage, "unknown_models": unknown}


def plan_campaign(
    configs: Sequence[PipelineConfig],
    cases: Sequence[StaticCase],
    *,
    repeats: int,
    catalog: Catalog,
    phase: str = "screen",
) -> Dict[str, Any]:
    cells = len(configs) * len(cases) * max(1, repeats)
    projections = {c.id: project_config_cost(c, catalog) for c in configs}
    unknown = sorted({m for p in projections.values() for m in p["unknown_models"]})
    projected = round(sum(p["usd_per_cell"] for p in projections.values()) * len(cases) * max(1, repeats), 4)
    return {
        "phase": phase,
        "configs": [c.id for c in configs],
        "cases": [c.id for c in cases],
        "repeats": max(1, repeats),
        "cells": cells,
        "projected_usd": projected,
        "per_config_usd_per_cell": {k: v["usd_per_cell"] for k, v in projections.items()},
        "unknown_models": unknown,
    }


# ---------------------------------------------------------------------------
# Running a campaign
# ---------------------------------------------------------------------------


def run_campaign(
    *,
    configs: Sequence[PipelineConfig],
    cases: Iterable[str | StaticCase],
    repeats: int = 1,
    mode: str = "mock",
    catalog: Optional[Catalog] = None,
    results_dir: Path | str = DEFAULT_RESULTS_DIR,
    campaign_id: Optional[str] = None,
    phase: str = "compare",
    ledger: Optional[SpendLedger] = None,
    transport_factory=None,
    resume: bool = False,
    max_cells: Optional[int] = None,
    progress: bool = True,
    bucket: str = "monthly",
    route_policy: Optional[route_policy_mod.RoutePolicy] = None,
) -> Dict[str, Any]:
    if mode not in ("measured", "mock"):
        raise ValueError(f"unknown mode {mode!r}")

    catalog = catalog or load_default_catalog()
    if catalog is None:
        raise SystemExit(
            "no catalog snapshot found; run `python -m bench discover` first "
            "(or set SCINTILLATE_EVAL_CATALOG)"
        )

    case_list = list(cases)
    if all(isinstance(c, str) for c in case_list):
        resolved_cases: List[StaticCase] = select_cases([str(c) for c in case_list])
    else:
        resolved_cases = [c for c in case_list if isinstance(c, StaticCase)]
        if len(resolved_cases) != len(case_list):
            raise ValueError("cases must be all ids or all StaticCase objects")

    # Fixture provenance is checked before anything is dispatched: a modified
    # review copy must stop the campaign, not quietly produce different numbers.
    provenance_problems = scientific.verify_provenance()
    if provenance_problems:
        raise SystemExit(
            "scientific fixture provenance failed: " + "; ".join(provenance_problems)
        )

    repeats = max(1, int(repeats))
    campaign_id = campaign_id or _make_campaign_id(phase)
    run_dir = Path(results_dir) / campaign_id
    run_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = run_dir / "stages"
    stage_dir.mkdir(parents=True, exist_ok=True)

    # --- evaluation-only route policy ----------------------------------------
    # A route that has already been observed ignoring a finite output budget is
    # refused before a reservation exists. That is what lets the controller
    # screen unrelated eligible arms without re-paying for a route the ledger
    # cannot bound; historical run.json/calls.jsonl are never rewritten.
    policy: Optional[route_policy_mod.RoutePolicy] = None
    if mode == "measured":
        policy = route_policy or route_policy_mod.RoutePolicy.load(
            route_policy_mod.RoutePolicy.default_path(results_dir)
        )

    # --- eligibility: an invalid config is refused, never "best effort" -------
    accepted_configs: List[PipelineConfig] = []
    refused: Dict[str, List[str]] = {}
    for config in configs:
        issues = config.validate(catalog)
        if issues:
            refused[config.id] = issues
        else:
            quarantine_issues = route_policy_mod.config_quarantine_issues(config, policy)
            if quarantine_issues:
                refused[config.id] = quarantine_issues
            else:
                accepted_configs.append(config)

    if not accepted_configs:
        raise SystemExit(
            "no dispatchable configuration: " + json.dumps(refused, indent=2)
        )

    # --- transport / adapter -------------------------------------------------
    spend = {"usd": 0.0, "reserved_usd": 0.0, "calls": 0}
    committed_before = 0.0
    auditor = None
    if mode == "mock":
        transport = FixtureTransport({}, provenance=STAGE_PROVENANCE_MOCK)
        adapter = MockAdapter(catalog)
        ledger = None
    else:
        ledger = ledger or SpendLedger(DEFAULT_LEDGER_DIR)
        # Campaign spend is a delta: the ledger is shared with every other
        # campaign and with cron, so its lifetime total is not this run's bill.
        committed_before = ledger.lifetime()
        # The audit sink exists before the first reservation: every paid attempt
        # must have somewhere durable to land before its output is accepted.
        auditor = CallAuditor(
            run_dir / AUDIT_FILENAME,
            campaign_id,
            harness_version=HARNESS_VERSION,
            catalog_sha256=catalog.sha256,
            mode=mode,
        )
        if transport_factory is not None:
            params = inspect.signature(transport_factory).parameters
            factory_kwargs: Dict[str, Any] = {}
            if "auditor" in params:
                factory_kwargs["auditor"] = auditor
            if "policy" in params:
                factory_kwargs["policy"] = policy
            transport = transport_factory(ledger, catalog, **factory_kwargs)
        else:
            transport = MeteredTransport(
                ledger, catalog, max_retries=0, bucket=bucket, auditor=auditor,
                policy=policy,
            )
        adapter = AppPipelineAdapter(transport, catalog)

    meta: Dict[str, Any] = {
        "campaign_id": campaign_id,
        "track": "pipeline",
        "mode": mode,
        "provenance": STAGE_PROVENANCE_MOCK if mode == "mock" else STAGE_PROVENANCE_MEASURED,
        "phase": phase,
        "started_at": _now(),
        "harness_version": HARNESS_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "science": scientific.campaign_metadata(),
        "registry_version": registry_version(),
        "prompt_hashes": prompt_hashes(),
        "git": git_state(),
        "repeats": repeats,
        "catalog": {
            "source": catalog.source,
            "sha256": catalog.sha256,
            "fetched_at": catalog.fetched_at,
            "n_models": len(catalog.models),
        },
        "configs": [c.to_public(catalog) for c in accepted_configs],
        "refused_configs": refused,
        "cases": [
            {
                "id": c.id,
                "family": "science" if c.kind == "science" else "static",
                "kind": c.kind,
                "request": c.request,
                "expect_clarification": c.expect_clarification,
                "checks": c.check_names,
                "semantic": c.semantic,
                "lane": c.lane,
                "notes": c.notes,
            }
            for c in resolved_cases
        ],
        "budget": ledger.summary() if ledger else None,
        # How the output term of every reservation was computed. A reader must
        # be able to tell that the reservation used the catalog ceiling and not
        # the stage's own `max_tokens`.
        "output_budget_policy": {
            "requested_limit_param_reasoning": "max_completion_tokens",
            "requested_limit_param_plain": "max_tokens",
            "reserved_output_tokens": "catalog_max_completion_tokens_ceiling",
            "assumes_provider_obeys_max_tokens": False,
            "fault_on_provider_exceeding_requested_limit": "output_cap_not_enforced",
            # Baseline arms carry effort=None. That omits `reasoning_effort`
            # entirely rather than inventing one; it does not disable thinking
            # and it does not make the requested limit authoritative. Whether
            # the provider honours `max_completion_tokens` is observed per call,
            # never assumed from the field being present.
            "effort_none_sends_reasoning_effort": False,
            "honoured_requested_limit_is_observed_not_assumed": True,
            "quarantine_on_unhonoured_output_cap": list(
                route_policy_mod.PROVIDER_INCOMPATIBLE_KINDS
            ),
            # When one call breaks several bounds at once, the reported fault is
            # the first entry here that applies; the audit keeps every flag.
            "fault_precedence": list(FAULT_PRECEDENCE),
        },
    }

    rows: List[Dict[str, Any]] = []
    stage_invocations = 0
    resumed_dispatches = 0
    budget_blocked = 0
    budget_error: Optional[str] = None
    unknown_usage = 0
    harness_faults = 0
    harness_fault_kinds: set = set()
    harness_error: Optional[str] = None
    cell_index = 0

    for config in accepted_configs:
        for case in resolved_cases:
            for rep in range(repeats):
                cell_index += 1
                if max_cells is not None and cell_index > max_cells:
                    break
                prefix = f"{campaign_id}/{_slug(config.id)}/{_slug(case.id)}/r{rep}"
                if progress:
                    print(f"[{cell_index}] {config.id} :: {case.id} :: rep {rep + 1}", flush=True)

                cell_wall_started = _now()
                try:
                    row = _run_cell(
                        prefix=prefix,
                        config=config,
                        case=case,
                        rep=rep,
                        adapter=adapter,
                        transport=transport,
                        mode=mode,
                        stage_dir=stage_dir,
                        resume=resume,
                        ledger=ledger,
                    )
                except (HarnessAttributionError, scientific.GateHarnessFault) as exc:
                    # Last line of defence. The per-stage handlers catch this,
                    # but a harness fault raised anywhere else must still end
                    # the campaign with a durable run.json: the 2026-10-21
                    # screen left only calls.jsonl because the exception
                    # escaped before the run file was written.
                    fault_call = getattr(exc, "call", None)
                    gate_crash = isinstance(exc, scientific.GateHarnessFault)
                    row = _harness_fault_row(
                        prefix=prefix,
                        config=config,
                        case=case,
                        rep=rep,
                        mode=mode,
                        error=str(exc),
                        kind=(
                            "science_gate_crash"
                            if gate_crash
                            else getattr(exc, "kind", "harness")
                        ),
                        attempt_id=getattr(exc, "attempt_id", ""),
                        fault_call=(
                            fault_call.to_dict() if fault_call is not None else None
                        ),
                        wall_started_at=cell_wall_started,
                    )
                rows.append(row)
                stage_invocations += row.pop("_stage_invocations", 0)
                resumed_dispatches += row.pop("_resumed", 0)
                row.pop("_budget_blocked", None)
                if row.get("budget_blocked"):
                    budget_blocked += 1
                    budget_error = row.get("budget_error")
                if row.get("harness_error"):
                    # A harness attribution fault is not a model failure and not
                    # something a wider sample can fix: stop paying for more
                    # calls until the harness can prove what it is calling.
                    harness_faults += 1
                    harness_error = row.get("harness_error")
                    harness_fault_kinds.add(
                        str((row.get("harness_fault") or {}).get("kind") or "harness")
                    )
                    if policy is not None:
                        _record_route_quarantine(
                            policy, row, meta,
                            catalog=catalog,
                            campaign_id=campaign_id,
                            run_dir=run_dir,
                        )
                if any(
                    s.get("usage_based") is False and s.get("usd")
                    for s in (row.get("stage_results") or {}).values()
                ):
                    unknown_usage += 1

                _write_run(run_dir, meta, rows, spend, transport)

                if harness_faults:
                    break
                if budget_blocked and budget_error:
                    break
            if harness_faults or (budget_blocked and budget_error):
                break
        if harness_faults or (budget_blocked and budget_error):
            break

    # Freeze spend after the loop.
    if ledger is not None:
        summary = ledger.summary()
        campaign_usd = round(max(0.0, summary["lifetime_committed_usd"] - committed_before), 8)
        spend = {
            # This campaign's own bill: lifetime delta, so a second campaign in
            # the same month does not inherit the first one's commitment.
            "usd": campaign_usd if mode == "measured" else 0.0,
            "cumulative_month_usd": summary["monthly_committed_usd"] if mode == "measured" else 0.0,
            "lifetime_committed_usd": summary["lifetime_committed_usd"],
            "monthly_remaining_usd": summary["monthly_remaining_usd"],
            "initial_remaining_usd": summary["initial_remaining_usd"],
            # The campaign's own dispatch count, not the ledger lifetime: the
            # ledger is shared by every manual and cron campaign, so its total
            # must never be printed as this campaign's call count.
            "calls": stage_invocations,
            "campaign_dispatches": stage_invocations,
            "ledger_dispatches": summary["dispatches"],
            "ledger_path": summary["ledger_path"],
        }
    else:
        spend = {
            "usd": 0.0,
            "cumulative_month_usd": 0.0,
            "lifetime_committed_usd": 0.0,
            "monthly_remaining_usd": None,
            "initial_remaining_usd": None,
            "calls": 0,
            "ledger_path": None,
            "note": "mock mode is not metered and is not spend",
        }

    meta["finished_at"] = _now()
    try:
        meta["wall_elapsed_s"] = round(
            max(
                0.0,
                (
                    datetime.fromisoformat(meta["finished_at"])
                    - datetime.fromisoformat(meta["started_at"])
                ).total_seconds(),
            ),
            4,
        )
    except ValueError:
        meta["wall_elapsed_s"] = None
    meta["dispatches"] = stage_invocations
    meta["resumed_dispatches"] = resumed_dispatches
    meta["budget_blocked"] = budget_blocked
    if budget_error:
        meta["budget_error"] = budget_error
    meta["harness_faults"] = harness_faults
    if harness_fault_kinds:
        meta["harness_fault_kinds"] = sorted(harness_fault_kinds)
    if harness_error:
        meta["harness_error"] = harness_error
        meta["paid_dispatch_stopped"] = "harness_attribution_error"
    meta["pricing_basis"] = (
        PRICING_BASIS if mode == "measured" else "mock_no_spend"
    )
    meta["audit"] = _audit_block(
        auditor, ledger, campaign_id, mode, resumed_dispatches,
        attached=(getattr(transport, "auditor", None) is auditor) if auditor is not None else False,
    )
    if policy is not None:
        # Durable, pre-dispatch route refusals and the evidence behind them.
        # A quarantined route stays refused for every later campaign until an
        # operator clears it with verification.
        meta["route_policy"] = policy.to_public()
        if meta.get("route_quarantine"):
            meta["paid_dispatch_stopped"] = "harness_attribution_error"
    meta["valid_as_evidence"] = _valid_as_evidence(meta)
    warnings = _warnings(rows, meta, configs=accepted_configs, refused=refused,
                         repeats=repeats, unknown_usage=unknown_usage)
    if harness_faults:
        warnings.insert(
            0,
            f"{harness_faults} cell(s) stopped on a harness fault "
            f"({sorted(harness_fault_kinds) or 'harness'}): {harness_error}; those calls are not "
            f"evidence about a model and paid dispatch was stopped",
        )
    for quarantined in meta.get("route_quarantine") or []:
        warnings.insert(
            0,
            f"route {quarantined['model']} quarantined for paid evaluation: "
            f"{quarantined['reason']} (requested {quarantined['requested_output_tokens']} "
            f"via {quarantined['output_limit_param']}, observed completion "
            f"{quarantined['observed_completion_tokens']}/reasoning "
            f"{quarantined['observed_reasoning_tokens']} against ceiling "
            f"{quarantined['catalog_ceiling_tokens']}); evidence "
            f"{quarantined['campaign_id']}/{quarantined['attempt_id']}",
        )
    meta["warnings"] = warnings

    summary = aggregate_pipeline(rows)
    figure_lane = summary["lanes"].get(FIGURE_GENERATION_LANE) or {}
    summary["tiers"] = recommend_tiers(
        figure_lane.get("cells") or [],
        {c.id: c for c in accepted_configs},
        min_repeats=MIN_REPEATS_FOR_RANKING,
        catalog=catalog,
        all_configs={c.id: c for c in load_configs()},
        expected_cases=summary["coverage"]["figure_cases"],
        coverage=summary["coverage"],
    )
    meta["tiers"] = summary["tiers"]

    payload = _write_run(run_dir, meta, rows, spend, transport, summary_override=summary)
    if progress:
        print(f"\ncampaign complete: {run_dir / 'run.json'}", flush=True)
    return payload


def _record_route_quarantine(
    policy: "route_policy_mod.RoutePolicy",
    row: Dict[str, Any],
    meta: Dict[str, Any],
    *,
    catalog: Catalog,
    campaign_id: str,
    run_dir: Path,
) -> Optional[Dict[str, Any]]:
    """Turn a provider-incompatible fault into durable, cited evidence.

    Only an exact measured call can quarantine a route: the record points at
    the attempt id, the requested limit, the catalog ceiling and the usage the
    provider reported. Nothing is inferred from prose and nothing is rounded.
    """
    fault = row.get("harness_fault") or {}
    kind = str(fault.get("kind") or "")
    attempt_id = str(fault.get("attempt_id") or "")
    calls = row.get("calls") or []
    target = next(
        (c for c in calls if str(c.get("attempt_id") or "") == attempt_id), None
    )
    if target is None and calls:
        target = calls[-1]
    info = catalog.get(str((target or {}).get("model") or "")) if target else None
    record = route_policy_mod.record_from_call(
        call=target,
        kind=kind,
        campaign_id=campaign_id,
        harness_version=HARNESS_VERSION,
        evidence=run_dir / AUDIT_FILENAME,
        catalog_ceiling=None if info is None else info.max_output,
    )
    if record is None:
        return None
    stored = policy.quarantine(record)
    meta.setdefault("route_quarantine", []).append(stored.to_dict())
    return stored.to_dict()


def _fault_stage_result(call: Dict[str, Any], error: str) -> Dict[str, Any]:
    """The stage result for a call that faulted after it was paid for.

    The adapter unwinds before it can return ``res.calls``, so a faulting stage
    otherwise has no stage result at all -- which made ``row["usd"]`` and the
    stage/cost aggregates under-report real spend that the ledger and
    ``calls.jsonl`` both hold. Everything here is measured, nothing inferred.
    """
    return {
        "model": call.get("model"),
        "fallback_used": False,
        "dispatched": True,
        "latency_s": _stage_latency([call]),
        "usd": _stage_usd([call]),
        "usage_based": _stage_usage([call]),
        "error": call.get("error"),
        "harness_error": error,
        "resumed": False,
        **_stage_audit_fields([call]),
    }


def _harness_fault_row(
    *,
    prefix: str,
    config: PipelineConfig,
    case: StaticCase,
    rep: int,
    mode: str,
    error: str,
    kind: str,
    attempt_id: str,
    fault_call: Optional[Dict[str, Any]] = None,
    wall_started_at: Optional[str] = None,
) -> Dict[str, Any]:
    """A terminal row for a harness fault that escaped the per-stage handlers.

    It carries the exact failure and, when the faulting attempt is known, its
    measured call: without that the paid attempt existed only in ``calls.jsonl``
    and the row under-counted a charge the ledger had already settled.
    """
    grade = Grade()
    grade.gates.append(Gate("harness_attribution", False, error[:300]))
    grade.quality = 0.0
    stage_results: Dict[str, Any] = {}
    calls: List[Dict[str, Any]] = []
    if fault_call is not None:
        calls.append(fault_call)
        role = str(fault_call.get("role") or "fault")
        stage_results[role] = _fault_stage_result(fault_call, error)
    row = _row(
        prefix,
        config,
        case,
        rep,
        mode,
        stage_results,  # no accepted stage payload
        grade,
        0.0,
        None,
        None,
        None,
        {"findings": [], "blocking": 0, "malformed": False, "dispatched": False,
         "false_positive": None},
        {"attempted": False, "attempts": 0, "preservation": None, "drift": False,
         "improved": False},
        False,
        None,
        0,
        0,
        calls=calls,
        indeterminate=True,
        harness_error=error,
        wall_started_at=wall_started_at,
    )
    row["harness_fault"] = {
        "kind": kind,
        "attempt_id": attempt_id,
        "error": error,
        "stopped": "paid_dispatch",
    }
    return row


def _run_cell(
    *,
    prefix: str,
    config: PipelineConfig,
    case: StaticCase,
    rep: int,
    adapter,
    transport,
    mode: str,
    stage_dir: Path,
    resume: bool,
    ledger: Optional[SpendLedger],
) -> Dict[str, Any]:
    # Wall clock for the whole cell, including deterministic validate/render/
    # cleanup: the first thing recorded and the last thing read in `_row`.
    wall_started_at = _now()
    stage_results: Dict[str, Any] = {}
    calls: List[Dict[str, Any]] = []
    invocations = 0
    resumed = 0
    budget_blocked = False
    budget_error: Optional[str] = None
    indeterminate = False
    indeterminate_error: Optional[str] = None
    harness_error: Optional[str] = None
    harness_fault: Optional[Dict[str, Any]] = None
    route_quarantine: Optional[str] = None
    front_failed = False
    critic_info: Dict[str, Any] = {"findings": [], "blocking": 0, "malformed": False,
                                   "dispatched": False, "false_positive": None}
    repair_info: Dict[str, Any] = {"attempted": False, "attempts": 0, "preservation": None,
                                   "drift": False, "improved": False}
    grade: Grade = Grade()
    first_pass_quality = 0.0
    spec: Optional[Dict[str, Any]] = None
    svg: Optional[str] = None
    png_preview: Optional[str] = None

    def _cached(role: str) -> Optional[Dict[str, Any]]:
        if not resume:
            return None
        path = stage_dir / f"{_slug(prefix)}__{role}.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _store(role: str, payload: Dict[str, Any]) -> None:
        path = stage_dir / f"{_slug(prefix)}__{role}.json"
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _indeterminate(role: str) -> bool:
        """True when the ledger has already seen this stage attempt.

        Two cases, both unreplayable without paying twice: the reservation is
        still open (the process died mid-call, cost unknown), or it settled but
        no payload was cached (the paid output was unusable). Either way the
        stage must not be dispatched again.
        """
        if ledger is None:
            return False
        return ledger.state(f"{prefix}/{role}#a0") is not None

    def _stop(exc: BaseException, role: str) -> None:
        """Record a pre-dispatch stop: policy refusal, budget, unresumable stage."""
        nonlocal budget_blocked, budget_error, indeterminate, indeterminate_error
        nonlocal harness_error, harness_fault, route_quarantine
        if isinstance(exc, HarnessAttributionError):
            # A paid call the harness cannot attribute. Not a model failure and
            # not resumable by re-dispatching: the money is already spent and
            # the audit says why. The campaign stops paid dispatch.
            indeterminate, indeterminate_error = True, str(exc)
            harness_error = str(exc)
            # Structured evidence, identical in shape to the outer guard's
            # `_harness_fault_row`: a reader must not have to parse prose to
            # learn which bound broke and which attempt carried the charge.
            harness_fault = {
                "kind": getattr(exc, "kind", "harness"),
                "attempt_id": getattr(exc, "attempt_id", ""),
                "error": str(exc),
                "stopped": "paid_dispatch",
            }
            # The adapter unwinds before it can hand back `res.calls`, so the
            # paid attempt exists only on this exception. Persist it into the
            # row and the stage block, or run.json under-counts real spend that
            # calls.jsonl and the ledger both hold.
            fault_call = getattr(exc, "call", None)
            if fault_call is not None:
                payload = fault_call.to_dict()
                calls.append(payload)
                stage_results.setdefault(role, _fault_stage_result(payload, str(exc)))
        elif isinstance(exc, RouteQuarantined):
            # Zero-cost refusal: no reservation existed, nothing was measured,
            # so this must not be reported as a harness fault or a model result.
            route_quarantine = str(exc)
        elif isinstance(exc, AlreadyDispatched):
            indeterminate, indeterminate_error = True, str(exc)
        else:
            budget_blocked, budget_error = True, str(exc)

    def _blocked_row() -> Dict[str, Any]:
        grade = Grade()
        if harness_error:
            grade.gates.append(Gate("harness_attribution", False, harness_error[:300]))
        if route_quarantine:
            grade.gates.append(Gate("route_available", False, route_quarantine[:300]))
        if budget_blocked:
            grade.gates.append(Gate("budget_available", False, (budget_error or "")[:300]))
        elif not harness_error and not route_quarantine:
            grade.gates.append(
                Gate("resume_payload_available", False, (indeterminate_error or "")[:300])
            )
        row = _row(prefix, config, case, rep, mode, stage_results, grade, 0.0,
                   spec, svg, png_preview, critic_info, repair_info, budget_blocked,
                   budget_error, invocations, resumed, calls=calls,
                   indeterminate=indeterminate, harness_error=harness_error,
                   route_quarantine=route_quarantine, wall_started_at=wall_started_at)
        if harness_fault is not None:
            # Same shape as the outer guard's `_harness_fault_row`, so a
            # per-stage catch and an escaped fault are equally reportable.
            row["harness_fault"] = dict(harness_fault)
        return row

    def _gate_crash(exc: scientific.GateHarnessFault) -> Dict[str, Any]:
        """A gate that raised: terminal harness evidence, never a model loss.

        The cell keeps its stage results, calls and spend; the run is marked
        invalid and paid dispatch stops. Scoring the crash as a model failure
        would invent a loss the model did not commit.
        """
        nonlocal harness_error, harness_fault, indeterminate
        harness_error = f"science gate crashed: {exc}"
        indeterminate = True
        harness_fault = {
            "kind": "science_gate_crash",
            "attempt_id": "",
            "error": harness_error,
            "stopped": "science_gate",
        }
        return _blocked_row()

    def _blocked() -> bool:
        return budget_blocked or indeterminate or route_quarantine is not None

    # ---------------------------------------------------------------- front
    front_stage = config.stage("front")
    assert front_stage is not None
    cached_front = _cached("front")
    if cached_front is not None:
        brief = cached_front.get("brief")
        stage_results["front"] = {**cached_front.get("result", {}), "resumed": True}
        calls.extend(cached_front.get("calls") or [])
        resumed += 1
    elif _indeterminate("front"):
        indeterminate = True
        indeterminate_error = (
            "front dispatch is already in the ledger but its payload was not cached; "
            "refusing to re-dispatch (resume from a fresh campaign id to re-measure)"
        )
        brief = None
    else:
        invocations += 1
        try:
            res = adapter.plan(prefix, case, front_stage)
        except (BudgetExceeded, AlreadyDispatched, HarnessAttributionError, RouteQuarantined) as exc:
            _stop(exc, "front")
            res = None
        if res is None:
            brief = None
        else:
            calls.extend(res.calls)
            brief = res.payload if res.ok else None
            stage_results["front"] = {
                "model": res.model,
                "fallback_used": res.fallback_used,
                "dispatched": res.dispatched,
                "latency_s": _stage_latency(res.calls),
                "usd": _stage_usd(res.calls),
                "usage_based": _stage_usage(res.calls),
                "error": res.error,
                "resumed": False,
                **_stage_audit_fields(res.calls),
            }
            if res.ok:
                _store("front", {"brief": brief, "result": stage_results["front"],
                                 "calls": res.calls})

    front_grade = (
        grade_front(case, brief)
        if brief is not None
        else {"passed": False, "checks": {}, "reasons": ["no brief (front stage failed)"]}
    )

    if _blocked():
        return _blocked_row()

    # ------------------------------------------------- clarification branch
    if case.expect_clarification:
        grade = Grade()
        grade.gates.append(
            Gate("front_clarification", front_grade["passed"],
                 "; ".join(front_grade["reasons"])[:300] or "asked before spending")
        )
        # The point of clarification is that no builder call happens. Record it
        # as a gate so "asked nicely but built anyway" cannot pass.
        grade.gates.append(
            Gate(
                "builder_not_dispatched",
                "builder" not in stage_results,
                "builder was not dispatched" if "builder" not in stage_results else "builder was dispatched",
            )
        )
        grade.quality = 1.0 if front_grade["passed"] else 0.0
        grade.checks = dict(front_grade["checks"])
        first_pass_quality = grade.quality
        return _row(prefix, config, case, rep, mode, stage_results, grade, first_pass_quality,
                    spec, svg, png_preview, critic_info, repair_info, budget_blocked,
                    budget_error, invocations, resumed, calls=calls,
                    harness_error=harness_error, wall_started_at=wall_started_at)

    # A front stage that produced no brief cannot yield an accepted figure, so
    # the builder must not be dispatched with an empty brief: that call would be
    # paid for and could never pass the front_brief gate.
    if brief is None:
        grade = Grade()
        grade.gates.append(
            Gate("front_brief", False, "; ".join(front_grade["reasons"])[:300] or "front produced no brief")
        )
        grade.quality = 0.0
        row = _row(prefix, config, case, rep, mode, stage_results, grade, 0.0,
                   spec, svg, png_preview, critic_info, repair_info, budget_blocked,
                   budget_error, invocations, resumed, calls=calls,
                   harness_error=harness_error, wall_started_at=wall_started_at)
        row["front_failed"] = True
        return row

    # --------------------------------------------------------------- builder
    builder_stage = config.stage("builder")
    assert builder_stage is not None
    cached_build = _cached("builder")
    if cached_build is not None:
        spec = cached_build.get("spec")
        stage_results["builder"] = {**cached_build.get("result", {}), "resumed": True}
        calls.extend(cached_build.get("calls") or [])
        resumed += 1
    elif _indeterminate("builder"):
        indeterminate = True
        indeterminate_error = (
            "builder dispatch is already in the ledger but its payload was not cached; "
            "refusing to re-dispatch (resume from a fresh campaign id to re-measure)"
        )
    else:
        invocations += 1
        try:
            res = adapter.build(prefix, case, brief, builder_stage)
        except (BudgetExceeded, AlreadyDispatched, HarnessAttributionError, RouteQuarantined) as exc:
            _stop(exc, "builder")
            res = None
        if res is not None:
            calls.extend(res.calls)
            stage_results["builder"] = {
                "model": res.model,
                "fallback_used": res.fallback_used,
                "dispatched": res.dispatched,
                "latency_s": _stage_latency(res.calls),
                "usd": _stage_usd(res.calls),
                "usage_based": _stage_usage(res.calls),
                "error": res.error,
                "resumed": False,
                **_stage_audit_fields(res.calls),
            }
            if res.ok:
                spec = res.payload.get("spec")
                _store("builder", {"spec": spec, "result": stage_results["builder"],
                                   "calls": res.calls})

    if _blocked():
        return _blocked_row()

    # ------------------------------------------------- validate + render + grade
    policy = spec_policy(spec) if spec is not None else ["no spec produced"]
    rendered = validate_and_render(spec, want_png=True) if spec is not None else {
        "issues": [], "svg": None, "png_bytes": None, "render_error": None, "svg_sha256": None
    }
    svg = rendered.get("svg")
    if rendered.get("png_bytes"):
        import base64

        png_preview = "data:image/png;base64," + base64.b64encode(rendered["png_bytes"]).decode()

    try:
        grade = grade_static(case, spec, svg or "", app_issues=rendered["issues"], policy=policy)
    except scientific.GateHarnessFault as exc:
        return _gate_crash(exc)
    if not front_grade["passed"]:
        grade.gates.append(Gate("front_brief", False, "; ".join(front_grade["reasons"])[:300]))
        grade.quality = 0.0
    if "science_preservation" in front_grade["checks"]:
        # A proceed brief that dropped a governing constraint is a front failure,
        # and it is reported on the builder row so the loss is visible.
        grade.checks.update(
            {k: v for k, v in front_grade["checks"].items() if k.startswith("science_")}
        )
        grade.gates.append(
            Gate(
                "front_science",
                front_grade["checks"]["science_preservation"],
                "; ".join(front_grade["reasons"])[:300] or "governing constraints preserved",
            )
        )
        if not front_grade["checks"]["science_preservation"]:
            grade.quality = 0.0
    first_pass_quality = grade.quality

    # Deterministic truth for the science lanes: computed once before the critic
    # so a clean figure's blocking findings can be recognised as unsupported
    # before any paid repair is dispatched. A gate that raises is a harness
    # fault, not a model failure, and stops the campaign with the cell intact.
    try:
        semantic_before: List[str] = (
            scientific.semantic_faults(case.semantic, spec)
            if (case.semantic and spec is not None)
            else []
        )
    except scientific.GateHarnessFault as exc:
        return _gate_crash(exc)
    semantic_after: List[str] = list(semantic_before)
    final_issues: List[str] = list(rendered.get("issues") or [])

    # ----------------------------------------------------------------- critic
    critic_stage = config.stage("critic")
    after_spec = spec
    if critic_stage is not None and svg:
        cached_critic = _cached("critic")
        if cached_critic is not None:
            critic_text = cached_critic.get("text")
            stage_results["critic"] = {**cached_critic.get("result", {}), "resumed": True}
            calls.extend(cached_critic.get("calls") or [])
            resumed += 1
        elif _indeterminate("critic"):
            critic_text = None
            indeterminate = True
            indeterminate_error = (
                "critic dispatch is already in the ledger but its payload was not cached; "
                "refusing to re-dispatch"
            )
        else:
            invocations += 1
            try:
                res = adapter.critique(prefix, case, spec, svg, critic_stage)
            except (BudgetExceeded, AlreadyDispatched, HarnessAttributionError, RouteQuarantined) as exc:
                _stop(exc, "critic")
                res = None
            critic_text = None
            if res is not None:
                calls.extend(res.calls)
                stage_results["critic"] = {
                    "model": res.model,
                    "fallback_used": res.fallback_used,
                    "dispatched": res.dispatched,
                    "latency_s": _stage_latency(res.calls),
                    "usd": _stage_usd(res.calls),
                    "usage_based": _stage_usage(res.calls),
                    "error": res.error,
                    "resumed": False,
                    **_stage_audit_fields(res.calls),
                }
                if res.ok:
                    critic_text = res.payload
                    _store("critic", {"text": critic_text, "result": stage_results["critic"],
                                      "calls": res.calls})

        if critic_text is not None:
            parsed = parse_critic(critic_text)
            critic_info = {
                "findings": parsed["findings"],
                "blocking": parsed["blocking"],
                "malformed": not parsed["ok"],
                "error": parsed["error"],
                "summary": parsed.get("summary", ""),
                "dispatched": True,
                "false_positive": bool(parsed["blocking"]) and grade.gates_passed and grade.task_score >= 0.95,
            }
            repair_stage = config.stage("repair")
            # Frozen critic controls are graded on fault recall and false
            # allegations, so their planted faults must never trigger a repair.
            if case.critic_control:
                truth = scientific.control_truth()[case.critic_control]
                critic_info["control"] = scientific.score_critic_control(
                    planted=list(truth["planted_faults"]),
                    expected_verdict=truth["expected_verdict"],
                    findings=parsed["findings"],
                    parsed_ok=parsed["ok"],
                )
                critic_info["false_positive"] = bool(critic_info["control"]["false_allegations"])
            # A blocking finding against a figure whose deterministic science and
            # app validation are both clean is a false allegation: record it and
            # do not spend a repair call on it.
            semantic_clean = (
                case.semantic is not None
                and not semantic_before
                and bool(svg)
                and not rendered.get("issues")
                and grade.gates_passed
            )
            if parsed["blocking"] and semantic_clean and not case.critic_control:
                critic_info["false_positive"] = True
                critic_info["suppressed_repair"] = (
                    "deterministic semantic check is clean; blocking findings are unsupported"
                )
            can_repair = (
                parsed["blocking"]
                and repair_stage is not None
                and MAX_REPAIR_ATTEMPTS
                and case.max_repairs > 0
                and not semantic_clean
                and not case.critic_control
            )
            if can_repair:
                cached_repair = _cached("repair")
                repair_text = None
                if cached_repair is not None:
                    repair_text = cached_repair.get("text")
                    stage_results["repair"] = {**cached_repair.get("result", {}), "resumed": True}
                    calls.extend(cached_repair.get("calls") or [])
                    resumed += 1
                elif _indeterminate("repair"):
                    indeterminate = True
                    indeterminate_error = (
                        "repair dispatch is already in the ledger but its payload was not cached; "
                        "refusing to re-dispatch"
                    )
                else:
                    invocations += 1
                    try:
                        rep_res = adapter.repair(prefix, case, spec, parsed["findings"], repair_stage)
                    except (BudgetExceeded, AlreadyDispatched, HarnessAttributionError, RouteQuarantined) as exc:
                        _stop(exc, "repair")
                        rep_res = None
                    if rep_res is not None:
                        calls.extend(rep_res.calls)
                        stage_results["repair"] = {
                            "model": rep_res.model,
                            "fallback_used": rep_res.fallback_used,
                            "dispatched": rep_res.dispatched,
                            "latency_s": _stage_latency(rep_res.calls),
                            "usd": _stage_usd(rep_res.calls),
                            "usage_based": _stage_usage(rep_res.calls),
                            "error": rep_res.error,
                            "resumed": False,
                            **_stage_audit_fields(rep_res.calls),
                        }
                        if rep_res.ok:
                            repair_text = rep_res.payload
                            _store("repair", {"text": repair_text,
                                              "result": stage_results["repair"],
                                              "calls": rep_res.calls})

                if repair_text:
                    repaired = _parse_spec(repair_text)
                    repair_info["attempted"] = True
                    repair_info["attempts"] = 1
                    if repaired is not None:
                        policy_after = spec_policy(repaired)
                        rendered_after = validate_and_render(repaired, want_png=True)
                        try:
                            grade_after = grade_static(
                                case, repaired, rendered_after.get("svg") or "",
                                app_issues=rendered_after["issues"], policy=policy_after,
                            )
                        except scientific.GateHarnessFault as exc:
                            return _gate_crash(exc)
                        preservation = repair_preservation(spec or {}, repaired)
                        repair_info.update(
                            preservation=preservation["preserved"],
                            missing_text=preservation["missing_text"][:8],
                            improved=grade_after.quality > grade.quality,
                            quality_before=grade.quality,
                            quality_after=grade_after.quality,
                        )
                        if preservation["preserved"] < MIN_PRESERVATION:
                            grade_after.gates.append(
                                Gate(
                                    "repair_preservation",
                                    False,
                                    f"only {preservation['preserved']:.0%} of the original elements "
                                    f"survived the repair (drift)",
                                )
                            )
                            repair_info["drift"] = True
                        if case.semantic:
                            try:
                                audit = scientific.minimal_repair(
                                    spec or {},
                                    repaired,
                                    case.semantic,
                                    case.repair_allowlist
                                    or scientific.allowlist_for(case.semantic, case.id),
                                )
                            except scientific.GateHarnessFault as exc:
                                return _gate_crash(exc)
                            repair_info.update(
                                faults_before=audit["faults_before"],
                                faults_after=audit["faults_after"],
                                changed_paths=audit["changed_paths"],
                                unrelated_changed_paths=audit["unrelated_changed_paths"],
                                semantic_drift=bool(audit["semantic_drift"] or repair_info.get("drift")),
                                minimal_pass=bool(audit["pass"]),
                                repair_success=bool(audit["faults_before"]) and not audit["faults_after"],
                            )
                            semantic_after = list(audit["faults_after"])
                            if not audit["pass"]:
                                grade_after.gates.append(
                                    Gate(
                                        "repair_minimal",
                                        False,
                                        f"unrelated changed paths: {audit['unrelated_changed_paths']}; "
                                        f"faults after: {audit['faults_after']}",
                                    )
                                )
                                grade_after.quality = 0.0
                        final_issues = list(rendered_after.get("issues") or [])
                        grade = grade_after
                        after_spec = repaired
                        svg = rendered_after.get("svg") or svg
                    else:
                        repair_info["parse_error"] = "repair output was not a JSON object"
    elif critic_stage is not None:
        critic_info["skipped"] = "no rendered svg to critique"

    # A critic or repair lane is graded on what that lane exists to measure, so
    # its planted faults (or a clean control) replace the builder grade.
    lane_grade = scientific.grade_lane(
        case.lane,
        app_issues=final_issues,
        rendered=bool(svg),
        critic_info=critic_info,
        repair_info=repair_info,
        semantic_before=semantic_before,
        semantic_after=semantic_after,
    )
    if lane_grade is not None:
        grade = lane_grade

    # A stop inside the critic/repair leg must fail the cell's gates exactly
    # like a stop in front/builder: budget_blocked alone is a ranking filter,
    # but the grade has to say why the figure is not accepted.
    if _blocked():
        if harness_error:
            grade.gates.append(Gate("harness_attribution", False, harness_error[:300]))
        if budget_blocked:
            grade.gates.append(Gate("budget_available", False, (budget_error or "")[:300]))
        if not harness_error and not budget_blocked:
            grade.gates.append(
                Gate("resume_payload_available", False, (indeterminate_error or "")[:300])
            )

    row = _row(prefix, config, case, rep, mode, stage_results, grade, first_pass_quality,
               after_spec, svg, png_preview, critic_info, repair_info, budget_blocked,
               budget_error, invocations, resumed, calls=calls,
               indeterminate=indeterminate, harness_error=harness_error,
               wall_started_at=wall_started_at)
    if harness_fault is not None:
        row["harness_fault"] = dict(harness_fault)
    return row


def _parse_spec(text: str) -> Optional[Dict[str, Any]]:
    from .static_track import _extract_json_object

    return _extract_json_object(text)


def _stage_latency(calls: List[Dict[str, Any]]) -> Optional[float]:
    values = [c.get("latency_s") for c in calls]
    return round(sum(v for v in values if v is not None), 4) if values else None


def _stage_usd(calls: List[Dict[str, Any]]) -> Optional[float]:
    if not calls:
        return None
    total = 0.0
    for call in calls:
        if call.get("usd") is None:
            return None
        total += call["usd"]
    return round(total, 8)


def _stage_usage(calls: List[Dict[str, Any]]) -> Optional[bool]:
    if not calls:
        return None
    return all(bool(c.get("usage_based")) for c in calls)


def _stage_audit_fields(calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Exact per-attempt evidence summarised at stage level.

    The full attempt list lives in ``row["calls"]`` and in the campaign's
    ``calls.jsonl``; this block keeps the stage result self-describing so a
    reader of the stage file alone can see real usage, not just a dollar total.
    """
    if not calls:
        return {"usage": None, "reserved_usd": None, "attempt_ids": []}
    present = [c for c in calls if c.get("usage_present")]
    usage = None
    if present:
        usage = {
            "input_tokens": sum(int(c.get("input_tokens") or 0) for c in present),
            "output_tokens": sum(int(c.get("output_tokens") or 0) for c in present),
            "reasoning_tokens": sum(int(c.get("reasoning_tokens") or 0) for c in present),
            "billable_output_tokens": sum(
                int(c.get("billable_output_tokens") or 0) for c in present
            ),
            "cached_tokens": sum(int(c.get("cached_tokens") or 0) for c in present),
            "exact_for_every_attempt": len(present) == len(calls),
            "anomalies": sorted(
                {a for c in present for a in (c.get("usage_anomalies") or [])}
            ),
        }
    reserved = [c.get("reserved_usd") for c in calls]
    return {
        "usage": usage,
        # The stage asked for ``requested_output_tokens``; the reservation used
        # ``reserved_tokens_out`` (the catalog ceiling). Both are kept so the
        # difference is visible instead of implied.
        "requested_output_tokens": sorted(
            {int(c.get("requested_output_tokens") or 0) for c in calls}
        ),
        "reserved_tokens_out": sorted(
            {int(c.get("reserved_tokens_out") or 0) for c in calls}
        ),
        "output_limit_param": sorted(
            {str(c.get("output_limit_param") or "") for c in calls}
        ),
        "reserved_usd": (
            None
            if any(r is None for r in reserved)
            else round(sum(float(r) for r in reserved if r is not None), 8)
        ),
        "attempt_ids": [str(c.get("attempt_id") or "") for c in calls],
        "resolved_ids": [str(c.get("upstream_model") or "") for c in calls],
        "resolved_id_status": sorted({str(c.get("resolved_id_status") or "") for c in calls}),
    }


def _row(
    prefix: str,
    config: PipelineConfig,
    case: StaticCase,
    rep: int,
    mode: str,
    stage_results: Dict[str, Any],
    grade: Grade,
    first_pass_quality: float,
    spec: Optional[Dict[str, Any]],
    svg: Optional[str],
    png_preview: Optional[str],
    critic_info: Dict[str, Any],
    repair_info: Dict[str, Any],
    budget_blocked: bool,
    budget_error: Optional[str],
    invocations: int,
    resumed: int,
    indeterminate: bool = False,
    calls: Optional[List[Dict[str, Any]]] = None,
    harness_error: Optional[str] = None,
    route_quarantine: Optional[str] = None,
    wall_started_at: Optional[str] = None,
) -> Dict[str, Any]:
    import hashlib

    calls = calls or []
    latencies = [v.get("latency_s") for v in stage_results.values() if v.get("latency_s") is not None]
    usds = [v.get("usd") for v in stage_results.values()]
    total_usd = None if any(u is None for u in usds) and usds else round(sum(u or 0.0 for u in usds), 8)
    grade_dict = grade.to_dict()
    accepted = bool(grade_dict["gates_passed"] and grade_dict["quality"] >= ACCEPT_MIN_QUALITY)
    grade_dict["accepted"] = accepted
    # End-to-end wall clock for this cell: start of the front stage to the end
    # of grading, so deterministic validation/render/cleanup are inside the
    # number. A row measured before this field existed is marked missing and is
    # never back-filled from the sum of stage latencies.
    wall_finished_at = _now()
    wall_elapsed_s: Optional[float] = None
    wall_timing = "missing"
    if wall_started_at:
        try:
            started = datetime.fromisoformat(str(wall_started_at))
            finished = datetime.fromisoformat(wall_finished_at)
            wall_elapsed_s = round(max(0.0, (finished - started).total_seconds()), 4)
            wall_timing = "measured"
        except ValueError:
            wall_timing = "invalid"
    row = {
        "config": config.id,
        "config_label": config.label,
        "config_tier": config.tier,
        "required_privacy": config.required_privacy,
        "case": case.id,
        "family": "science" if case.kind == "science" else "static",
        "lane": case.lane,
        # The clarification branch is chosen by `expect_clarification`, not by
        # the case's lane label: a static request that must be questioned is a
        # clarification cell and must never be scored as a figure.
        "evaluation_lane": (
            "clarification" if case.expect_clarification else evaluation_lane(case.lane)
        ),
        "config_stages": sorted(config.stages),
        "kind": case.kind,
        "rep": rep,
        "provenance": STAGE_PROVENANCE_MOCK if mode == "mock" else STAGE_PROVENANCE_MEASURED,
        "budget_blocked": budget_blocked,
        "budget_error": budget_error,
        # True when the ledger already holds this stage's attempt but no payload
        # could be reused: the cell was NOT re-dispatched and must not be read as
        # a model failure or as free.
        "indeterminate": indeterminate,
        # A harness attribution failure: the paid call happened but the harness
        # cannot prove which model answered (or that its cost was bounded).
        "harness_error": harness_error,
        # A zero-cost refusal: the route is quarantined for paid evaluation, so
        # this cell never reached the provider.
        "route_quarantine": route_quarantine,
        "front_failed": False,
        "stage_results": stage_results,
        # Exact per-attempt evidence: requested model, resolved id, returned
        # usage, reservation/charge correlation. Mirrors calls.jsonl so a single
        # run.json is enough to reproduce the cost without guessing.
        "calls": calls,
        "call_audit": {
            "attempt_ids": [str(c.get("attempt_id") or "") for c in calls],
            "resolved_ids": [str(c.get("upstream_model") or "") for c in calls],
            "resolved_id_status": sorted({str(c.get("resolved_id_status") or "") for c in calls}),
            "reserved_usd": (
                None
                if not calls or any(c.get("reserved_usd") is None for c in calls)
                else round(sum(c.get("reserved_usd") or 0.0 for c in calls), 8)
            ),
            "usage_priced_calls": sum(1 for c in calls if c.get("usage_based")),
            "over_reservation": sum(1 for c in calls if c.get("over_reservation")),
        },
        "grade": grade_dict,
        "first_pass_quality": round(first_pass_quality, 4),
        "latency_total_s": round(sum(v for v in latencies if v is not None), 4) if latencies else None,
        "wall_started_at": wall_started_at,
        "wall_finished_at": wall_finished_at if wall_started_at else None,
        "wall_elapsed_s": wall_elapsed_s,
        "wall_timing": wall_timing,
        "usd": total_usd,
        "critic": critic_info,
        "repair": repair_info,
        "artifacts": {
            "svg": (svg or "")[:200000] if svg else None,
            "svg_sha256": hashlib.sha256((svg or "").encode()).hexdigest() if svg else None,
            "png_data_uri": png_preview,
            "spec_sha256": hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
            if spec is not None
            else None,
        },
        "_stage_invocations": invocations,
        "_resumed": resumed,
        "_budget_blocked": budget_blocked,
    }
    return row


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def aggregate_pipeline(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate cells without mixing evaluation lanes or faking timing.

    Only ``figure_generation`` cells are ranked, priced per accepted figure or
    read as model quality. Clarification, critic-control and repair-control
    cells are aggregated on their own lanes with their own denominators, so a
    configuration without a critic cannot look like a critic failure and a
    passing control cannot become a free accepted figure.

    Latency is a *pooled* wall-clock sample: every per-attempt end-to-end
    elapsed time contributes one observation, and quantiles are taken over that
    pool. Rows measured before wall timing existed are counted as missing and
    are never back-filled from the sum of stage latencies.
    """
    by_cell: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in rows:
        by_cell.setdefault((row["config"], row["case"]), []).append(row)

    cells: List[Dict[str, Any]] = []
    for (config_id, case_id), attempts in sorted(by_cell.items()):
        first = attempts[0]
        lane = row_evaluation_lane(first)
        qualities = [a["grade"]["quality"] for a in attempts]
        first_pass = [a.get("first_pass_quality", 0.0) for a in attempts]
        accepted = [1.0 if a["grade"].get("accepted") else 0.0 for a in attempts]
        gates = [1.0 if a["grade"]["gates_passed"] else 0.0 for a in attempts]
        wall = [
            round(float(a["wall_elapsed_s"]), 4)
            for a in attempts
            if a.get("wall_elapsed_s") is not None
        ]
        wall_missing = sum(1 for a in attempts if a.get("wall_elapsed_s") is None)
        usds = [a.get("usd") for a in attempts]
        total_usd = None if any(u is None for u in usds) else round(sum(u or 0.0 for u in usds), 8)
        stage_lat: Dict[str, List[float]] = {}
        for attempt in attempts:
            for role, info in (attempt.get("stage_results") or {}).items():
                if info.get("latency_s") is not None:
                    stage_lat.setdefault(role, []).append(info["latency_s"])
        cells.append(
            {
                "config": config_id,
                "config_label": first.get("config_label", config_id),
                "tier": first.get("config_tier", ""),
                "required_privacy": first.get("required_privacy", "any"),
                "case": case_id,
                "lane": lane,
                "evaluation_lane": lane,
                "n": len(attempts),
                "provenance": first.get("provenance"),
                "quality_mean": _mean(qualities),
                "quality_stdev": round(statistics.stdev(qualities), 4) if len(qualities) > 1 else 0.0,
                "first_pass_mean": _mean(first_pass),
                "post_repair_mean": _mean(
                    [a["grade"]["quality"] for a in attempts if a.get("repair", {}).get("attempted")]
                ),
                "gate_pass_rate": _mean(gates),
                "accepted_rate": _mean(accepted),
                "successes": sum(accepted),
                # Pooled wall-clock samples for this cell (one per attempt).
                "latency_samples": wall,
                "latency_missing": wall_missing,
                "latency_p50": _percentile(wall, 0.5),
                "latency_p95": _percentile(wall, 0.95),
                "timing_basis": "wall_clock" if wall else "missing",
                "usd_total": total_usd,
                "usd_per_attempt": round(total_usd / len(attempts), 6) if total_usd is not None else None,
                "budget_blocked": sum(1 for a in attempts if a.get("budget_blocked")),
                "indeterminate": sum(1 for a in attempts if a.get("indeterminate")),
                "front_failed": sum(1 for a in attempts if a.get("front_failed")),
                "critic_configured": "critic" in (first.get("config_stages") or []),
                "critic": {
                    "runs": sum(1 for a in attempts if a.get("critic", {}).get("dispatched")),
                    "blocking": sum(a.get("critic", {}).get("blocking", 0) for a in attempts),
                    "malformed": sum(1 for a in attempts if a.get("critic", {}).get("malformed")),
                    "false_positive": sum(1 for a in attempts if a.get("critic", {}).get("false_positive")),
                },
                "repair": {
                    "attempted": sum(1 for a in attempts if a.get("repair", {}).get("attempted")),
                    "drift": sum(1 for a in attempts if a.get("repair", {}).get("drift")),
                    "improved": sum(1 for a in attempts if a.get("repair", {}).get("improved")),
                },
                "stage_latency_samples": stage_lat,
                "stage_latency_p50": {k: _percentile(v, 0.5) for k, v in stage_lat.items()},
                "stage_latency_p95": {k: _percentile(v, 0.95) for k, v in stage_lat.items()},
                "lane_metrics": _lane_metrics(attempts, lane),
                "gate_failures": _gate_failure_counts(attempts),
            }
        )

    lanes_out: Dict[str, Dict[str, Any]] = {}
    for lane in LANES:
        lane_cells = [c for c in cells if c["evaluation_lane"] == lane]
        if not lane_cells:
            continue
        lanes_out[lane] = {
            # Only figure generation is a model-quality question. The other
            # lanes are contract checks and are never ranked or priced.
            "scored": lane == FIGURE_GENERATION_LANE,
            "cells": lane_cells,
            "configs": _lane_configs(lane_cells, lane),
        }

    figure_cells = [c for c in cells if c["evaluation_lane"] == FIGURE_GENERATION_LANE]
    figure_configs = (lanes_out.get(FIGURE_GENERATION_LANE) or {}).get("configs") or []

    figure_cases = sorted({c["case"] for c in figure_cells})
    per_config: Dict[str, Dict[str, Any]] = {}
    for config_id in sorted({c["config"] for c in figure_cells}):
        config_cells = [c for c in figure_cells if c["config"] == config_id]
        seen = {c["case"]: c["n"] for c in config_cells}
        per_config[config_id] = {
            "cases": sorted(seen),
            "missing_cases": [case for case in figure_cases if case not in seen],
            "short_cases": {case: n for case, n in sorted(seen.items()) if n < MIN_REPEATS_FOR_RANKING},
            "n_min": min(seen.values()) if seen else 0,
        }
    coverage = {
        "lane": FIGURE_GENERATION_LANE,
        "figure_cases": figure_cases,
        "min_repeats": MIN_REPEATS_FOR_RANKING,
        "configs": per_config,
        "config_count": len(per_config),
        # Matched coverage: the case set every ranked configuration actually
        # repeated enough times. Anything less is not a comparison.
        "matched_cases": sorted(
            set.intersection(
                *[
                    {case for case, n in {c["case"]: c["n"] for c in figure_cells if c["config"] == cid}.items()
                     if n >= MIN_REPEATS_FOR_RANKING}
                    for cid in per_config
                ]
            )
            if per_config
            else set()
        ),
        "matched": bool(figure_cases)
        and all(
            not info["missing_cases"] and not info["short_cases"]
            for info in per_config.values()
        ),
        "note": (
            "A configuration is ranked only when every figure case has "
            f">= {MIN_REPEATS_FOR_RANKING} matched repeats for it."
        ),
    }

    wall_all = [v for c in figure_cells for v in (c["latency_samples"] or [])]
    stage_all: Dict[str, List[float]] = {}
    for cell in figure_cells:
        for role, values in (cell.get("stage_latency_samples") or {}).items():
            stage_all.setdefault(role, []).extend(values)
    timing = {
        "basis": "end_to_end_wall_clock_including_validation_render_cleanup",
        "unit": "seconds",
        "end_to_end": {
            "samples": len(wall_all),
            "p50": _percentile(wall_all, 0.5),
            "p95": _percentile(wall_all, 0.95),
            "missing_cells": [
                f"{c['config']}/{c['case']}" for c in figure_cells if c["timing_basis"] != "wall_clock"
            ],
        },
        "stage": {
            role: {
                "samples": len(values),
                "p50": _percentile(values, 0.5),
                "p95": _percentile(values, 0.95),
            }
            for role, values in sorted(stage_all.items())
        },
        "legacy_rows": "missing wall timing is reported as missing; it is never back-filled from stage sums",
    }

    configs = sorted(
        figure_configs, key=lambda c: c["quality_mean"] or 0.0, reverse=True
    )
    return {
        "cells": cells,
        "configs": configs,
        "lanes": lanes_out,
        "coverage": coverage,
        "timing": timing,
    }


def row_evaluation_lane(row: Dict[str, Any]) -> str:
    """The lane a row belongs to (explicit field first, then the case lane)."""
    explicit = str(row.get("evaluation_lane") or "").strip()
    if explicit:
        return explicit
    return evaluation_lane(row.get("lane"))


def _lane_metrics(attempts: List[Dict[str, Any]], lane: str) -> Dict[str, Any]:
    """What a control lane exists to measure, per cell.

    No-critic and no-repair configurations are counted as *not measured* on
    their lane instead of as failures: the stage they would need was never
    configured, so there is nothing about the model to learn from the row.
    """
    if lane == "critic_control":
        scored = [a for a in attempts if (a.get("critic") or {}).get("control")]
        controls = [(a["critic"]["control"] or {}) for a in scored]
        return {
            "control_scored": len(scored),
            "control_passed": sum(1 for c in controls if c.get("passed")),
            "false_allegations": sum(len(c.get("false_allegations") or []) for c in controls),
            "not_measured_no_critic_stage": sum(
                1
                for a in attempts
                if a.get("config_stages") is not None
                and "critic" not in a.get("config_stages")
            ),
        }
    if lane == "repair_control":
        return {
            "repair_attempted": sum(1 for a in attempts if (a.get("repair") or {}).get("attempted")),
            "repair_success": sum(1 for a in attempts if (a.get("repair") or {}).get("repair_success")),
            "minimal_pass": sum(1 for a in attempts if (a.get("repair") or {}).get("minimal_pass")),
            "not_measured_no_repair_stage": sum(
                1
                for a in attempts
                if a.get("config_stages") is not None
                and "repair" not in a.get("config_stages")
            ),
        }
    if lane == "clarification":
        gates = [
            {g.get("name"): g.get("passed") for g in (a.get("grade") or {}).get("gates", [])}
            for a in attempts
        ]
        return {
            "clarification_correct": sum(1 for g in gates if g.get("front_clarification")),
            "builder_dispatched": sum(
                1 for a in attempts if "builder" in (a.get("stage_results") or {})
            ),
        }
    return {}


def _lane_configs(lane_cells: List[Dict[str, Any]], lane: str) -> List[Dict[str, Any]]:
    by_config: Dict[str, List[Dict[str, Any]]] = {}
    for cell in lane_cells:
        by_config.setdefault(cell["config"], []).append(cell)
    out: List[Dict[str, Any]] = []
    for config_id, config_cells in sorted(by_config.items()):
        n = sum(c["n"] for c in config_cells)
        weights = [c["n"] for c in config_cells]
        samples = [v for c in config_cells for v in (c["latency_samples"] or [])]
        stage_samples: Dict[str, List[float]] = {}
        for cell in config_cells:
            for role, values in (cell.get("stage_latency_samples") or {}).items():
                stage_samples.setdefault(role, []).extend(values)
        usd_total = (
            round(sum(c["usd_total"] or 0.0 for c in config_cells), 8)
            if all(c["usd_total"] is not None for c in config_cells)
            else None
        )
        successes = sum(c["successes"] for c in config_cells)
        metrics: Dict[str, Any] = {}
        for cell in config_cells:
            for key, value in (cell.get("lane_metrics") or {}).items():
                metrics[key] = metrics.get(key, 0) + value
        out.append(
            {
                "config": config_id,
                "label": config_cells[0]["config_label"],
                "tier": config_cells[0]["tier"],
                "required_privacy": config_cells[0]["required_privacy"],
                "provenance": config_cells[0]["provenance"],
                "lane": lane,
                "scored": lane == FIGURE_GENERATION_LANE,
                "cases": len(config_cells),
                "n": n,
                "quality_mean": _weighted_mean([c["quality_mean"] for c in config_cells], weights),
                "accepted_rate": _weighted_mean([c["accepted_rate"] for c in config_cells], weights),
                "successes": successes,
                "latency_p50": _percentile(samples, 0.5),
                "latency_p95": _percentile(samples, 0.95),
                "latency_samples": len(samples),
                "latency_missing": sum(c.get("latency_missing", 0) for c in config_cells),
                "timing_basis": "pooled_wall_clock" if samples else "missing",
                "stage_latency_p50": {k: _percentile(v, 0.5) for k, v in sorted(stage_samples.items())},
                "stage_latency_p95": {k: _percentile(v, 0.95) for k, v in sorted(stage_samples.items())},
                "usd_total": usd_total,
                # Controls are contract checks: they never enter the
                # cost-per-accepted-figure denominator.
                "cost_per_success": (
                    cost_per_success(usd_total, successes)
                    if lane == FIGURE_GENERATION_LANE
                    else None
                ),
                "coverage": sorted(c["case"] for c in config_cells),
                "lane_metrics": metrics,
            }
        )
    return out


def _weighted_mean(values: Sequence[Optional[float]], weights: Sequence[float]) -> Optional[float]:
    pairs = [(v, w) for v, w in zip(values, weights) if v is not None and w]
    if not pairs:
        return None
    total = sum(w for _, w in pairs)
    return round(sum(v * w for v, w in pairs) / total, 4)


def _gate_failure_counts(attempts: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for attempt in attempts:
        for gate in attempt["grade"].get("gates", []):
            if gate.get("passed") is False:
                counts[gate["name"]] = counts.get(gate["name"], 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Tier recommendation
# ---------------------------------------------------------------------------


def _eligible(config_cells: List[Dict[str, Any]], config: Optional[PipelineConfig],
              min_repeats: int,
              expected_cases: Optional[Sequence[str]] = None) -> Tuple[bool, List[str]]:
    reasons: List[str] = []
    n_min = min((c["n"] for c in config_cells), default=0)
    if n_min < min_repeats:
        reasons.append(f"needs >= {min_repeats} repeats per case, has {n_min}")
    if expected_cases:
        measured = {c["case"] for c in config_cells}
        missing = [case for case in expected_cases if case not in measured]
        if missing:
            reasons.append(
                "coverage: matched figure case(s) not measured: " + ", ".join(sorted(missing))
            )
    accepted = _weighted_mean([c["accepted_rate"] for c in config_cells], [c["n"] for c in config_cells])
    quality = _weighted_mean([c["quality_mean"] for c in config_cells], [c["n"] for c in config_cells])
    if accepted is None or accepted < MIN_ACCEPTED_RATE:
        reasons.append(f"acceptance {accepted} below the {MIN_ACCEPTED_RATE:.0%} hard gate")
    if quality is None or quality < MIN_QUALITY_GATE:
        reasons.append(f"quality {quality} below the {MIN_QUALITY_GATE} hard gate")
    if config is None:
        reasons.append("configuration is not in the registry")
    return (not reasons, reasons)


def recommend_tiers(
    cells: List[Dict[str, Any]],
    configs: Dict[str, PipelineConfig],
    *,
    min_repeats: int = MIN_REPEATS_FOR_RANKING,
    catalog: Optional[Catalog] = None,
    all_configs: Optional[Dict[str, PipelineConfig]] = None,
    expected_cases: Optional[Sequence[str]] = None,
    coverage: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Rank the four tiers from measured *figure generation* evidence, or say why not.

    Hard gates come first: privacy, then matched coverage/sample size, then
    acceptance, then quality. A config that renders a beautiful wrong figure
    does not win, a control lane cannot enter the ranking, and Fast needs a
    pooled end-to-end wall-clock sample rather than a per-cell maximum.
    """
    measured = [
        c
        for c in cells
        if c.get("provenance") == "measured"
        and c.get("budget_blocked", 0) == 0
        and str(c.get("evaluation_lane", FIGURE_GENERATION_LANE)) == FIGURE_GENERATION_LANE
    ]
    by_config: Dict[str, List[Dict[str, Any]]] = {}
    for cell in measured:
        by_config.setdefault(cell["config"], []).append(cell)

    def _fresh(config_id: str) -> Dict[str, Any]:
        return {
            "config": None,
            "config_label": None,
            "state": "provisional",
            "required_privacy": None,
            "evidence": None,
            "notes": [],
            "hard_gates": {
                "min_repeats": min_repeats,
                "min_acceptance": MIN_ACCEPTED_RATE,
                "min_quality": MIN_QUALITY_GATE,
            },
        }

    tiers: Dict[str, Any] = {
        "best": _fresh("best"),
        "best_private": _fresh("best-private"),
        "fast": _fresh("fast"),
        "cheap": _fresh("cheap"),
    }

    if not measured:
        reason = (
            "no measured samples in this campaign (fixture/mock data is never ranked)"
            if cells
            else "no cells ran"
        )
        for key in tiers:
            tiers[key]["notes"] = [reason]
        tiers["provisional_candidates"] = _unmeasured_candidates(configs, all_configs, catalog)
        if coverage is not None:
            tiers["coverage"] = coverage
        return tiers

    evaluated: Dict[str, Dict[str, Any]] = {}
    rejected: Dict[str, List[str]] = {}
    for config_id, config_cells in by_config.items():
        config = configs.get(config_id)
        ok, reasons = _eligible(config_cells, config, min_repeats, expected_cases)
        n = sum(c["n"] for c in config_cells)
        quality = _weighted_mean([c["quality_mean"] for c in config_cells], [c["n"] for c in config_cells])
        accepted = _weighted_mean([c["accepted_rate"] for c in config_cells], [c["n"] for c in config_cells])
        usd_total = (
            round(sum(c["usd_total"] or 0.0 for c in config_cells), 8)
            if all(c["usd_total"] is not None for c in config_cells)
            else None
        )
        successes = sum(c["successes"] for c in config_cells)
        # Pooled sample quantiles, not the maximum of per-cell quantiles.
        wall_samples = [
            v for c in config_cells for v in (c.get("latency_samples") or [])
        ]
        entry = {
            "config": config_id,
            "config_label": config_cells[0]["config_label"],
            "required_privacy": config_cells[0]["required_privacy"],
            "n": n,
            "cases": len(config_cells),
            "quality_mean": quality,
            "accepted_rate": accepted,
            "successes": successes,
            "latency_p50": _percentile(wall_samples, 0.5),
            "latency_p95": _percentile(wall_samples, 0.95),
            "latency_samples": len(wall_samples),
            "latency_missing": sum(c.get("latency_missing", 0) for c in config_cells),
            "timing_basis": "pooled_wall_clock" if wall_samples else "missing",
            "stage_latency_p50": {
                role: _percentile(
                    [v for c in config_cells for v in (c.get("stage_latency_samples") or {}).get(role, [])],
                    0.5,
                )
                for role in sorted(
                    {role for c in config_cells for role in (c.get("stage_latency_samples") or {})}
                )
            },
            "stage_latency_p95": {
                role: _percentile(
                    [v for c in config_cells for v in (c.get("stage_latency_samples") or {}).get(role, [])],
                    0.95,
                )
                for role in sorted(
                    {role for c in config_cells for role in (c.get("stage_latency_samples") or {})}
                )
            },
            "usd_total": usd_total,
            "cost_per_success": cost_per_success(usd_total, successes),
            "eligible": ok,
            "reasons": reasons,
        }
        evaluated[config_id] = entry
        if not ok:
            rejected[config_id] = reasons

    eligible = [e for e in evaluated.values() if e["eligible"]]
    if not eligible:
        for key in tiers:
            tiers[key]["state"] = "insufficient_samples" if any(
                "repeats" in r for reasons in rejected.values() for r in reasons
            ) else "no_eligible_config"
            tiers[key]["notes"] = [
                f"{cid}: {'; '.join(reasons)}" for cid, reasons in sorted(rejected.items())
            ][:8]
        tiers["rejected"] = rejected
        tiers["provisional_candidates"] = _unmeasured_candidates(configs, all_configs, catalog)
        return tiers

    def _pick(pool: List[Dict[str, Any]], key: str, reverse: bool) -> Optional[Dict[str, Any]]:
        pool = [p for p in pool if p.get(key) is not None]
        if not pool:
            return None
        pool.sort(key=lambda p: (p[key], -(p.get("usd_total") or 0.0)), reverse=reverse)
        return pool[0]

    best = _pick(eligible, "quality_mean", True)
    private_pool = [e for e in eligible if e["required_privacy"] == "private"]
    best_private = _pick(private_pool, "quality_mean", True)
    fast = _pick(eligible, "latency_p95", False)
    cheap = _pick([e for e in eligible if e.get("cost_per_success") is not None], "cost_per_success", False)

    def _fill(key: str, winner: Optional[Dict[str, Any]], privacy: Optional[str] = None) -> None:
        tier = tiers[key]
        if winner is None:
            tier["state"] = "no_eligible_config"
            tier["notes"] = (
                ["no private configuration met the hard gates"]
                if privacy == "private"
                else ["no configuration met the hard gates"]
            )
            return
        tier.update(
            config=winner["config"],
            config_label=winner["config_label"],
            state="measured",
            required_privacy=winner["required_privacy"],
            evidence={
                "n": winner["n"],
                "cases": winner["cases"],
                "quality_mean": winner["quality_mean"],
                "accepted_rate": winner["accepted_rate"],
                # Pooled end-to-end wall-clock quantiles over every attempt.
                "latency_p50": winner.get("latency_p50"),
                "latency_p95": winner["latency_p95"],
                "latency_samples": winner.get("latency_samples"),
                "latency_missing": winner.get("latency_missing"),
                "timing_basis": winner.get("timing_basis"),
                "stage_latency_p50": winner.get("stage_latency_p50"),
                "stage_latency_p95": winner.get("stage_latency_p95"),
                "usd_total": winner["usd_total"],
                "cost_per_success": winner["cost_per_success"],
            },
        )

    _fill("best", best)
    _fill("best_private", best_private, privacy="private")
    _fill("fast", fast)
    _fill("cheap", cheap)

    if fast is None and eligible:
        tiers["fast"]["notes"].append(
            "no eligible configuration had a pooled end-to-end wall-clock sample; "
            "latency is not ranked from per-cell maxima or stage sums"
        )
    if cheap and fast and cheap["config"] == fast["config"]:
        note = "Fast and Cheap are the same configuration -- it wins on both latency and cost per accepted figure."
        tiers["fast"]["notes"].append(note)
        tiers["cheap"]["notes"].append(note)
    if best_private and best and best_private["config"] == best["config"]:
        tiers["best_private"]["notes"].append(
            "The overall winner is itself private, so Best and Best private coincide."
        )
    for key, tier in tiers.items():
        if tier["state"] == "measured" and tier["evidence"] and tier["evidence"]["cases"] < 2:
            tier["notes"].append("only one case measured; treat as directional, not a ranking")
    tiers["rejected"] = rejected
    tiers["provisional_candidates"] = _unmeasured_candidates(configs, all_configs, catalog)
    if coverage is not None:
        tiers["coverage"] = coverage
        if not coverage.get("matched"):
            tiers["coverage_note"] = (
                "coverage is not matched across every ranked configuration "
                f"(min {min_repeats} repeats per scored figure case)"
            )
    return tiers


def _unmeasured_candidates(
    configs: Dict[str, PipelineConfig],
    all_configs: Optional[Dict[str, PipelineConfig]],
    catalog: Optional[Catalog],
) -> List[Dict[str, Any]]:
    """Public metadata for configs that were never measured in this campaign.

    Kept strictly separate from winners: a cheap price is not a result.
    """
    pool = dict(all_configs or {})
    pool.update(configs)
    out: List[Dict[str, Any]] = []
    for config_id, config in sorted(pool.items()):
        if catalog is not None and config.validate(catalog):
            continue
        stage_rows = []
        for role in config.roles():
            stage = config.stages[role]
            info = catalog.get(stage.model) if catalog else None
            stage_rows.append(
                {
                    "role": role,
                    "model": stage.model,
                    "effort": stage.effort,
                    "privacy": stage.privacy,
                    "input_usd": info.input_usd if info else None,
                    "output_usd": info.output_usd if info else None,
                }
            )
        out.append(
            {
                "config": config_id,
                "label": config.label,
                "tier": config.tier,
                "required_privacy": config.required_privacy,
                "stages": stage_rows,
                "measured": False,
            }
        )
    return out


# ---------------------------------------------------------------------------
# Warnings and writing
# ---------------------------------------------------------------------------


def _warnings(
    rows: List[Dict[str, Any]],
    meta: Dict[str, Any],
    *,
    configs: Sequence[PipelineConfig],
    refused: Dict[str, List[str]],
    repeats: int,
    unknown_usage: int,
) -> List[str]:
    warnings: List[str] = []
    if meta.get("mode") == "mock":
        warnings.append(
            "MOCK RUN: inference was replayed from fixtures. Nothing here is a model "
            "measurement and no tier may be recommended from it."
        )
    if repeats < MIN_REPEATS_FOR_RANKING:
        warnings.append(
            f"only {repeats} repeat(s) per cell; below {MIN_REPEATS_FOR_RANKING} the noise "
            f"dominates differences between configurations"
        )
    if refused:
        warnings.append(f"{len(refused)} configuration(s) refused eligibility: {sorted(refused)}")
    git = meta.get("git") or {}
    if git.get("dirty"):
        warnings.append(
            f"source tree was dirty ({git.get('dirty_files')} changed files) at {git.get('short_sha')}; "
            f"the harness version alone does not pin this run"
        )
    cases_seen = {row["case"] for row in rows}
    if len(cases_seen) < 3:
        warnings.append(
            f"coverage: only {len(cases_seen)} case(s) measured; static, optics, plot and "
            f"clarification behaviour are not all covered"
        )
    families = {row.get("family") for row in rows}
    if families and not families <= {"static", "science"}:
        warnings.append(f"unexpected track family in rows: {sorted(f for f in families if f)}")
    if unknown_usage:
        warnings.append(
            f"{unknown_usage} cell(s) had at least one call with no usage block; those calls were "
            f"charged at the reservation (conservative over-charge)"
        )
    missing_wall = [
        row for row in rows if row.get("wall_elapsed_s") is None
    ]
    if missing_wall:
        warnings.append(
            f"{len(missing_wall)} cell(s) have no end-to-end wall-clock timing (legacy rows). "
            f"They are excluded from pooled latency and are never back-filled from stage sums."
        )
    if any(row.get("budget_blocked") for row in rows):
        warnings.append("the campaign stopped on budget; remaining cells were not attempted")
    indeterminate_rows = sum(1 for row in rows if row.get("indeterminate"))
    if indeterminate_rows:
        warnings.append(
            f"{indeterminate_rows} cell(s) hit a stage that the ledger had already recorded but "
            f"whose payload was not cached; they were NOT re-dispatched (no double payment) and "
            f"are excluded from model-quality conclusions"
        )
    front_failed_rows = sum(1 for row in rows if row.get("front_failed"))
    if front_failed_rows:
        warnings.append(
            f"{front_failed_rows} cell(s) failed at the front stage; the builder was not dispatched, "
            f"so those rows measure planning only"
        )
    if not any(row.get("critic", {}).get("dispatched") for row in rows) and any(
        c.stage("critic") for c in configs
    ):
        warnings.append("critic stages were configured but never dispatched")
    return warnings


def _audit_block(
    auditor: Optional[CallAuditor],
    ledger: Optional[SpendLedger],
    campaign_id: str,
    mode: str,
    resumed: int,
    *,
    attached: bool = True,
) -> Dict[str, Any]:
    """The run.json summary of the per-attempt audit.

    ``attribution.complete`` is the claim that every paid dispatch in this
    campaign has an audited record with a matching resolved id, usable usage and
    a settlement inside the reserved bound. Anything less and the run is not
    evidence about a model -- it is evidence about the harness.
    """
    if mode != "measured":
        return {"required": False, "attached": False, "mode": mode,
                "pricing_basis": "mock_no_spend"}
    if auditor is None:
        return {
            "required": True,
            "attached": False,
            "mode": mode,
            "pricing_basis": PRICING_BASIS,
            "attribution": {"complete": False, "reason": "no audit sink attached"},
            "coverage": {"expected": 0, "audited": 0, "missing": [], "extra": [],
                         "complete": False},
        }
    summary = summarise_auditor(auditor)
    expected_ids: List[str] = []
    if ledger is not None:
        prefix = f"{campaign_id}/"
        expected_ids = [
            str(entry.get("id"))
            for entry in ledger.entries()
            if entry.get("kind") == "reserve"
            and str(entry.get("id") or "").startswith(prefix)
        ]
    coverage = audit_coverage(expected_ids, summary["attempt_ids"])
    summary["required"] = True
    summary["attached"] = bool(attached)
    summary["mode"] = mode
    summary["resumed_cells"] = resumed
    summary["coverage"] = coverage
    summary["pricing_basis"] = PRICING_BASIS
    if not attached:
        summary["attribution"]["reason"] = "the transport did not receive this audit sink"
    summary["attribution"]["complete"] = bool(
        attached and summary["attribution"]["complete"] and coverage["complete"]
    )
    return summary


def _valid_as_evidence(meta: Dict[str, Any]) -> bool:
    """False when the run cannot prove what it measured."""
    if meta.get("mode") != "measured":
        return True
    if meta.get("harness_faults"):
        return False
    audit = meta.get("audit") or {}
    if not audit.get("attached"):
        return False
    if not (audit.get("attribution") or {}).get("complete"):
        return False
    return bool((audit.get("coverage") or {}).get("complete"))


def _attribution_incomplete_reason(meta: Dict[str, Any]) -> str:
    audit = meta.get("audit") or {}
    if not audit:
        return (
            "attribution incomplete: no per-attempt call audit exists for this run, so the "
            "requested model, resolved provider id and exact usage cannot be proven. Not "
            "back-filled with estimates."
        )
    if not audit.get("attached"):
        return "attribution incomplete: the call audit sink was not attached to the transport."
    attribution = audit.get("attribution") or {}
    coverage = audit.get("coverage") or {}
    parts: List[str] = []
    if not attribution.get("complete"):
        parts.append(
            f"resolved-id/usage faults (resolved_id={attribution.get('resolved_id')}, "
            f"over_reservation={attribution.get('over_reservation')}, "
            f"usage_missing={attribution.get('usage_missing')})"
        )
    if not coverage.get("complete"):
        parts.append(f"ledger dispatches not audited: {coverage.get('missing')}")
    if meta.get("harness_faults"):
        parts.append(f"harness faults: {meta.get('harness_faults')}")
    return "attribution incomplete: " + "; ".join(parts or ["unknown"])


def _write_run(
    run_dir: Path,
    meta: Dict[str, Any],
    rows: List[Dict[str, Any]],
    spend: Dict[str, Any],
    transport,
    *,
    summary_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    clean_rows = [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows]
    summary = summary_override or aggregate_pipeline(clean_rows)
    payload = {
        "meta": {**meta, "spend": spend, "transport": _transport_stats(transport)},
        "rows": clean_rows,
        "summary": summary,
    }
    tmp = run_dir / "run.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(run_dir / "run.json")
    return payload


def _transport_stats(transport) -> Dict[str, Any]:
    try:
        return transport.stats()
    except Exception:
        return {}


def _make_campaign_id(phase: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}_{phase}"


# ---------------------------------------------------------------------------
# Stage phases
# ---------------------------------------------------------------------------


def candidate_config_ids(phase: str) -> List[str]:
    """Which registry configs belong in each campaign phase.

    Screening is deliberately wide but bounded: a cheap component probe first,
    then whole-pipeline comparison on the survivors.
    """
    if phase == "canary":
        return ["tier-cheap-private", "tier-fast-anon"]
    if phase == "science":
        # The scientific lane needs a critic and a repair stage: the frozen
        # controls and the one-pass repair contract are unmeasurable without
        # them. Cheap/fast profiles that lack those stages are refused by the
        # lane gates rather than silently passing, so the lane runs on the two
        # full pipelines (one private, one anonymized) instead.
        return ["tier-best-anon", "tier-best-private"]
    if phase == "screen":
        return [
            "baseline-current",
            "tier-cheap-anon",
            "tier-cheap-private",
            "tier-fast-anon",
            "tier-fast-private",
            "tier-best-private",
        ]
    if phase == "compare":
        return [
            "baseline-current",
            "tier-best-anon",
            "tier-best-private",
            "tier-best-private-deepseek",
            "tier-best-private-glm",
            "tier-fast-anon",
            "tier-fast-private",
            "tier-cheap-anon",
            "tier-cheap-private",
            # Matched critic/no-critic pairs: the only difference inside a pair
            # is the critic stage, so critic value is measured rather than
            # assumed. Public/synthetic evaluation options only.
            "ab-mercury-builder-nocritic",
            "ab-mercury-builder-argon-critic",
            "ab-private-flash-builder-nocritic",
            "ab-private-flash-builder-critic",
            "ab-private-glm-builder-nocritic",
            "ab-private-glm-builder-critic",
            # Mixed front/builder families, in both directions.
            "mix-argon-front-mercury-builder",
            "mix-mercury-front-argon-builder",
            "mix-glm-front-deepseek-builder",
            "mix-deepseek-front-glm-builder",
        ]
    raise ValueError(f"unknown phase {phase!r}")


def phase_cases(phase: str) -> List[str]:
    """Default case ids for each campaign phase.

    * canary  — one cheap smoke cell (photolith carries the step-classification
      hard gate). No critic/repair suite.
    * science — the reviewed scientific lane only (clarification, holdout,
      challenges, frozen critic controls, one-pass repair).
    * screen  — broad structural coverage without the full critic/repair suite,
      so candidate shortlisting stays cheap. Photolith still exercises its
      semantic classification gate; ``ambiguous_request`` exercises front
      clarification.
    * compare — structural static cases PLUS the full scientific lane. Tier
      ranking must not be able to skip the reviewed semantic/holdout/critic
      controls by omitting ``--cases``.
    """
    static_core = [
        "photolith",
        "oled_stack",
        "michelson",
        "reflectance_plot",
        "ambiguous_request",
    ]
    if phase == "canary":
        return ["photolith"]
    if phase == "science":
        from .static_track import _load_science_cases

        return [case.id for case in _load_science_cases()]
    if phase == "screen":
        return list(static_core)
    if phase == "compare":
        from .static_track import _load_science_cases

        # Preserve static order, then append science cases that are not already
        # named (ambiguous_request stays the static front-only cell; the science
        # front_ambiguous_experiment is a separate catalyst underspec control).
        science_ids = [case.id for case in _load_science_cases()]
        return list(static_core) + science_ids
    raise ValueError(f"unknown phase {phase!r}")


def run_phase(
    phase: str,
    *,
    mode: str = "mock",
    repeats: Optional[int] = None,
    results_dir: Path | str = DEFAULT_RESULTS_DIR,
    config_ids: Optional[Sequence[str]] = None,
    case_ids: Optional[Sequence[str]] = None,
    catalog: Optional[Catalog] = None,
    resume: bool = False,
    max_cells: Optional[int] = None,
    bucket: str = "monthly",
) -> Dict[str, Any]:
    catalog = catalog or load_default_catalog()
    if catalog is None:
        raise SystemExit("no catalog snapshot; run `python -m bench discover` first")
    ids = list(config_ids) if config_ids else candidate_config_ids(phase)
    configs = select_configs(ids=ids)
    repeats = repeats if repeats is not None else (1 if phase == "canary" else MIN_REPEATS_FOR_RANKING)
    return run_campaign(
        configs=configs,
        cases=list(case_ids) if case_ids else phase_cases(phase),
        repeats=repeats,
        mode=mode,
        catalog=catalog,
        results_dir=results_dir,
        phase=phase,
        campaign_id=f"{_make_campaign_id(phase)}",
        resume=resume,
        max_cells=max_cells,
        bucket=bucket,
    )


INVALID_RUNS_FILE = "INVALID_RUNS.json"


def load_invalid_runs(results_dir: Path | str = DEFAULT_RESULTS_DIR) -> Dict[str, Dict[str, Any]]:
    """Read the hand-maintained list of runs whose harness, not model, failed.

    A run listed here dispatched (or reserved) real budget but is not evidence
    about a model. Treating its rows as a measurement would libel the model and
    drag every tier toward zero, so it is excluded from aggregation and shown
    only in an explicit exclusion panel.
    """
    path = Path(results_dir) / INVALID_RUNS_FILE
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    runs = payload.get("runs") if isinstance(payload, dict) else None
    if not isinstance(runs, dict):
        return {}
    return {str(k): dict(v) for k, v in runs.items() if isinstance(v, dict)}


def load_pipeline_runs(results_dir: Path | str = DEFAULT_RESULTS_DIR) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    root = Path(results_dir)
    if not root.is_dir():
        return out
    invalid = load_invalid_runs(root)
    for path in sorted(root.glob("*/run.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (data.get("meta") or {}).get("track") == "pipeline":
            data["_path"] = str(path)
            meta = data.get("meta") or {}
            campaign_id = str(meta.get("campaign_id") or "")
            flagged = invalid.get(campaign_id)
            if flagged:
                data["invalid"] = flagged
            elif meta.get("mode") == "measured" and not _valid_as_evidence(meta):
                # A measured run without a complete call audit cannot prove
                # which model answered or what it cost. It is excluded from
                # evidence rather than back-filled with estimates.
                data["invalid"] = {
                    "reason": _attribution_incomplete_reason(meta),
                    "flagged_at": "",
                    "flagged_by": "harness (automatic)",
                    "evidence": str(path),
                }
            out.append(data)
    out.sort(key=lambda r: (r["meta"].get("started_at") or ""), reverse=True)
    return out



def latest_run(results_dir: Path | str = DEFAULT_RESULTS_DIR) -> Optional[Dict[str, Any]]:
    """Newest run that is safe to read as evidence (invalid harness runs skipped)."""
    for run in load_pipeline_runs(results_dir):
        if not run.get("invalid"):
            return run
    return None
