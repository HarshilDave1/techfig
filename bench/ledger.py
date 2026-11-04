"""Durable spend ledger with atomic reservations.

The rule this module enforces: **no dispatch without a reservation**. A
reservation is written and fsynced before the provider request leaves the
process, and it is held against the cap until it settles. If the process dies
mid-call the reservation stays outstanding, which over-counts rather than
under-counts -- and over-counting is the only safe direction when the invoice
is real money.

Caps are shared by every caller (manual CLI, cron, two shells at once) because
they are enforced against one file under an exclusive ``flock``, not in memory.

Two buckets:

* ``initial`` -- the one-off evaluation authorisation (default $5).
* ``monthly`` -- the recurring authorisation (default $10 per calendar month),
  also bounded by a lifetime ceiling of ``initial + monthly * months_elapsed``
  so N concurrent processes cannot each spend the full monthly allowance.

Settlement is only allowed to move *down* from the reservation when the
provider actually reported usage. No usage, an error, or a timeout charges the
full reservation.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

DEFAULT_INITIAL_USD = 5.0
DEFAULT_MONTHLY_USD = 10.0


class BudgetExceeded(RuntimeError):
    """Raised before dispatch when a reservation would breach a cap."""


class LedgerBusy(RuntimeError):
    """Raised when the ledger lock could not be taken in time."""


def utc_month(ts: Optional[datetime] = None) -> str:
    ts = ts or datetime.now(timezone.utc)
    return ts.strftime("%Y-%m")


def _valid_month(month: str) -> str:
    if not isinstance(month, str) or not _MONTH_RE.match(month):
        raise ValueError(f"month must be YYYY-MM, got {month!r}")
    return month


def _months_inclusive(start: str, end: str) -> int:
    _valid_month(start)
    _valid_month(end)
    sy, sm = int(start[:4]), int(start[5:])
    ey, em = int(end[:4]), int(end[5:])
    return max(1, (ey - sy) * 12 + (em - sm) + 1)


@dataclass
class _State:
    id: str
    reserved_usd: float
    month: str
    bucket: str
    meta: Dict[str, Any]
    charged_usd: Optional[float] = None
    usage_based: Optional[bool] = None
    note: str = ""
    created_at: str = ""
    settled_at: str = ""
    over_reservation: bool = False

    @property
    def status(self) -> str:
        return "settled" if self.charged_usd is not None else "reserved"

    @property
    def effective_usd(self) -> float:
        return self.charged_usd if self.charged_usd is not None else self.reserved_usd

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "reserved_usd": round(self.reserved_usd, 8),
            "charged_usd": None if self.charged_usd is None else round(self.charged_usd, 8),
            "over_reservation": self.over_reservation,
            "month": self.month,
            "bucket": self.bucket,
            "usage_based": self.usage_based,
            "note": self.note,
            "created_at": self.created_at,
            "settled_at": self.settled_at,
            "meta": self.meta,
        }


class SpendLedger:
    """Append-only JSONL ledger. One instance per process; safe across processes."""

    def __init__(
        self,
        path: Path | str,
        *,
        initial_usd: float = DEFAULT_INITIAL_USD,
        monthly_usd: float = DEFAULT_MONTHLY_USD,
        initial_month: Optional[str] = None,
        lock_timeout_s: float = 15.0,
    ) -> None:
        self.path = Path(path)
        if self.path.suffix == ".jsonl":
            self.path = self.path.parent
        self.path.mkdir(parents=True, exist_ok=True)
        self.entries_path = self.path / "ledger.jsonl"
        self.lock_path = self.path / "ledger.lock"
        self.initial_usd = float(initial_usd)
        self.monthly_usd = float(monthly_usd)
        self.initial_month = _valid_month(initial_month or utc_month())
        self.lock_timeout_s = float(lock_timeout_s)

    # ------------------------------------------------------------------ io

    def entries(self) -> List[Dict[str, Any]]:
        if not self.entries_path.is_file():
            return []
        out: List[Dict[str, Any]] = []
        for line in self.entries_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                # A torn final line means a crash mid-append. Skip it: the
                # missing reservation is re-derived conservatively on the next
                # dispatch, and dropping it never invents spending.
                continue
            if isinstance(record, dict) and record.get("kind"):
                out.append(record)
        return out

    def torn_line_count(self) -> int:
        if not self.entries_path.is_file():
            return 0
        torn = 0
        for line in self.entries_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                json.loads(line)
            except json.JSONDecodeError:
                torn += 1
        return torn

    def _append(self, record: Dict[str, Any]) -> None:
        record = {"t": datetime.now(timezone.utc).isoformat(), **record}
        with open(self.entries_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    class _Lock:
        def __init__(self, path: Path, timeout_s: float) -> None:
            self.path = path
            self.timeout_s = timeout_s
            self.fh = None

        def __enter__(self):
            self.fh = open(self.path, "a+", encoding="utf-8")
            deadline = time.monotonic() + self.timeout_s
            while True:
                try:
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self.fh
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        self.fh.close()
                        raise LedgerBusy(
                            f"could not lock {self.path} within {self.timeout_s}s; "
                            "refusing to spend without a verified budget"
                        )
                    time.sleep(0.02)

        def __exit__(self, *exc):
            if self.fh is not None:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                self.fh.close()

    def _lock(self):
        return SpendLedger._Lock(self.lock_path, self.lock_timeout_s)

    # -------------------------------------------------------------- replay

    def _states(self, entries: Optional[List[Dict[str, Any]]] = None) -> Dict[str, _State]:
        states: Dict[str, _State] = {}
        for record in entries if entries is not None else self.entries():
            kind = record.get("kind")
            dispatch_id = record.get("id")
            if not isinstance(dispatch_id, str) or not dispatch_id:
                continue
            if kind == "reserve":
                try:
                    amount = float(record.get("usd") or 0.0)
                except (TypeError, ValueError):
                    amount = 0.0
                states[dispatch_id] = _State(
                    id=dispatch_id,
                    reserved_usd=amount,
                    month=str(record.get("month") or self.initial_month),
                    bucket=str(record.get("bucket") or "monthly"),
                    meta=record.get("meta") or {},
                    created_at=str(record.get("t") or ""),
                )
            elif kind == "settle":
                state = states.get(dispatch_id)
                if state is None:
                    continue
                try:
                    charged = record.get("usd")
                    state.charged_usd = float(charged) if charged is not None else state.reserved_usd
                except (TypeError, ValueError):
                    state.charged_usd = state.reserved_usd
                if not math.isfinite(state.charged_usd):
                    # A non-finite charge would poison every cap calculation.
                    # Fall back to the reservation, which over-counts safely.
                    state.charged_usd = state.reserved_usd
                state.usage_based = bool(record.get("usage_based"))
                state.note = str(record.get("note") or "")
                state.over_reservation = bool(record.get("over_reservation"))
                state.settled_at = str(record.get("t") or "")
        return states

    # ---------------------------------------------------------------- query

    def state(self, dispatch_id: str) -> Optional[Dict[str, Any]]:
        state = self._states().get(dispatch_id)
        return state.to_dict() if state else None

    def committed(self, month: Optional[str] = None) -> float:
        """Worst-case spend: settled charges plus every outstanding reservation."""
        states = self._states()
        total = 0.0
        for state in states.values():
            if month is not None and state.month != _valid_month(month):
                continue
            total += state.effective_usd
        return round(total, 8)

    def lifetime(self) -> float:
        return self.committed()

    def bucket_committed(self, bucket: str) -> float:
        return round(
            sum(s.effective_usd for s in self._states().values() if s.bucket == bucket), 8
        )

    def call_count(self) -> int:
        return len(self._states())

    # ----------------------------------------------------------------- caps

    def ceiling(self, month: str) -> float:
        """Lifetime ceiling: the initial grant plus one monthly grant per month
        from the initial month to ``month`` inclusive."""
        return round(self.initial_usd + self.monthly_usd * _months_inclusive(self.initial_month, month), 8)

    def check_caps(self, usd: float, *, month: str, bucket: str, states=None) -> None:
        """Raise ``BudgetExceeded`` (before any dispatch) if this cannot fit."""
        states = states if states is not None else self._states()
        if usd < 0:
            raise ValueError("reservation amount must be non-negative")

        monthly_used = round(
            sum(s.effective_usd for s in states.values() if s.month == month), 8
        )
        if monthly_used + usd > self.monthly_usd + 1e-9:
            raise BudgetExceeded(
                f"budget refused (monthly cap): {monthly_used:.4f} committed + {usd:.4f} "
                f"requested exceeds ${self.monthly_usd:.2f} for {month}"
            )

        lifetime_used = round(sum(s.effective_usd for s in states.values()), 8)
        ceiling = self.ceiling(month)
        if lifetime_used + usd > ceiling + 1e-9:
            raise BudgetExceeded(
                f"budget refused (lifetime ceiling): {lifetime_used:.4f} committed + "
                f"{usd:.4f} requested exceeds ${ceiling:.2f} (initial "
                f"${self.initial_usd:.2f} + ${self.monthly_usd:.2f}/month since {self.initial_month})"
            )

        if bucket == "initial":
            initial_used = round(
                sum(s.effective_usd for s in states.values() if s.bucket == "initial"), 8
            )
            if initial_used + usd > self.initial_usd + 1e-9:
                raise BudgetExceeded(
                    f"budget refused (initial bucket): {initial_used:.4f} committed + "
                    f"{usd:.4f} requested exceeds ${self.initial_usd:.2f}"
                )
        elif bucket != "monthly":
            raise ValueError(f"unknown bucket {bucket!r}")

    # ------------------------------------------------------------- mutate

    def claim(
        self,
        dispatch_id: str,
        usd: float,
        *,
        bucket: str = "monthly",
        month: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], bool]:
        """Atomically reserve ``dispatch_id`` and say whether *this caller* owns it.

        Check-then-reserve must be one critical section: two workers that both
        read "no state" outside the lock would both reserve the same id and
        both dispatch, and ``settle`` records only one charge -- the loser's
        spend would disappear from the ledger while the cap still treated the
        money as unspent.

        Returns ``(state, created)``. ``created`` is True only for the caller
        that wrote the reservation; every other caller gets the existing state
        with ``created=False`` and must not dispatch. A cap breach raises
        ``BudgetExceeded`` before anything is written, so a refusal costs $0.
        """
        if not dispatch_id:
            raise ValueError("dispatch_id is required")
        month = _valid_month(month or utc_month())
        amount = round(float(usd), 8)

        with self._lock():
            states = self._states()
            existing = states.get(dispatch_id)
            if existing is not None:
                return existing.to_dict(), False
            self.check_caps(amount, month=month, bucket=bucket, states=states)
            self._append(
                {
                    "kind": "reserve",
                    "id": dispatch_id,
                    "usd": amount,
                    "month": month,
                    "bucket": bucket,
                    "meta": meta or {},
                }
            )
            return self._states()[dispatch_id].to_dict(), True

    def reserve(
        self,
        dispatch_id: str,
        usd: float,
        *,
        bucket: str = "monthly",
        month: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Reserve budget for one dispatch. Idempotent by ``dispatch_id``.

        Returns the state dict. If the id is already settled the caller must
        reuse the stored result instead of dispatching again; if it is still
        reserved, a previous attempt died mid-flight and the caller must treat
        the call as indeterminate rather than retrying it blindly.

        Dispatch decisions must use :meth:`claim` instead: only its return
        value distinguishes the owning caller from a replayed one.
        """
        state, _created = self.claim(
            dispatch_id, usd, bucket=bucket, month=month, meta=meta
        )
        return state

    def settle(
        self,
        dispatch_id: str,
        usd: Optional[float],
        *,
        usage_based: bool = True,
        note: str = "",
    ) -> Dict[str, Any]:
        """Close a reservation.

        ``usd=None`` (no usage reported) or ``usage_based=False`` charges the
        full reservation: an unmeasured call is assumed to have cost what we
        budgeted for it. A reported cost above the reservation is recorded in
        full -- real spend is never under-reported -- and the record carries
        ``over_reservation`` so the caller can fail closed on the accounting
        instead of pretending the bound held.
        """
        if usd is not None and not isinstance(usd, bool):
            try:
                numeric = float(usd)
            except (TypeError, ValueError):
                raise ValueError(f"settlement amount must be numeric, got {usd!r}")
            if not math.isfinite(numeric):
                raise ValueError(f"settlement amount must be finite, got {usd!r}")
        with self._lock():
            states = self._states()
            state = states.get(dispatch_id)
            if state is None:
                raise KeyError(f"no reservation for {dispatch_id!r}")
            if state.charged_usd is not None:
                return state.to_dict()

            if not usage_based or usd is None:
                charged = state.reserved_usd
                usage_based = False
            else:
                charged = max(float(usd), 0.0)
            over_reservation = False
            if charged > state.reserved_usd + 1e-12:
                over_reservation = True
                note = (note + " | charged above reservation").strip(" |")

            self._append(
                {
                    "kind": "settle",
                    "id": dispatch_id,
                    "usd": round(charged, 8),
                    "reserved_usd": round(state.reserved_usd, 8),
                    "over_reservation": over_reservation,
                    "excess_usd": round(max(0.0, charged - state.reserved_usd), 8)
                    if over_reservation
                    else 0.0,
                    "usage_based": bool(usage_based),
                    "note": note,
                }
            )
            return self._states()[dispatch_id].to_dict()

    def settle_all_outstanding(self, note: str = "campaign ended with open reservation") -> int:
        """Conservatively close anything left open (crash recovery)."""
        closed = 0
        for state in self._states().values():
            if state.charged_usd is None:
                self.settle(state.id, None, usage_based=False, note=note)
                closed += 1
        return closed

    # ------------------------------------------------------------- summary

    def summary(self, month: Optional[str] = None) -> Dict[str, Any]:
        month = _valid_month(month or utc_month())
        states = self._states()
        monthly_used = round(sum(s.effective_usd for s in states.values() if s.month == month), 8)
        initial_used = round(sum(s.effective_usd for s in states.values() if s.bucket == "initial"), 8)
        lifetime = round(sum(s.effective_usd for s in states.values()), 8)
        open_reservations = [s.id for s in states.values() if s.charged_usd is None]
        over_reservation = [s.id for s in states.values() if s.over_reservation]
        return {
            "month": month,
            "initial_usd": self.initial_usd,
            "monthly_usd": self.monthly_usd,
            "initial_month": self.initial_month,
            "initial_committed_usd": initial_used,
            "initial_remaining_usd": round(max(0.0, self.initial_usd - initial_used), 8),
            "monthly_committed_usd": monthly_used,
            "monthly_remaining_usd": round(max(0.0, self.monthly_usd - monthly_used), 8),
            "lifetime_committed_usd": lifetime,
            "lifetime_ceiling_usd": self.ceiling(month),
            "dispatches": len(states),
            "open_reservations": open_reservations,
            "over_reservation": over_reservation,
            "torn_lines": self.torn_line_count(),
            "ledger_path": str(self.entries_path),
        }
