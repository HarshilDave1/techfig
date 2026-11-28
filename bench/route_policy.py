"""Evaluation-only route policy: which provider routes may be paid for.

A requested output limit is not proof that the provider honours it. The
2026-10-21 baseline screen asked ``deepseek-v4-flash-0731-fast`` for
``max_completion_tokens=8192`` and was billed ``completion_tokens=32768`` with
``reasoning_tokens=32769`` against a catalog ceiling of 32768. That call is
valid evidence about the *route* (the provider did not bound output) and
invalid evidence about the model: no finite honoured cap was demonstrated, so
the ledger has no bound it can reserve that the provider will respect.

This module keeps that verdict durable and explicit instead of leaving it in
prose:

* one JSON file of quarantine records, stored next to the run evidence and
  never inside the ledger, the catalog, or a historical ``run.json``;
* each record is keyed by model id and carries the exact campaign, attempt id,
  requested limit, catalog ceiling and observed usage that justify it;
* enforcement is pre-dispatch and fail-closed: a config that names a
  quarantined route in any stage *or fallback* is refused before a reservation
  exists, so screening unrelated eligible arms costs nothing and the global
  "stop paying for an unattributable route" rule is preserved;
* clearing is an explicit operator act (:meth:`RoutePolicy.clear`) with an
  author and a reason, because "it worked that one time" is not verification.

Nothing here decides model quality and nothing here spends money.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from scintillate.utils.env import get_env

ROUTE_POLICY_SCHEMA = "techfig-route-policy/1.0.0"
ROUTE_POLICY_FILENAME = "route_policy.json"

# Fault kinds that are a property of the provider route rather than of the
# harness or the catalog. Both say the same thing: a finite output budget was
# requested and the provider ignored it. That cannot be fixed by retrying,
# re-pricing, or sampling more cells.
PROVIDER_INCOMPATIBLE_KINDS = ("output_bound", "output_cap")

# Which effort values the record covers. A route is quarantined as a whole:
# the catalog publishes one completion ceiling per model, and the observed
# breach happened with the effort the stage actually sent.
_REASONS = {
    "output_bound": (
        "provider reported more billable output than the catalog completion "
        "ceiling the ledger reserved against"
    ),
    "output_cap": (
        "provider reported more output than the request's own limit "
        "(requested output parameter not honoured)"
    ),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class QuarantineRecord:
    """One route, one observed breach, and the evidence that proves it."""

    model: str
    kind: str
    reason: str
    campaign_id: str
    attempt_id: str
    harness_version: str
    output_limit_param: str
    requested_output_tokens: int
    billable_output_bound_tokens: int
    catalog_ceiling_tokens: Optional[int] = None
    observed_completion_tokens: Optional[int] = None
    observed_reasoning_tokens: Optional[int] = None
    observed_billable_output_tokens: Optional[int] = None
    effort: Optional[str] = None
    evidence: str = ""
    recorded_at: str = field(default_factory=_utc_now)
    cleared_at: Optional[str] = None
    cleared_by: Optional[str] = None
    cleared_reason: Optional[str] = None

    @property
    def cleared(self) -> bool:
        return bool(self.cleared_at)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QuarantineRecord":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in (data or {}).items() if k in known})

    def summary(self) -> str:
        return (
            f"{self.model}: {self.reason} (requested {self.requested_output_tokens} via "
            f"{self.output_limit_param}, observed completion "
            f"{self.observed_completion_tokens}/reasoning {self.observed_reasoning_tokens}, "
            f"catalog ceiling {self.catalog_ceiling_tokens}); evidence "
            f"{self.campaign_id}/{self.attempt_id}"
        )


class RoutePolicy:
    """Durable, file-backed quarantine list. Absent file == nothing quarantined."""

    def __init__(self, path: Path | str, records: Optional[List[QuarantineRecord]] = None):
        self.path = Path(path)
        self.records: List[QuarantineRecord] = list(records or [])

    # ------------------------------------------------------------------ load

    @classmethod
    def load(cls, path: Path | str, *, strict: bool = False) -> "RoutePolicy":
        path = Path(path)
        if not path.is_file():
            return cls(path)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # A corrupt policy file must never be read as "nothing quarantined":
            # that would silently re-enable a route we already proved unusable.
            raise SystemExit(f"route policy {path} is unreadable: {exc}") from exc
        records = [
            QuarantineRecord.from_dict(item)
            for item in (payload.get("quarantined") or [])
            if isinstance(item, dict)
        ]
        return cls(path, records)

    @classmethod
    def default_path(cls, results_dir: Path | str) -> Path:
        override = get_env("ROUTE_POLICY")
        return Path(override) if override else Path(results_dir) / ROUTE_POLICY_FILENAME

    # ---------------------------------------------------------------- queries

    def quarantined(self, model: str) -> Optional[QuarantineRecord]:
        """The active record for ``model``, or None when the route is usable."""
        for record in self.records:
            if record.model == model and not record.cleared:
                return record
        return None

    def active(self) -> List[QuarantineRecord]:
        return [r for r in self.records if not r.cleared]

    def to_public(self) -> Dict[str, Any]:
        return {
            "schema": ROUTE_POLICY_SCHEMA,
            "path": str(self.path),
            "policy": (
                "a route is quarantined when a measured call shows the provider "
                "ignored a finite output budget; quarantined routes are refused "
                "before dispatch, including fallback uses, until an operator "
                "clears them with verification"
            ),
            "quarantined": [r.to_dict() for r in self.active()],
        }

    # ---------------------------------------------------------------- writes

    def quarantine(self, record: QuarantineRecord) -> QuarantineRecord:
        """Append or refresh a record. Idempotent on (model, kind, attempt_id)."""
        for existing in self.records:
            if (
                existing.model == record.model
                and existing.kind == record.kind
                and existing.attempt_id == record.attempt_id
            ):
                return existing
        # A new breach supersedes an older cleared record for the same route:
        # the route has been observed ignoring the cap again.
        for existing in self.records:
            if existing.model == record.model and existing.cleared:
                self.records.remove(existing)
                break
        self.records.append(record)
        self.save()
        return record

    def clear(self, model: str, *, by: str, reason: str) -> Optional[QuarantineRecord]:
        touched: Optional[QuarantineRecord] = None
        for record in self.records:
            if record.model == model and not record.cleared:
                record.cleared_at = _utc_now()
                record.cleared_by = by
                record.cleared_reason = reason
                touched = record
        if touched is not None:
            self.save()
        return touched

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": ROUTE_POLICY_SCHEMA,
            "updated_at": _utc_now(),
            "quarantined": [r.to_dict() for r in self.records],
        }
        # Atomic replace: a crash mid-write must never leave a truncated policy
        # that reads as "no quarantines".
        fd, tmp = tempfile.mkstemp(prefix=".route_policy.", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _field(call: Any, name: str, default: Any = None) -> Any:
    """Read a field from a ``CallResult`` or its ``to_dict()`` form."""
    if isinstance(call, dict):
        return call.get(name, default)
    return getattr(call, name, default)


def record_from_call(
    *,
    call: Any,
    kind: str,
    campaign_id: str,
    harness_version: str,
    evidence: Path | str,
    catalog_ceiling: Optional[int] = None,
) -> Optional[QuarantineRecord]:
    """Build a quarantine record from an exact faulting ``CallResult``.

    Returns None when the fault is not a provider-incompatibility or when there
    is no measured call to point at: an empty record would be a claim without
    evidence.
    """
    if kind not in PROVIDER_INCOMPATIBLE_KINDS or call is None:
        return None
    model = str(_field(call, "model", "") or "")
    if not model:
        return None
    reason = _REASONS.get(kind, "provider-incompatible output accounting")
    return QuarantineRecord(
        model=model,
        kind=kind,
        reason=reason,
        campaign_id=campaign_id,
        attempt_id=str(_field(call, "attempt_id", "") or ""),
        harness_version=harness_version,
        output_limit_param=str(_field(call, "output_limit_param", "") or ""),
        requested_output_tokens=int(_field(call, "requested_output_tokens", 0) or 0),
        billable_output_bound_tokens=int(_field(call, "billable_output_bound", 0) or 0),
        catalog_ceiling_tokens=catalog_ceiling,
        observed_completion_tokens=int(_field(call, "output_tokens", 0) or 0),
        observed_reasoning_tokens=int(_field(call, "reasoning_tokens", 0) or 0),
        observed_billable_output_tokens=int(_field(call, "billable_output_tokens", 0) or 0),
        effort=_field(call, "effort", None),
        evidence=str(evidence),
    )


def config_quarantine_issues(config: Any, policy: Optional[RoutePolicy]) -> List[str]:
    """Every stage/fallback in ``config`` that names a quarantined route.

    Checked across the whole chain, so a quarantined model cannot re-enter a
    campaign as somebody's fallback.
    """
    if policy is None:
        return []
    issues: List[str] = []
    for stage in config.all_stages():
        record = policy.quarantined(stage.model)
        if record is not None:
            issues.append(f"{stage.role} -> {stage.model}: route quarantined: {record.summary()}")
    return issues
