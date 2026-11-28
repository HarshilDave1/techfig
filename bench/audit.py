"""Durable per-attempt call audit: the evidence behind every paid number.

The ledger records *how much* was reserved and charged. It does not record
*what was called*, *which id actually answered*, or *what usage the provider
reported*. Without that, a spent dollar cannot be reproduced and a
"model" result cannot be distinguished from a harness misroute. This module is
the missing half of the invoice:

* one append-only JSONL record per provider attempt -- successful, failed,
  fallback, critic, repair, retry, or raised;
* exact provider-reported usage fields, kept verbatim;
* requested model, the SDK model string the harness actually sent, the
  endpoint identity (no credentials, no query string, no headers), and the
  upstream ``model`` the provider resolved the request to;
* pricing inputs and the catalog hash those prices came from;
* request/output hashes, finish reason, reservation and settlement
  correlation.

Writes are durable before the caller may accept the result: append, flush,
``fsync``. A resumed campaign appends to the same file and never rewrites or
back-fills history. A campaign written before this module existed is
*attribution-incomplete*, which is a fact about the run -- not something to
guess at afterwards.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

AUDIT_SCHEMA = "scintillate-call-audit-1.0"
AUDIT_VERSION = "1.0.0"
AUDIT_FILENAME = "calls.jsonl"
AUDIT_HEADER_KIND = "header"
AUDIT_ATTEMPT_KIND = "attempt"

# Provider prefixes this harness is allowed to add to a catalog id. Exactly one:
# ``transport._litellm_model`` prefixes a bare id with ``openai/``. Nothing else
# may be normalised away, and there is no prefix/glob/substring matching --
# a resolved id that differs for any other reason is a mismatch.
KNOWN_PROVIDER_PREFIXES = ("openai",)

ALIASES_SCHEMA = "scintillate-resolved-id-aliases-1.0"
DEFAULT_ALIASES_PATH = Path(__file__).with_name("model_aliases.json")
_ALIAS_FORBIDDEN = set("*?[]{}|^$()\\+")

# Fields every attempt record must carry. ``kind``/``audit_schema``/
# ``audit_version``/``recorded_at`` are stamped by the writer and validated
# there, so a partial record is a programming error, not a weaker audit.
REQUIRED_ATTEMPT_FIELDS = (
    "campaign_id",
    "dispatch_id",
    "attempt_id",
    "attempt_number",
    "role",
    "provenance",
    "requested",
    "resolved",
    "usage",
    "response",
    "cost",
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def endpoint_identity(api_base: Optional[str] = None) -> str:
    """Scheme + host + path of the inference endpoint, never a credential.

    The base URL can carry a userinfo component or a query string in a
    deployment; neither belongs in an audit file, and neither is needed to
    reproduce a call. No headers are ever recorded.
    """
    raw = api_base or os.getenv("LLM_API_BASE") or ""
    if not raw:
        try:
            from scintillate.engines.llm_defaults import DEFAULT_API_BASE

            raw = str(DEFAULT_API_BASE or "")
        except Exception:
            raw = ""
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return ""
    if not parsed.scheme or not parsed.hostname:
        return ""
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.hostname}{port}{path}"


def model_prefix(model_id: str) -> str:
    """The provider prefix a catalog id carries, if it carries one."""
    text = str(model_id or "")
    return text.split("/", 1)[0] if "/" in text else ""


def sdk_model_string(model_id: str) -> str:
    """The model string the harness sends. Mirrors ``transport._litellm_model``."""
    text = str(model_id or "")
    return text if "/" in text else f"openai/{text}"


def normalize_model_id(value: Any) -> str:
    """Strip one known provider prefix. No other rewriting is allowed."""
    text = str(value or "").strip()
    if "/" in text:
        prefix, rest = text.split("/", 1)
        if prefix.lower() in KNOWN_PROVIDER_PREFIXES:
            return rest
    return text


def canonical_messages_digest(messages: Iterable[Dict[str, Any]]) -> str:
    payload = json.dumps(list(messages), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def text_digest(text: Any) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def jsonable(value: Any) -> Any:
    """Convert provider objects (pydantic or plain) to JSON-safe primitives.

    Kept lossless for the fields that matter: integers stay integers, so a
    reported token count is never rounded into a different number.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "model_dump"):
        try:
            return jsonable(value.model_dump())
        except Exception:
            pass
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if hasattr(value, "__dict__"):
        return {str(k): jsonable(v) for k, v in vars(value).items() if not str(k).startswith("_")}
    return str(value)


# ---------------------------------------------------------------------------
# Resolved-id attribution
# ---------------------------------------------------------------------------


def load_aliases(path: Optional[Path | str] = None) -> Dict[str, Tuple[str, ...]]:
    """Vetted exact-id aliases: ``requested catalog id -> resolved ids``.

    An alias is a statement that a provider legitimately answers with a
    different name. It is a hand-maintained, reviewed mapping -- never a
    pattern. Wildcards, regex metacharacters and empty values are rejected so
    this cannot degrade into "anything matches anything".
    """
    target = Path(path) if path is not None else DEFAULT_ALIASES_PATH
    if not target.is_file():
        return {}
    payload = json.loads(target.read_text(encoding="utf-8"))
    raw = payload.get("aliases") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        raise ValueError(f"{target}: 'aliases' must be an object")
    aliases: Dict[str, Tuple[str, ...]] = {}
    for requested, resolved in raw.items():
        key = str(requested or "").strip()
        if not key:
            raise ValueError(f"{target}: empty requested id")
        if any(ch in _ALIAS_FORBIDDEN for ch in key):
            raise ValueError(f"{target}: requested id {key!r} contains a pattern character")
        values = resolved if isinstance(resolved, list) else [resolved]
        cleaned: List[str] = []
        for value in values:
            text = str(value or "").strip()
            if not text:
                continue
            if any(ch in _ALIAS_FORBIDDEN for ch in text):
                raise ValueError(f"{target}: resolved id {text!r} contains a pattern character")
            cleaned.append(text)
        if cleaned:
            aliases[key] = tuple(cleaned)
    return aliases


def classify_resolved_id(
    requested: str,
    resolved: Any,
    aliases: Optional[Dict[str, Tuple[str, ...]]] = None,
) -> Dict[str, Any]:
    """Compare the provider's resolved model id with the requested catalog id.

    Returns ``{"status": match|alias|missing|mismatch, ...}``. Missing and
    mismatch are harness attribution faults: the harness cannot prove which
    model produced the output, so the call is not evidence about a model.
    """
    raw = str(resolved or "").strip()
    normalized_requested = normalize_model_id(requested)
    normalized_resolved = normalize_model_id(raw)
    out: Dict[str, Any] = {
        "requested": str(requested or ""),
        "returned": raw,
        "normalized_requested": normalized_requested,
        "normalized_returned": normalized_resolved,
        "status": "mismatch",
        "alias_used": None,
    }
    if not raw:
        out["status"] = "missing"
        return out
    if normalized_resolved == normalized_requested:
        out["status"] = "match"
        return out
    for candidate, allowed in (aliases or {}).items():
        if normalize_model_id(candidate) != normalized_requested:
            continue
        if normalized_resolved in {normalize_model_id(a) for a in allowed}:
            out["status"] = "alias"
            out["alias_used"] = normalized_resolved
            return out
    return out


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


class CallAuditError(RuntimeError):
    """Raised when the audit sink cannot be trusted."""


class CallAuditor:
    """Append-only, fsynced per-attempt audit for one campaign run."""

    def __init__(
        self,
        path: Path | str,
        campaign_id: str,
        *,
        harness_version: str = "",
        catalog_sha256: str = "",
        mode: str = "measured",
    ) -> None:
        self.path = Path(path)
        self.campaign_id = str(campaign_id)
        self.mode = mode
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        if not self.path.exists() or self.path.stat().st_size == 0:
            self._write_header(harness_version, catalog_sha256)
        else:
            header = self._header()
            if header.get("campaign_id") != self.campaign_id:
                raise CallAuditError(
                    f"{self.path} belongs to campaign {header.get('campaign_id')!r}, "
                    f"not {self.campaign_id!r}; refusing to mix audit histories"
                )

    # ------------------------------------------------------------------ io

    def _write_header(self, harness_version: str, catalog_sha256: str) -> None:
        header = {
            "kind": AUDIT_HEADER_KIND,
            "audit_schema": AUDIT_SCHEMA,
            "audit_version": AUDIT_VERSION,
            "campaign_id": self.campaign_id,
            "mode": self.mode,
            "created_at": _utc_now(),
            "harness_version": harness_version,
            "catalog_sha256": catalog_sha256,
            "endpoint": endpoint_identity(),
        }
        self._append(header)

    def _append(self, record: Dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, ensure_ascii=False, default=str)
        with open(self.lock_path, "a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def append_attempt(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Stamp and durably append one attempt record."""
        missing = [f for f in REQUIRED_ATTEMPT_FIELDS if f not in record]
        if missing:
            raise CallAuditError(f"attempt record missing fields: {missing}")
        stamped = {
            **record,
            "kind": AUDIT_ATTEMPT_KIND,
            "audit_schema": AUDIT_SCHEMA,
            "audit_version": AUDIT_VERSION,
            "campaign_id": self.campaign_id,
            "recorded_at": record.get("recorded_at") or _utc_now(),
        }
        self._append(stamped)
        # Prove the write is readable before the caller may accept the output:
        # an unreadable audit is the same as no audit.
        if stamped.get("attempt_id") not in self.attempt_ids():
            raise CallAuditError(
                f"attempt {stamped.get('attempt_id')!r} not readable after append to {self.path}"
            )
        return stamped

    # --------------------------------------------------------------- read

    def records(self) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: List[Dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                out.append(record)
        return out

    def attempts(self) -> List[Dict[str, Any]]:
        return [r for r in self.records() if r.get("kind") == AUDIT_ATTEMPT_KIND]

    def _header(self) -> Dict[str, Any]:
        for record in self.records():
            if record.get("kind") == AUDIT_HEADER_KIND:
                return record
        return {}

    def count(self) -> int:
        return len(self.attempts())

    def sha256(self) -> str:
        if not self.path.is_file():
            return ""
        digest = hashlib.sha256()
        with open(self.path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def attempt_ids(self) -> List[str]:
        return [str(r.get("attempt_id") or "") for r in self.attempts()]


# ---------------------------------------------------------------------------
# Summary + coverage
# ---------------------------------------------------------------------------


def summarise_auditor(auditor: CallAuditor) -> Dict[str, Any]:
    records = auditor.attempts()
    statuses = {"match": 0, "alias": 0, "missing": 0, "mismatch": 0}
    roles: Dict[str, int] = {}
    usage_present = 0
    usage_missing = 0
    over_reservation = 0
    harness_errors = 0
    for record in records:
        resolved = record.get("resolved") or {}
        status = str(resolved.get("status") or "missing")
        statuses[status] = statuses.get(status, 0) + 1
        role = str(record.get("role") or "unknown")
        roles[role] = roles.get(role, 0) + 1
        usage = record.get("usage") or {}
        if usage.get("present"):
            usage_present += 1
        else:
            usage_missing += 1
        cost = record.get("cost") or {}
        if cost.get("over_reservation"):
            over_reservation += 1
        if record.get("harness_error"):
            harness_errors += 1
    attribution_complete = bool(records) and not (
        statuses["missing"] or statuses["mismatch"] or over_reservation or harness_errors
    )
    return {
        "schema": AUDIT_SCHEMA,
        "version": AUDIT_VERSION,
        "path": auditor.path.name,
        "campaign_id": auditor.campaign_id,
        "records": len(records),
        "sha256": auditor.sha256(),
        "bytes": auditor.path.stat().st_size if auditor.path.is_file() else 0,
        "roles": roles,
        "attribution": {
            "complete": attribution_complete,
            "resolved_id": dict(statuses),
            "usage_present": usage_present,
            "usage_missing": usage_missing,
            "over_reservation": over_reservation,
            "harness_errors": harness_errors,
        },
        "attempt_ids": [str(r.get("attempt_id") or "") for r in records],
    }


def audit_coverage(expected_ids: Iterable[str], audited_ids: Iterable[str]) -> Dict[str, Any]:
    """Does the audit cover every dispatch the ledger charged for?"""
    expected = {str(i) for i in expected_ids if i}
    audited = {str(i) for i in audited_ids if i}
    missing = sorted(expected - audited)
    extra = sorted(audited - expected)
    return {
        "expected": len(expected),
        "audited": len(audited),
        "missing": missing[:50],
        "extra": extra[:50],
        "complete": not missing and not extra and bool(expected),
    }


# ---------------------------------------------------------------------------
# Legacy campaigns: mark, never back-fill
# ---------------------------------------------------------------------------

LEGACY_REGISTRY = "ATTRIBUTION_INCOMPLETE.json"


def _meta_of(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    meta = payload.get("meta") if isinstance(payload, dict) else None
    return meta if isinstance(meta, dict) else {}


def legacy_measured_campaigns(results_dir: Path | str) -> List[Dict[str, Any]]:
    """Measured campaigns that cannot prove their own attribution.

    A run is attribution-complete only when it carries an audit block with an
    attached sink, complete resolved-id status, and no harness error. Anything
    else -- including every campaign created before the audit existed -- is
    listed with the reason. No numbers are inferred for them.
    """
    root = Path(results_dir)
    out: List[Dict[str, Any]] = []
    if not root.is_dir():
        return out
    for run_json in sorted(root.glob("*/run.json")):
        meta = _meta_of(run_json)
        if meta.get("track") != "pipeline" or meta.get("mode") != "measured":
            continue
        audit = meta.get("audit") if isinstance(meta.get("audit"), dict) else None
        reasons: List[str] = []
        if not audit:
            reasons.append("no call audit block (written before per-attempt audit existed)")
        else:
            if not audit.get("attached"):
                reasons.append("audit sink not attached")
            attribution = audit.get("attribution") or {}
            if not attribution.get("complete"):
                reasons.append("resolved-id/usage attribution incomplete")
            coverage = audit.get("coverage") or {}
            if coverage.get("missing"):
                reasons.append(f"{len(coverage['missing'])} ledger dispatch(es) not audited")
        if meta.get("harness_faults"):
            reasons.append(f"{meta['harness_faults']} harness attribution fault(s)")
        if reasons:
            out.append(
                {
                    "campaign_id": str(meta.get("campaign_id") or run_json.parent.name),
                    "run_json": str(run_json),
                    "reasons": reasons,
                    "status": "attribution_incomplete",
                    "note": "not back-filled: usage/resolved ids are unknown for these calls",
                }
            )
    return out


def write_legacy_registry(
    results_dir: Path | str,
    *,
    path: Optional[Path | str] = None,
) -> Tuple[Path, Dict[str, Any]]:
    """Persist the attribution-incomplete registry (sidecar; run.json untouched)."""
    root = Path(results_dir)
    target = Path(path) if path is not None else root / LEGACY_REGISTRY
    runs = legacy_measured_campaigns(root)
    payload = {
        "schema": "scintillate-attribution-incomplete-1.0",
        "generated_at": _utc_now(),
        "policy": (
            "Runs listed here dispatched real budget but cannot prove which model answered "
            "or what usage was reported. They are excluded from evidence and are never "
            "back-filled with estimated usage."
        ),
        "runs": {entry["campaign_id"]: entry for entry in runs},
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(target)
    return target, payload
