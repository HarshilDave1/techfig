"""Free catalog discovery and the bounded weekly candidate plan.

Two jobs, both deliberately spineless about spending:

* ``discover`` -- fetch ``/models`` (free), snapshot it, diff against the last
  snapshot, and nominate interesting models. Zero inference. An identical diff
  is recorded once and exits without doing anything else.
* ``weekly`` -- turn a discovery diff into a *bounded* candidate plan with a
  projected cost, dry-run by default. It never promotes a model: no edit to the
  registry, no edit to the app defaults, no spend without an explicit ``--yes``.

Neither function installs a schedule, and neither may be called with a paid
mode unless a caller has already passed a budget ledger.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from scintillate.utils.env import get_env

from .catalog import (
    DEFAULT_DISCOVERY_DIR,
    Catalog,
    ModelInfo,
    default_catalog_path,
    write_snapshot,
)

DISCOVERY_LOG = "discovery-log.jsonl"
PENDING_FILE = "pending-discovery.json"
PENDING_SCHEMA = "scintillate-pending-discovery-1.0"
CANDIDATE_LIMIT = 8
WEEKLY_SOURCE = "discovery"

# Public Venice catalog: same model ids the agent-zero proxy serves.
VENICE_CATALOG_URL = "https://api.venice.ai/api/v1/models"


def catalog_url_for(api_base: Optional[str] = None) -> str:
    """Where the model list lives for the configured inference endpoint.

    The agent-zero inference proxy is a 1:1 Venice model proxy but exposes no
    list route (``/v1/models`` answers "Missing model ID"), so the catalog is
    read from Venice's public ``/models``. That is the same id space the proxy
    serves -- checked by id, not assumed -- and it needs no key.
    """
    override = get_env("EVAL_CATALOG_URL")
    if override:
        return override
    from urllib.parse import urlparse

    from scintillate.engines.llm_defaults import DEFAULT_API_BASE

    base = api_base or os.getenv("LLM_API_BASE") or DEFAULT_API_BASE
    host = urlparse(base).hostname or ""
    if "agent-zero" in host:
        return VENICE_CATALOG_URL
    return f"{base.rstrip('/')}/models"


def fetch_catalog(
    api_base: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout_s: float = 30.0,
    catalog_url: Optional[str] = None,
) -> Dict[str, Any]:
    """GET the model list. Free; no completion is ever requested here.

    Credentials resolve exactly like inference does (the engine's own
    ``llm_defaults``), so discovery can never be "more configured" than the
    harness it is checking for. The Venice catalog is public, so the header is
    best-effort and never printed.
    """
    import requests

    from scintillate.engines.llm_defaults import _api_key

    url = catalog_url or catalog_url_for(api_base)
    key = api_key or os.getenv("LLM_API_KEY") or _api_key()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    response = requests.get(url, headers=headers, timeout=timeout_s)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("catalog endpoint did not return a models list")
    payload["_fetched_at"] = datetime.now(timezone.utc).isoformat()
    payload["_source"] = url
    return payload


def _load_previous(state_dir: Path) -> Optional[Catalog]:
    latest = state_dir / "catalog-latest.json"
    if not latest.is_file():
        return None
    try:
        return Catalog.from_file(latest)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Pending discovery: an unconsumed changed diff must survive identical days
# ---------------------------------------------------------------------------


def pending_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / PENDING_FILE


def load_pending(state_dir: Path | str) -> Optional[Dict[str, Any]]:
    path = pending_path(state_dir)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    return payload if isinstance(payload.get("changes"), dict) else None


def _write_pending(state_dir: Path, record: Dict[str, Any]) -> Path:
    path = pending_path(state_dir)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True, default=str), encoding="utf-8")
    tmp.replace(path)
    return path


def note_pending(state_dir: Path | str, discovery: Dict[str, Any]) -> Dict[str, Any]:
    """Record a changed diff as pending; leave an identical diff's pending alone.

    The bug this exists to prevent: the weekly plan used to read only the *last*
    line of ``discovery-log.jsonl``. One quiet day of identical discovery would
    therefore erase a changed-candidate reevaluation that had never been
    consumed, and the weekly run would report "no_changes" forever after.
    An identical pass is not a consumption event, so it does not touch this
    file at all.
    """
    state_dir = Path(state_dir)
    changes = discovery.get("changes") or {}
    if changes.get("identical"):
        return {"pending": True, "written": False, "reason": "identical diff leaves pending untouched"}

    existing = load_pending(state_dir)
    now = datetime.now(timezone.utc).isoformat()
    record: Dict[str, Any] = {
        "schema": PENDING_SCHEMA,
        "first_seen_at": (existing or {}).get("first_seen_at") or now,
        "last_seen_at": now,
        "observations": int((existing or {}).get("observations") or 0) + 1,
        "changes": changes,
        "candidates": list(discovery.get("candidates") or []),
        "catalog_sha256": discovery.get("snapshot_sha256") or "",
        "snapshot_path": discovery.get("snapshot_path") or "",
        "consumed_at": None,
        "consumed_by": None,
        "history": list((existing or {}).get("history") or [])[-19:]
        + [
            {
                "at": now,
                "added": changes.get("added") or [],
                "removed": changes.get("removed") or [],
                "changed": sorted((changes.get("changed") or {}).keys()),
                "catalog_sha256": discovery.get("snapshot_sha256") or "",
            }
        ],
    }
    _write_pending(state_dir, record)
    return {"pending": True, "written": True, "first_seen_at": record["first_seen_at"],
            "observations": record["observations"], "candidates": len(record["candidates"])}


def consume_pending(state_dir: Path | str, *, consumed_by: str) -> Dict[str, Any]:
    """Mark the pending diff consumed exactly once."""
    state_dir = Path(state_dir)
    record = load_pending(state_dir)
    if record is None:
        return {"consumed": False, "reason": "no pending diff"}
    if record.get("consumed_at"):
        return {"consumed": False, "reason": "already consumed",
                "consumed_at": record.get("consumed_at"),
                "consumed_by": record.get("consumed_by")}
    record["consumed_at"] = datetime.now(timezone.utc).isoformat()
    record["consumed_by"] = consumed_by
    _write_pending(state_dir, record)
    return {"consumed": True, "consumed_at": record["consumed_at"],
            "consumed_by": consumed_by, "catalog_sha256": record.get("catalog_sha256")}


def _candidates_from_diff(
    catalog: Catalog, previous: Optional[Catalog], changes: Dict[str, Any], limit: int
) -> List[Dict[str, Any]]:
    """Models worth a paid test, with the reason. Nomination only, never a run."""
    picks: List[Dict[str, Any]] = []
    seen: set = set()

    def _add(model_id: str, reason: str, price_delta: Optional[float] = None) -> None:
        if model_id in seen or len(picks) >= limit:
            return
        info = catalog.get(model_id)
        if info is None:
            return
        ok_private = info.privacy == "private"
        picks.append(
            {
                "model": model_id,
                "reason": reason,
                "privacy": info.privacy,
                "input_usd": info.input_usd,
                "cache_usd": info.cache_usd,
                "output_usd": info.output_usd,
                "vision": info.vision,
                "effort_options": list(info.effort_options),
                "e2ee": info.e2ee,
                "price_delta_input_usd": price_delta,
                "eligible_for_private_tier": ok_private,
            }
        )
        seen.add(model_id)

    for model_id in changes.get("added", []):
        _add(model_id, "new in catalog")

    for model_id, fields in (changes.get("changed") or {}).items():
        if "input_usd" in fields or "output_usd" in fields:
            delta = None
            if previous is not None:
                before = previous.get(model_id)
                after = catalog.get(model_id)
                if before and after and before.input_usd is not None and after.input_usd is not None:
                    delta = round(after.input_usd - before.input_usd, 6)
            _add(model_id, "price changed", delta)
        if "privacy" in fields:
            _add(model_id, "privacy label changed")
        if "vision" in fields or "effort_options" in fields:
            _add(model_id, "capability changed")

    return picks


def run_discovery(
    *,
    payload: Optional[Dict[str, Any]] = None,
    fetch: bool = False,
    state_dir: Path | str = DEFAULT_DISCOVERY_DIR,
    api_base: Optional[str] = None,
    api_key: Optional[str] = None,
    candidate_limit: int = CANDIDATE_LIMIT,
) -> Dict[str, Any]:
    """One zero-spend discovery pass. Never dispatches inference."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    if payload is None:
        if fetch:
            payload = fetch_catalog(api_base=api_base, api_key=api_key)
        else:
            path = default_catalog_path()
            if path is None:
                raise SystemExit("no catalog payload available; pass --fetch or --catalog")
            payload = json.loads(path.read_text(encoding="utf-8"))

    fetched_at = str(payload.get("_fetched_at") or payload.get("fetched_at") or "")
    previous = _load_previous(state_dir)
    catalog = Catalog.from_payload(payload, source=str(payload.get("_source") or "provided"), fetched_at=fetched_at)

    if previous is None:
        changes = {
            "identical": True,
            "baseline": True,
            "added": [],
            "removed": [],
            "changed": {},
            "before_sha256": "",
            "after_sha256": catalog.sha256,
            "n_models": len(catalog.models),
        }
    else:
        changes = catalog.diff(previous)

    snapshot_path = write_snapshot(payload, state_dir)
    result: Dict[str, Any] = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_path": str(snapshot_path),
        "snapshot_sha256": catalog.sha256,
        "n_models": len(catalog.models),
        "changes": changes,
        "inference_dispatched": 0,
        "skipped_reason": "no_changes" if changes["identical"] else None,
        "candidates": [],
    }
    if not changes["identical"]:
        result["candidates"] = _candidates_from_diff(catalog, previous, changes, candidate_limit)
    else:
        result["note"] = "catalog unchanged; no inference dispatched"

    # A changed diff becomes the pending reevaluation until a weekly run
    # consumes it. An identical pass never touches that record.
    result["pending"] = note_pending(state_dir, result)
    _append_log(state_dir, result)
    return result


def _append_log(state_dir: Path, entry: Dict[str, Any]) -> None:
    path = state_dir / DISCOVERY_LOG
    # An identical diff is worth one line, not a new file every day.
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Weekly bounded candidate plan
# ---------------------------------------------------------------------------


def _config_for_candidate(model: ModelInfo) -> Dict[str, Any]:
    """A minimal whole-pipeline config on one candidate model.

    Deliberately conservative: the same model plans and builds, and a vision
    stage is added only when the model actually has vision.
    """
    effort = None
    if model.effort_options:
        effort = "none" if "none" in model.effort_options else model.effort_options[0]
    stages: Dict[str, Any] = {
        "front": {"model": model.id, "privacy": model.privacy, "max_tokens": 2048},
        "builder": {"model": model.id, "privacy": model.privacy, "max_tokens": 8192},
    }
    if effort:
        stages["front"]["effort"] = effort
        stages["builder"]["effort"] = effort
    if model.effort_options:
        stages["front"]["capabilities"] = ["reasoning"]
        stages["builder"]["capabilities"] = ["reasoning"]
    if model.vision:
        stages["critic"] = {"model": model.id, "privacy": model.privacy, "max_tokens": 1024,
                            "capabilities": ["vision"]}
    return {
        "id": f"discovered-{model.id}",
        "label": f"Discovered candidate: {model.name or model.id}",
        "tier": "cheap",
        "required_privacy": "private" if model.privacy == "private" else "any",
        "notes": "Auto-nominated from a catalog diff; unmeasured until a campaign runs.",
        "stages": stages,
    }


def build_weekly_plan(
    *,
    catalog: Catalog,
    discovery: Dict[str, Any],
    max_candidates: int = 6,
    repeats: int = 3,
    cases: Optional[Sequence[str]] = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Bounded, budget-projected, dry-run-by-default candidate plan."""
    from .pipeline_runner import project_config_cost, phase_cases
    from .stages import PipelineConfig, Stage

    changes = discovery.get("changes") or {}
    plan: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": WEEKLY_SOURCE,
        "dry_run": bool(dry_run),
        "dispatch_authorised": False,
        "promotion": "none",
        "catalog_sha256": catalog.sha256,
        "candidates": [],
        "projected_usd": 0.0,
        "skipped_reason": None,
        "notes": [
            "No model is promoted automatically. A measured campaign and a human "
            "decision are required before any default changes.",
        ],
    }
    if changes.get("identical"):
        plan["skipped_reason"] = "no_changes"
        return plan

    case_list = list(cases or phase_cases("compare"))
    picks = list(discovery.get("candidates") or [])
    if not picks:
        plan["skipped_reason"] = "no_candidates"
        return plan

    configs: List[PipelineConfig] = []
    for pick in picks[: max(0, max_candidates)]:
        model = catalog.get(pick.get("model") or "")
        if model is None or model.e2ee:
            continue
        entry = _config_for_candidate(model)
        stages = {
            role: Stage.from_dict(role, data) for role, data in entry["stages"].items()
        }
        config = PipelineConfig(
            id=entry["id"],
            label=entry["label"],
            tier=entry["tier"],
            required_privacy=entry["required_privacy"],
            notes=entry["notes"],
            stages=stages,
        )
        issues = config.validate(catalog)
        if issues:
            plan["notes"].append(f"skipped {model.id}: {issues[0]}")
            continue
        configs.append(config)

    plan["candidates"] = [
        {
            "config": c.id,
            "model": c.stage("builder").model if c.stage("builder") else "",
            "privacy": c.required_privacy,
            "stages": [s["model"] for s in c.to_public(catalog)["stages"]],
            "projected_usd_per_cell": project_config_cost(c, catalog)["usd_per_cell"],
        }
        for c in configs
    ]
    cells = len(configs) * len(case_list) * max(1, repeats)
    plan["cells"] = cells
    plan["cases"] = case_list
    plan["repeats"] = repeats
    plan["projected_usd"] = round(
        sum(project_config_cost(c, catalog)["usd_per_cell"] for c in configs)
        * len(case_list)
        * max(1, repeats),
        4,
    )
    plan["configs"] = [c.id for c in configs]
    return plan


def run_weekly(
    *,
    state_dir: Path | str = DEFAULT_DISCOVERY_DIR,
    max_candidates: int = 6,
    repeats: int = 3,
    dry_run: bool = True,
    authorised: bool = False,
    results_dir: Optional[Path | str] = None,
    catalog: Optional[Catalog] = None,
) -> Dict[str, Any]:
    """Plan (and, only with explicit authorisation, run) weekly candidate tests."""
    from .catalog import Catalog as _Catalog

    state_dir = Path(state_dir)
    if catalog is None:
        latest = state_dir / "catalog-latest.json"
        catalog = _Catalog.from_file(latest) if latest.is_file() else None
    if catalog is None:
        raise SystemExit("no catalog snapshot; run `python -m bench discover` first")

    discovery = _load_last_discovery(state_dir)
    plan = build_weekly_plan(
        catalog=catalog, discovery=discovery, max_candidates=max_candidates,
        repeats=repeats, dry_run=dry_run,
    )
    plan["state_dir"] = str(state_dir)
    plan["discovery_source"] = discovery.get("source", "unknown")
    pending = discovery.get("pending") if discovery.get("source") == "pending" else None
    plan["pending_discovery"] = (
        {
            "used": True,
            "first_seen_at": pending.get("first_seen_at"),
            "last_seen_at": pending.get("last_seen_at"),
            "observations": pending.get("observations"),
            "catalog_sha256": pending.get("catalog_sha256"),
            "consumed_at": pending.get("consumed_at"),
        }
        if pending
        else {"used": False}
    )
    if dry_run or not authorised or plan.get("skipped_reason"):
        # A dry run reports the pending reevaluation; it must never consume it.
        plan["pending_consumed"] = {"consumed": False}
        return plan

    # A real weekly run is the consumption event for the pending diff. It is
    # recorded once; a later identical day cannot resurrect or erase it.
    plan["pending_consumed"] = (
        consume_pending(state_dir, consumed_by="weekly") if pending else {"consumed": False}
    )

    # A real run needs registry configs, not ad-hoc dicts, so a discovered
    # candidate is only dispatched after a human adds it to the registry.
    plan["notes"].append(
        "authorised run requested, but discovered candidates must first be added to "
        "bench/pipeline_configs.json so every dispatch has a reviewed registry entry"
    )
    plan["dispatch_authorised"] = False
    return plan


def _load_last_discovery(state_dir: Path) -> Dict[str, Any]:
    """The diff a weekly run should act on.

    An unconsumed pending diff wins over the newest log line: a later identical
    daily pass must not hide a changed-candidate reevaluation that has not run
    yet. Only once the pending diff is consumed does the log's last entry
    (which may be the identical pass) become the answer.
    """
    pending = load_pending(state_dir)
    if pending and not pending.get("consumed_at"):
        return {
            "changes": pending.get("changes") or {"identical": True},
            "candidates": pending.get("candidates") or [],
            "pending": pending,
            "source": "pending",
        }
    path = state_dir / DISCOVERY_LOG
    if not path.is_file():
        return {"changes": {"identical": True}, "source": "empty-log"}
    last = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            last = json.loads(line)
        except json.JSONDecodeError:
            continue
    if last is None:
        return {"changes": {"identical": True}, "source": "empty-log"}
    last["source"] = "log"
    return last
