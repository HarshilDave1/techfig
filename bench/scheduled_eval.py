"""Bounded, scheduled reevaluation: execution plumbing discovery did not have.

``bench.discovery.run_weekly`` is a *plan*: it projects candidates and, on an
authorised run, consumes the pending discovery record before any campaign
exists. That is not a truthful scheduler entrypoint -- a run that consumed the
diff and dispatched nothing would report a reevaluation that never happened.

This module is the execution side, isolated on purpose so the measured
comparison already in flight is untouched:

* ``daily``  -- fetch the free catalog, snapshot it, diff it, record the pending
  diff. Never constructs a transport, never touches the ledger.
* ``weekly`` -- fetch a fresh catalog, then dispatch *only* the affected
  reviewed registry configs through ``bench.pipeline_runner.run_campaign``
  (canonical ``DEFAULT_LEDGER_DIR``, canonical route-policy path, ``monthly``
  bucket, >= 3 repeats, a bounded subset of the public compare cases). The
  pending diff is retained in a per-model journal until a campaign actually
  processes it; an unchanged catalog costs zero calls and zero ledger writes.

Rules this module enforces, all before a reservation can exist:

* no authorisation flag -> plan only, zero dispatch;
* one invocation at a time (``flock`` on ``scheduled-eval.lock``);
* only ids present in a reviewed registry config are dispatchable -- a new
  catalog candidate with no registry entry is reported and retained, never
  dispatched ad hoc and never promoted;
* unknown pricing, unknown privacy, E2EE, offline and retired (removed) ids,
  and quarantined routes, are refused with a reason;
* the combined $10/month cap is the existing shared ledger. No new cap, no new
  bucket, no second ledger;
* nothing here writes the registry, the app defaults, or a historical run.

Nothing in this module promotes a model, installs a schedule, or changes a
service. The controller owns scheduling once the comparison finishes.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .catalog import DEFAULT_DISCOVERY_DIR, KNOWN_PRIVACY, Catalog
from .discovery import run_discovery
from .pipeline_runner import (
    DEFAULT_LEDGER_DIR,
    DEFAULT_RESULTS_DIR,
    phase_cases,
    project_config_cost,
    run_campaign,
)
from .route_policy import RoutePolicy, config_quarantine_issues
from .stages import CONFIG_PATH, PipelineConfig, load_configs, registry_version

STATE_SCHEMA = "scintillate-scheduled-eval-1.0"
STATE_FILE = "scheduled-eval-state.json"
LOCK_FILE = "scheduled-eval.lock"

# A weekly reevaluation is only evidence if it is sampled, and the ranking
# contract in the pipeline runner needs three repeats. Never below that.
MIN_REPEATS = 3
DEFAULT_REPEATS = 3
# Bounded subset of the public compare cases (see ``phase_cases("compare")``).
DEFAULT_MAX_CASES = 2
# Bounded number of affected reviewed configs per invocation. Anything beyond
# this stays pending for the next run rather than turning a diff into a bill.
DEFAULT_MAX_CONFIGS = 4
# How many retained model ids the journal will carry forward. A cap keeps a
# pathological catalog from growing the state file without bound.
MAX_RETAINED = 64

PUBLIC_CASE_PHASE = "compare"

STATUS_COMPLETED = "completed"
STATUS_PENDING = "pending"
STATUS_UNREVIEWED = "unreviewed"
STATUS_REFUSED = "refused"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# State: the pending diff, retained per model until a campaign processes it
# ---------------------------------------------------------------------------


def state_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / STATE_FILE


def load_state(state_dir: Path | str) -> Dict[str, Any]:
    """The scheduler journal, or an empty one. Never raises on a torn file."""
    path = state_path(state_dir)
    if not path.is_file():
        return {"schema": STATE_SCHEMA, "entries": {}, "invocations": 0}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        # A corrupt journal is *not* "nothing pending": the caller re-derives
        # pending work from the catalog diff, which is the conservative path.
        return {"schema": STATE_SCHEMA, "entries": {}, "invocations": 0}
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), dict):
        return {"schema": STATE_SCHEMA, "entries": {}, "invocations": 0}
    payload.setdefault("schema", STATE_SCHEMA)
    return payload


def _save_state(state_dir: Path | str, state: Dict[str, Any]) -> Path:
    path = state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    state["schema"] = STATE_SCHEMA
    state["updated_at"] = _now()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True, default=str), encoding="utf-8")
    tmp.replace(path)
    return path


def _retained_ids(entries: Dict[str, Any]) -> List[str]:
    """Ids still owing work from earlier runs.

    Only *unfinished* entries are carried forward. A completed id is not
    re-evaluated on every unrelated catalog change; if it changes again it
    reappears in the diff and is picked up there.
    """
    retained = [
        model_id
        for model_id, entry in entries.items()
        if entry.get("status") != STATUS_COMPLETED
    ]
    return sorted(retained)[:MAX_RETAINED]


# ---------------------------------------------------------------------------
# Invocation lock: one scheduled run at a time
# ---------------------------------------------------------------------------


def _try_lock(state_dir: Path | str):
    """Exclusive non-blocking flock. Returns the open handle, or None if busy."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    handle = open(state_dir / LOCK_FILE, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def _unlock(handle) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


# ---------------------------------------------------------------------------
# Ledger access: the canonical shared one, never a second cap
# ---------------------------------------------------------------------------


def ledger_dir_default() -> Path:
    return Path(DEFAULT_LEDGER_DIR)


def _ledger_or_none(ledger_dir: Path | str):
    """The shared ledger, or None when nothing has ever been spent.

    Constructing ``SpendLedger`` creates its directory, so a read-only planning
    run must not create one: if no ledger file exists there is nothing to read
    and no cap to consult.
    """
    from .ledger import SpendLedger

    path = Path(ledger_dir)
    if not (path / "ledger.jsonl").is_file():
        return None
    return SpendLedger(path)


def _budget_block(ledger, projected_usd: float) -> Dict[str, Any]:
    if ledger is None:
        return {
            "ledger_path": None,
            "monthly_cap_usd": None,
            "monthly_committed_usd": 0.0,
            "monthly_remaining_usd": None,
            "projected_usd": projected_usd,
            "fits": True,
        }
    summary = ledger.summary()
    remaining = float(summary["monthly_remaining_usd"])
    return {
        "ledger_path": summary["ledger_path"],
        "monthly_cap_usd": summary["monthly_usd"],
        "monthly_committed_usd": summary["monthly_committed_usd"],
        "monthly_remaining_usd": remaining,
        "projected_usd": projected_usd,
        # A projection above what is left is refused *before* a reservation:
        # the ledger would refuse the same call, this just costs nothing to say.
        "fits": round(projected_usd, 6) <= remaining + 1e-9,
    }


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _configs_referencing(model_id: str, configs: Sequence[PipelineConfig]) -> List[PipelineConfig]:
    """Registry configs naming ``model_id`` in any stage *or fallback*."""
    return sorted(
        (c for c in configs if any(stage.model == model_id for stage in c.all_stages())),
        key=lambda c: c.id,
    )


def _refusal_reasons(model_id: str, catalog: Catalog, policy: Optional[RoutePolicy]) -> List[str]:
    """Why this id must not be dispatched. Empty means the catalog allows it."""
    info = catalog.get(model_id)
    if info is None:
        return [f"retired: {model_id!r} is not in the current catalog snapshot"]
    reasons: List[str] = []
    if info.e2ee:
        reasons.append(f"e2ee: {model_id!r} is E2EE-only and needs client-side crypto")
    if info.privacy not in KNOWN_PRIVACY:
        reasons.append(
            f"unknown_privacy: {model_id!r} publishes {info.privacy!r}, not an audited label"
        )
    if not info.price_known:
        reasons.append(f"unknown_pricing: {model_id!r} has no input/output price to budget")
    if info.offline:
        reasons.append(f"retired: {model_id!r} is marked offline in the catalog")
    if policy is not None:
        record = policy.quarantined(model_id)
        if record is not None:
            reasons.append(f"quarantined: {model_id!r} -> {record.summary()}")
    return reasons


def _entry(
    model_id: str,
    *,
    status: str,
    previous: Optional[Dict[str, Any]],
    catalog_sha: str,
    reason: str = "",
    configs: Optional[Iterable[str]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    previous = previous or {}
    entry: Dict[str, Any] = {
        "model": model_id,
        "status": status,
        "first_seen_at": previous.get("first_seen_at") or _now(),
        "last_seen_at": _now(),
        "reason": reason,
        "observed_catalog_sha256": catalog_sha,
        "configs": sorted(set(configs or previous.get("configs") or [])),
        "attempts": int(previous.get("attempts") or 0),
        "completed_at": previous.get("completed_at"),
        "completed_catalog_sha256": previous.get("completed_catalog_sha256"),
        "campaign_id": previous.get("campaign_id"),
    }
    if extra:
        entry.update(extra)
    return entry


# ---------------------------------------------------------------------------
# Daily: free catalog refresh, zero inference
# ---------------------------------------------------------------------------


def run_daily(
    *,
    state_dir: Path | str = DEFAULT_DISCOVERY_DIR,
    fetch: bool = True,
    catalog_payload: Optional[Dict[str, Any]] = None,
    progress: bool = False,
) -> Dict[str, Any]:
    """Fetch and diff the catalog. No transport, no ledger, no spend."""
    if catalog_payload is None and not fetch:
        raise ValueError("daily requires a fresh fetch or an explicit catalog payload")

    lock = _try_lock(state_dir)
    if lock is None:
        return {
            "schema": STATE_SCHEMA,
            "command": "daily",
            "status": "already_running",
            "inference_dispatched": 0,
            "calls": 0,
            "note": "another scheduled evaluation holds the invocation lock; nothing done",
        }
    try:
        discovery = run_discovery(
            payload=catalog_payload, fetch=fetch and catalog_payload is None, state_dir=state_dir
        )
    finally:
        _unlock(lock)

    changes = discovery.get("changes") or {}
    if changes.get("baseline"):
        status = "baseline"
    elif changes.get("identical"):
        status = "unchanged"
    else:
        status = "catalog_changed"
    report = {
        "schema": STATE_SCHEMA,
        "command": "daily",
        "status": status,
        "generated_at": _now(),
        "catalog_sha256": discovery.get("snapshot_sha256") or "",
        "snapshot_path": discovery.get("snapshot_path") or "",
        "n_models": discovery.get("n_models", 0),
        "changes": {
            "identical": bool(changes.get("identical")),
            "added": list(changes.get("added") or []),
            "removed": list(changes.get("removed") or []),
            "changed": sorted((changes.get("changed") or {}).keys()),
        },
        "candidates_nominated": len(discovery.get("candidates") or []),
        "inference_dispatched": 0,
        "promotion": "none",
        "note": "catalog fetch is free; no model was dispatched and no ledger was touched",
    }
    if progress:
        print(f"daily: {report['status']} ({report['n_models']} models, sha "
              f"{report['catalog_sha256'][:12]}), no inference", flush=True)
    return report


# ---------------------------------------------------------------------------
# Weekly: bounded dispatch of affected reviewed registry configs
# ---------------------------------------------------------------------------


def _bounded_cases(max_cases: int) -> List[str]:
    """A bounded subset of the public/synthetic compare cases."""
    if max_cases < 1:
        raise ValueError("max_cases must be >= 1")
    public = list(phase_cases(PUBLIC_CASE_PHASE))
    return public[:max_cases]


def campaign_id_for(
    catalog_sha256: str, config_ids: Sequence[str], cases: Sequence[str], repeats: int
) -> str:
    """Deterministic id for one unit of scheduled work.

    Same catalog, same configs/cases/repeats -> same id, so a retried run
    resumes settled dispatches instead of paying for them twice. A new catalog
    snapshot gets a new id and therefore fresh dispatch ids.
    """
    digest = hashlib.sha256(
        json.dumps(
            {"configs": sorted(config_ids), "cases": list(cases), "repeats": int(repeats)},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:10]
    return f"sched-{(catalog_sha256 or 'unknown')[:12]}-{digest}"


def _campaign_succeeded(payload: Dict[str, Any], scheduled_config_ids: Sequence[str]) -> Tuple[bool, str]:
    """Did the campaign actually process every scheduled config?

    Success here is *processing*, not quality. A cell that was already in the
    ledger but produced no reusable payload (``indeterminate``), a budget
    refusal, a harness fault or a route quarantine is **not** a processed
    cell: marking it complete would consume a pending diff that never ran.
    """
    meta = payload.get("meta") or {}
    if meta.get("harness_faults") or meta.get("harness_error"):
        return False, f"harness fault stopped the campaign: {meta.get('harness_error')}"
    if meta.get("budget_blocked"):
        return False, f"budget refusal stopped the campaign: {meta.get('budget_error')}"
    rows = payload.get("rows") or []
    unprocessed = [
        row
        for row in rows
        if row.get("budget_blocked")
        or row.get("harness_error")
        or row.get("indeterminate")
        or row.get("route_quarantine")
    ]
    if unprocessed:
        # Even one unreplayable cell means the diff was not fully processed:
        # keep it pending rather than claiming a reevaluation that partly did
        # not happen.
        return False, f"{len(unprocessed)} cell(s) were not processed"
    clean = {str(row.get("config") or "") for row in rows}
    missing = [cid for cid in scheduled_config_ids if cid not in clean]
    if missing:
        return False, f"no processed rows produced for {missing}"
    return True, ""


def run_weekly(
    *,
    state_dir: Path | str = DEFAULT_DISCOVERY_DIR,
    results_dir: Path | str = DEFAULT_RESULTS_DIR,
    ledger_dir: Optional[Path | str] = None,
    authorised: bool = False,
    dry_run: bool = False,
    repeats: int = DEFAULT_REPEATS,
    max_cases: int = DEFAULT_MAX_CASES,
    max_configs: int = DEFAULT_MAX_CONFIGS,
    catalog_payload: Optional[Dict[str, Any]] = None,
    fetch: bool = True,
    registry_path: Optional[Path | str] = None,
    transport_factory=None,
    progress: bool = False,
) -> Dict[str, Any]:
    """Reevaluate only what a catalog diff actually affected.

    ``authorised`` is the explicit spend flag (CLI ``--yes``). Without it the
    run is a plan: zero dispatch, zero ledger, and the pending diff is kept.
    ``transport_factory`` exists for tests; production uses the real metered
    transport.
    """
    if repeats < MIN_REPEATS:
        raise ValueError(f"repeats must be >= {MIN_REPEATS}")
    if max_cases < 1 or max_configs < 1:
        raise ValueError("max_cases and max_configs must be >= 1")

    cases = _bounded_cases(max_cases)
    state_dir = Path(state_dir)
    results_dir = Path(results_dir)
    ledger_dir = Path(ledger_dir) if ledger_dir else ledger_dir_default()

    lock = _try_lock(state_dir)
    if lock is None:
        return {
            "schema": STATE_SCHEMA,
            "command": "weekly",
            "status": "already_running",
            "inference_dispatched": False,
            "calls": 0,
            "promotion": "none",
            "note": "another scheduled evaluation holds the invocation lock; nothing done",
        }

    try:
        if catalog_payload is None:
            discovery = run_discovery(fetch=fetch, state_dir=state_dir)
            catalog = Catalog.from_file(discovery["snapshot_path"])
        else:
            discovery = run_discovery(payload=catalog_payload, state_dir=state_dir)
            catalog = Catalog.from_payload(
                catalog_payload,
                source=str(catalog_payload.get("_source") or "provided"),
                fetched_at=str(catalog_payload.get("_fetched_at") or ""),
            )

        changes = discovery.get("changes") or {}
        catalog_sha = catalog.sha256
        diff_ids = (
            list(changes.get("added") or [])
            + sorted((changes.get("changed") or {}).keys())
            + list(changes.get("removed") or [])
        )

        state = load_state(state_dir)
        entries: Dict[str, Any] = dict(state.get("entries") or {})
        retained = _retained_ids(entries)
        affected = sorted(set(diff_ids) | set(retained))

        policy = RoutePolicy.load(RoutePolicy.default_path(results_dir))
        registry = load_configs(registry_path) if registry_path else load_configs()
        by_id = {c.id: c for c in registry}

        # --- classify every affected id before any money exists ---------------
        classified: Dict[str, Dict[str, Any]] = {}
        for model_id in affected:
            reasons = _refusal_reasons(model_id, catalog, policy)
            previous = entries.get(model_id)
            if reasons:
                classified[model_id] = _entry(
                    model_id,
                    status=STATUS_REFUSED,
                    previous=previous,
                    catalog_sha=catalog_sha,
                    reason="; ".join(reasons),
                )
                continue
            owners = [c.id for c in _configs_referencing(model_id, registry)]
            if not owners:
                classified[model_id] = _entry(
                    model_id,
                    status=STATUS_UNREVIEWED,
                    previous=previous,
                    catalog_sha=catalog_sha,
                    reason=(
                        "no reviewed registry config names this id; it stays pending "
                        "until a human adds it to bench/pipeline_configs.json"
                    ),
                )
                continue
            classified[model_id] = _entry(
                model_id,
                status=STATUS_PENDING,
                previous=previous,
                catalog_sha=catalog_sha,
                configs=owners,
            )

        # --- config-level eligibility, bounded --------------------------------
        candidate_ids: List[str] = []
        for model_id, entry in classified.items():
            if entry["status"] != STATUS_PENDING:
                continue
            candidate_ids.extend(entry.get("configs") or [])
        candidate_ids = sorted(set(candidate_ids))

        config_refusals: Dict[str, List[str]] = {}
        eligible_ids: List[str] = []
        for config_id in candidate_ids:
            config = by_id.get(config_id)
            if config is None:
                config_refusals[config_id] = ["retired: config is not in the registry"]
                continue
            issues = list(config.validate(catalog))
            issues.extend(config_quarantine_issues(config, policy))
            if issues:
                config_refusals[config_id] = issues
            else:
                eligible_ids.append(config_id)

        deferred_ids = eligible_ids[max_configs:]
        scheduled_ids = eligible_ids[:max_configs]

        for model_id, entry in list(classified.items()):
            if entry["status"] != STATUS_PENDING:
                continue
            owners = list(entry.get("configs") or [])
            usable = [cid for cid in owners if cid in scheduled_ids]
            if usable:
                continue
            reasons = [
                f"{cid}: {'; '.join(config_refusals[cid])}"
                for cid in owners
                if cid in config_refusals
            ]
            if deferred_ids and any(cid in deferred_ids for cid in owners):
                entry["reason"] = "bounded: affected configs exceeded this run's limit; retained for next run"
                entry["deferred"] = True
                classified[model_id] = entry
                continue
            if reasons:
                classified[model_id] = _entry(
                    model_id,
                    status=STATUS_REFUSED,
                    previous=entries.get(model_id),
                    catalog_sha=catalog_sha,
                    reason=f"config_refused: {' | '.join(reasons)}",
                    configs=owners,
                )

        scheduled_configs = [by_id[cid] for cid in scheduled_ids if cid in by_id]
        projections = {c.id: project_config_cost(c, catalog) for c in scheduled_configs}
        projected_usd = round(
            sum(p["usd_per_cell"] for p in projections.values()) * len(cases) * repeats, 4
        )

        # A run that is about to spend must consult the real shared ledger, so
        # the cap it checks is the cap that will refuse. Planning paths never
        # create a ledger directory.
        needs_dispatch = bool(scheduled_configs) and authorised and not dry_run
        ledger = _ledger_or_none(ledger_dir)
        if needs_dispatch and ledger is None:
            from .ledger import SpendLedger

            ledger = SpendLedger(ledger_dir)
        budget = _budget_block(ledger, projected_usd)
        dispatch_block = {
            "campaign_id": campaign_id_for(catalog_sha, scheduled_ids, cases, repeats)
            if scheduled_configs
            else None,
            "configs": scheduled_ids,
            "configs_deferred": deferred_ids,
            "configs_refused": config_refusals,
            "cases": cases,
            "repeats": repeats,
            "cells": len(scheduled_configs) * len(cases) * repeats,
            "projected_usd": projected_usd,
            "authorised": bool(authorised),
            "dry_run": bool(dry_run),
            "bucket": "monthly",
        }

        report: Dict[str, Any] = {
            "schema": STATE_SCHEMA,
            "command": "weekly",
            "generated_at": _now(),
            "catalog_sha256": catalog_sha,
            "snapshot_path": discovery.get("snapshot_path") or "",
            "changes": {
                "identical": bool(changes.get("identical")),
                "added": list(changes.get("added") or []),
                "removed": list(changes.get("removed") or []),
                "changed": sorted((changes.get("changed") or {}).keys()),
            },
            "affected": affected,
            "dispatch": dispatch_block,
            "budget": budget,
            "promotion": "none",
            "inference_dispatched": False,
            "calls": 0,
        }

        # --- decide whether this invocation may spend -------------------------
        def _finish(status: str, note: str = "") -> Dict[str, Any]:
            merged = dict(entries)
            merged.update(classified)
            state["entries"] = merged
            state["invocations"] = int(state.get("invocations") or 0) + 1
            state["last_run"] = {
                "at": report["generated_at"],
                "status": status,
                "catalog_sha256": catalog_sha,
                "campaign_id": dispatch_block["campaign_id"],
                "configs": scheduled_ids,
            }
            report["status"] = status
            report["generated_at"] = _now()
            if note:
                report["note"] = note
            report["unreviewed"] = sorted(
                m for m, e in classified.items() if e["status"] == STATUS_UNREVIEWED
            )
            report["refused"] = {
                m: e["reason"] for m, e in classified.items() if e["status"] == STATUS_REFUSED
            }
            report["retained_pending"] = sorted(
                m
                for m, e in classified.items()
                if e["status"] in (STATUS_PENDING, STATUS_UNREVIEWED, STATUS_REFUSED)
            )
            report["completed"] = sorted(
                m for m, e in classified.items() if e["status"] == STATUS_COMPLETED
            )
            report["state_path"] = str(_save_state(state_dir, state))
            return report

        if changes.get("identical") and not affected:
            return _finish("no_changes", "catalog unchanged; zero calls and zero ledger writes")

        if not scheduled_configs:
            if all(e["status"] == STATUS_REFUSED for e in classified.values()) and classified:
                return _finish("refused", "every affected id was refused; nothing dispatched")
            if classified and all(
                e["status"] in (STATUS_UNREVIEWED, STATUS_REFUSED) for e in classified.values()
            ):
                return _finish(
                    "pending_review",
                    "affected ids have no reviewed registry config; retained pending, nothing dispatched",
                )
            return _finish("no_changes", "nothing dispatchable for this diff")

        if dry_run or not authorised:
            return _finish(
                "planned",
                "authorisation flag absent (or dry run): plan only, zero dispatch, pending retained",
            )

        if not budget["fits"]:
            return _finish(
                "budget_refused",
                "projected cost exceeds the remaining monthly cap on the shared ledger; "
                "nothing dispatched and the pending diff is retained",
            )

        # --- the one metered path --------------------------------------------
        committed_before = ledger.lifetime() if ledger is not None else 0.0
        calls_before = ledger.call_count() if ledger is not None else 0
        try:
            payload = run_campaign(
                configs=scheduled_configs,
                cases=cases,
                repeats=repeats,
                mode="measured",
                catalog=catalog,
                results_dir=results_dir,
                campaign_id=dispatch_block["campaign_id"],
                phase="scheduled",
                ledger=ledger,
                resume=True,
                max_cells=len(scheduled_configs) * len(cases) * repeats,
                progress=progress,
                bucket="monthly",
                route_policy=policy,
                transport_factory=transport_factory,
            )
        except SystemExit as exc:
            # The runner refuses before any reservation when nothing is
            # dispatchable; report it and keep the pending diff.
            for model_id, entry in classified.items():
                if entry["status"] == STATUS_PENDING:
                    entry["reason"] = f"runner refused: {exc}"
            return _finish("refused", f"runner refused before dispatch: {exc}")

        success, failure = _campaign_succeeded(payload, scheduled_ids)
        report["inference_dispatched"] = bool(
            payload["meta"].get("dispatches") or payload["meta"].get("resumed_dispatches")
        )
        report["calls"] = (
            (ledger.call_count() - calls_before) if ledger is not None else 0
        )
        report["campaign"] = {
            "id": payload["meta"].get("campaign_id"),
            "rows": len(payload.get("rows") or []),
            "dispatches": payload["meta"].get("dispatches"),
            "resumed_dispatches": payload["meta"].get("resumed_dispatches"),
            "usd": (payload["meta"].get("spend") or {}).get("usd"),
            "budget_blocked": payload["meta"].get("budget_blocked"),
            "harness_faults": payload["meta"].get("harness_faults"),
            "valid_as_evidence": payload["meta"].get("valid_as_evidence"),
            "run_dir": str(results_dir / str(payload["meta"].get("campaign_id") or "")),
        }
        report["spend"] = {
            "campaign_usd": (payload["meta"].get("spend") or {}).get("usd"),
            "lifetime_delta_usd": round(
                max(0.0, (ledger.lifetime() if ledger is not None else 0.0) - committed_before), 8
            ),
            "calls": report["calls"],
        }
        report["budget"] = _budget_block(ledger, projected_usd)

        if success:
            completed_configs = {str(row.get("config") or "") for row in payload.get("rows") or []}
            for model_id, entry in classified.items():
                if entry["status"] != STATUS_PENDING:
                    continue
                owners = [cid for cid in entry.get("configs") or [] if cid in scheduled_ids]
                if owners and all(cid in completed_configs for cid in owners):
                    entry["status"] = STATUS_COMPLETED
                    entry["attempts"] = int(entry.get("attempts") or 0) + 1
                    entry["completed_at"] = _now()
                    entry["completed_catalog_sha256"] = catalog_sha
                    entry["campaign_id"] = payload["meta"].get("campaign_id")
                    entry["reason"] = ""
                else:
                    entry["reason"] = "campaign did not produce rows for every owning config"
            return _finish("completed", "affected reviewed configs reevaluated; nothing promoted")

        for entry in classified.values():
            if entry["status"] == STATUS_PENDING:
                entry["reason"] = f"campaign incomplete: {failure}"
        return _finish("campaign_incomplete", failure)

    finally:
        _unlock(lock)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m bench.scheduled_eval",
        description="Bounded daily/weekly reevaluation. Daily never spends; weekly "
        "spends only with --yes, only on affected reviewed registry configs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    daily = sub.add_parser("daily", help="fetch and diff the free catalog (zero inference)")
    daily.add_argument("--state-dir", default=None)
    daily.add_argument("--json", action="store_true")

    weekly = sub.add_parser("weekly", help="reevaluate affected reviewed registry configs")
    weekly.add_argument("--state-dir", default=None)
    weekly.add_argument("--results-dir", default=None)
    weekly.add_argument("--ledger-dir", default=None)
    weekly.add_argument(
        "--yes",
        action="store_true",
        help="explicit spend authorisation; without it the run only plans",
    )
    weekly.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    weekly.add_argument("--max-cases", type=int, default=DEFAULT_MAX_CASES)
    weekly.add_argument("--max-configs", type=int, default=DEFAULT_MAX_CONFIGS)
    weekly.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    state_dir = Path(args.state_dir) if args.state_dir else DEFAULT_DISCOVERY_DIR

    try:
        if args.command == "daily":
            report = run_daily(state_dir=state_dir, progress=not args.json)
        else:
            report = run_weekly(
                state_dir=state_dir,
                results_dir=Path(args.results_dir) if args.results_dir else DEFAULT_RESULTS_DIR,
                ledger_dir=Path(args.ledger_dir) if args.ledger_dir else None,
                authorised=bool(args.yes),
                repeats=args.repeats,
                max_cases=args.max_cases,
                max_configs=args.max_configs,
                progress=not args.json,
            )
    except Exception as exc:  # network, missing catalog, invalid registry
        print(f"{args.command} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        print(_human_line(report))
    return 0


def _human_line(report: Dict[str, Any]) -> str:
    status = report.get("status")
    if report.get("command") == "daily":
        return (
            f"daily: {status} — {report.get('n_models', 0)} models, "
            f"sha {str(report.get('catalog_sha256') or '')[:12]}, no inference"
        )
    dispatch = report.get("dispatch") or {}
    parts = [
        f"weekly: {status}",
        f"configs={dispatch.get('configs') or []}",
        f"cases={len(dispatch.get('cases') or [])}",
        f"repeats={dispatch.get('repeats')}",
        f"projected=${dispatch.get('projected_usd', 0):.4f}",
        f"calls={report.get('calls', 0)}",
    ]
    budget = report.get("budget") or {}
    if budget.get("monthly_remaining_usd") is not None:
        parts.append(
            f"monthly_remaining=${budget['monthly_remaining_usd']:.2f} of ${budget['monthly_cap_usd']:.2f}"
        )
    if report.get("unreviewed"):
        parts.append(f"unreviewed_pending={report['unreviewed']}")
    return " ".join(parts)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
