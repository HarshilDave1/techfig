"""Live model-catalog snapshot: ids, privacy, prices, cache rates, capabilities.

The catalog is fetched from the provider's ``/models`` endpoint, which is free.
Nothing in this module spends money, and nothing here trusts a remembered
roster: an id, a price or a privacy label that is not in the snapshot is treated
as unknown, and unknown means *not eligible* rather than "use the old number".

Why this matters: the roster in ``bench/models.json`` carries hand-recorded
list prices from 2026-09-21. The provider's own response is the only source
that can be right about today's rate, so budgets are computed from here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from scintillate.utils.env import get_env

CATALOG_SCHEMA_VERSION = "1"

# Privacy labels the provider actually emits. Anything else -- "", "unknown",
# a new label nobody has audited -- is ineligible by construction.
KNOWN_PRIVACY = ("private", "anonymized")

# Fields whose change makes a previously measured config incomparable.
DIFF_FIELDS = (
    "privacy",
    "input_usd",
    "cache_usd",
    "output_usd",
    "vision",
    "effort_options",
    "max_output",
    "context",
    "offline",
    "e2ee",
)


@dataclass(frozen=True)
class ModelInfo:
    """One model, normalised from the provider catalog."""

    id: str
    name: str = ""
    privacy: str = ""
    input_usd: Optional[float] = None  # USD per million input tokens
    cache_usd: Optional[float] = None  # USD per million cached input tokens
    output_usd: Optional[float] = None  # USD per million output tokens
    context: Optional[int] = None
    max_output: Optional[int] = None
    vision: bool = False
    reasoning: bool = False
    effort_options: Tuple[str, ...] = ()
    e2ee: bool = False
    tee: bool = False
    offline: bool = False
    owned_by: str = ""

    # ---------------------------------------------------------------- prices

    @property
    def price_known(self) -> bool:
        return self.input_usd is not None and self.output_usd is not None

    def cost_usd(
        self, input_tokens: int, output_tokens: int, cached_tokens: int = 0
    ) -> Optional[float]:
        """Exact cost from reported usage. ``None`` when the price is unknown.

        Cached input bills at the cache rate when the catalog publishes one,
        otherwise at the full input rate -- never at zero, because an
        unpublished cache discount is not a free token.
        """
        if not self.price_known:
            return None
        cached = max(0, min(int(cached_tokens or 0), int(input_tokens or 0)))
        cache_rate = self.cache_usd if self.cache_usd is not None else self.input_usd
        assert self.input_usd is not None and self.output_usd is not None
        assert cache_rate is not None
        fresh = max(0, int(input_tokens or 0) - cached)
        return (
            fresh / 1e6 * self.input_usd
            + cached / 1e6 * cache_rate
            + int(output_tokens or 0) / 1e6 * self.output_usd
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "privacy": self.privacy,
            "input_usd": self.input_usd,
            "cache_usd": self.cache_usd,
            "output_usd": self.output_usd,
            "context": self.context,
            "max_output": self.max_output,
            "vision": self.vision,
            "reasoning": self.reasoning,
            "effort_options": list(self.effort_options),
            "e2ee": self.e2ee,
            "tee": self.tee,
            "offline": self.offline,
            "owned_by": self.owned_by,
        }


def _usd(block: Any) -> Optional[float]:
    if not isinstance(block, dict):
        return None
    value = block.get("usd")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def model_from_entry(entry: Dict[str, Any]) -> ModelInfo:
    """Normalise one catalog entry. Missing fields stay ``None``/empty."""
    raw_spec = entry.get("model_spec")
    spec: Dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
    raw_caps = spec.get("capabilities")
    caps: Dict[str, Any] = raw_caps if isinstance(raw_caps, dict) else {}
    raw_pricing = spec.get("pricing")
    pricing: Dict[str, Any] = raw_pricing if isinstance(raw_pricing, dict) else {}
    effort = caps.get("reasoningEffortOptions")
    effort_options: Tuple[str, ...] = ()
    if isinstance(effort, list):
        effort_options = tuple(str(x) for x in effort if isinstance(x, str))
    return ModelInfo(
        id=str(entry.get("id") or ""),
        name=str(spec.get("name") or entry.get("id") or ""),
        privacy=str(spec.get("privacy") or "").strip().lower(),
        input_usd=_usd(pricing.get("input")),
        cache_usd=_usd(pricing.get("cache_input")),
        output_usd=_usd(pricing.get("output")),
        context=_int(spec.get("availableContextTokens")) or _int(entry.get("context_length")),
        max_output=_int(spec.get("maxCompletionTokens")),
        vision=bool(caps.get("supportsVision")),
        reasoning=bool(caps.get("supportsReasoning")),
        effort_options=effort_options,
        e2ee=bool(caps.get("supportsE2EE")),
        tee=bool(caps.get("supportsTeeAttestation")),
        offline=bool(spec.get("offline")),
        owned_by=str(entry.get("owned_by") or ""),
    )


@dataclass
class Catalog:
    """An immutable-in-practice snapshot of the provider catalog."""

    models: Dict[str, ModelInfo] = field(default_factory=dict)
    source: str = ""
    fetched_at: str = ""
    sha256: str = ""

    # ---------------------------------------------------------------- build

    @classmethod
    def from_payload(
        cls, payload: Dict[str, Any], *, source: str = "", fetched_at: str = ""
    ) -> "Catalog":
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise ValueError("catalog payload has no 'data' list")
        models: Dict[str, ModelInfo] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            info = model_from_entry(entry)
            if info.id:
                models[info.id] = info
        cat = cls(models=models, source=source, fetched_at=fetched_at)
        cat.sha256 = cat._digest()
        return cat

    @classmethod
    def from_file(cls, path: Path | str) -> "Catalog":
        path = Path(path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        fetched = ""
        if isinstance(payload, dict):
            fetched = str(payload.get("fetched_at") or payload.get("_fetched_at") or "")
        return cls.from_payload(payload, source=str(path), fetched_at=fetched)

    def _digest(self) -> str:
        canonical = json.dumps(
            {k: v.to_dict() for k, v in sorted(self.models.items())},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # ---------------------------------------------------------------- query

    def get(self, model_id: str) -> Optional[ModelInfo]:
        return self.models.get(model_id or "")

    def __contains__(self, model_id: object) -> bool:
        return model_id in self.models

    def ids(self) -> List[str]:
        return sorted(self.models)

    def public_snapshot(self) -> Dict[str, Any]:
        """The part of the snapshot that belongs in a report: no secrets exist
        here, so the whole normalised table is safe to publish."""
        return {
            "source": self.source,
            "fetched_at": self.fetched_at,
            "sha256": self.sha256,
            "schema_version": CATALOG_SCHEMA_VERSION,
            "models": {k: v.to_dict() for k, v in sorted(self.models.items())},
        }

    # ----------------------------------------------------------- eligibility

    def eligibility(
        self,
        model_id: str,
        *,
        require_private: bool = False,
        require_vision: bool = False,
        effort: Optional[str] = None,
        allow_e2ee: bool = False,
        max_tokens: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Fail-closed eligibility. Returns ``(ok, reason)``.

        Every branch here exists because the alternative is a paid call that is
        either unbudgetable, privacy-leaking, or guaranteed to error.
        """
        info = self.get(model_id)
        if info is None:
            return False, f"unknown model id {model_id!r} (not in catalog {self.sha256[:8]})"
        if info.privacy not in KNOWN_PRIVACY:
            return False, f"privacy for {model_id!r} is {info.privacy!r}, which is not an audited label"
        if require_private and info.privacy != "private":
            return False, f"{model_id!r} is {info.privacy!r} but a private stage is required"
        if info.e2ee and not allow_e2ee:
            return False, (
                f"{model_id!r} is E2EE-only; it needs client-side crypto and is not a "
                f"drop-in private alias for ordinary inference"
            )
        if not info.price_known:
            return False, f"price for {model_id!r} is unknown; an unpriced call cannot be budgeted"
        if require_vision and not info.vision:
            return False, f"{model_id!r} has no vision capability"
        if effort is not None:
            if not info.effort_options:
                return False, f"{model_id!r} does not support reasoning effort (asked for {effort!r})"
            if effort not in info.effort_options:
                return False, (
                    f"{model_id!r} does not offer effort {effort!r}; "
                    f"options are {list(info.effort_options)}"
                )
        if max_tokens is not None:
            # A dispatch needs a finite output bound before it can be reserved:
            # the requested ``max_tokens`` is not trusted to bind the provider
            # (see bench.transport), so the catalog ceiling is the only number
            # the ledger can reserve against. No ceiling means no safe bound.
            if info.max_output is None or int(info.max_output) <= 0:
                return False, (
                    f"{model_id!r} publishes no finite completion ceiling in the catalog; "
                    f"its output cannot be bounded, so it cannot be budgeted"
                )
            if max_tokens > info.max_output:
                return False, (
                    f"max_tokens {max_tokens} exceeds {model_id!r} completion limit {info.max_output}"
                )
        if info.offline:
            return False, f"{model_id!r} is marked offline in the catalog"
        return True, "eligible"

    # ---------------------------------------------------------------- diff

    def diff(self, other: "Catalog") -> Dict[str, Any]:
        """What changed between two snapshots, from ``other`` to ``self``."""
        mine, theirs = set(self.models), set(other.models)
        added = sorted(mine - theirs)
        removed = sorted(theirs - mine)
        changed: Dict[str, List[str]] = {}
        for model_id in sorted(mine & theirs):
            before, after = other.models[model_id].to_dict(), self.models[model_id].to_dict()
            fields = [f for f in DIFF_FIELDS if before.get(f) != after.get(f)]
            if fields:
                changed[model_id] = fields
        identical = not added and not removed and not changed
        return {
            "identical": identical,
            "added": added,
            "removed": removed,
            "changed": changed,
            "before_sha256": other.sha256,
            "after_sha256": self.sha256,
            "n_models": len(self.models),
        }


# ---------------------------------------------------------------------------
# Where the current snapshot lives
# ---------------------------------------------------------------------------

DEFAULT_DISCOVERY_DIR = Path(
    get_env(
        "EVAL_DISCOVERY_DIR",
        str(Path.home() / ".hermes" / "reports" / "2026-10-20-scintillate-tier-eval" / "discovery"),
    )
)

_BOOTSTRAP_CANDIDATES = (
    Path("/home/llamapc/.hermes/reports/2026-10-20-scintillate-tier-eval/catalog.json"),
    Path("/home/llamapc/.hermes/reports/2026-10-20-scintillate-model-eval/catalog.json"),
)


def default_catalog_path() -> Optional[Path]:
    """Latest usable snapshot, or ``None`` when none has been captured yet.

    Order: explicit env override, newest discovery snapshot, then the
    parent-captured bootstrap snapshot. Never falls back to ``models.json``:
    that file is a hand-maintained roster, not a price authority.
    """
    env = get_env("EVAL_CATALOG")
    if env and Path(env).is_file():
        return Path(env)
    latest = DEFAULT_DISCOVERY_DIR / "catalog-latest.json"
    if latest.is_file():
        return latest
    for candidate in _BOOTSTRAP_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def load_default_catalog() -> Optional[Catalog]:
    path = default_catalog_path()
    return Catalog.from_file(path) if path else None


def write_snapshot(payload: Dict[str, Any], out_dir: Path, *, label: str = "catalog") -> Path:
    """Persist a normalised snapshot plus the moving ``latest`` pointer.

    The snapshot file is the audit trail; ``catalog-latest.json`` is what the
    runners read. Both hold the raw provider payload so a later audit can
    re-derive prices without another network call.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stamped = out_dir / f"{label}-{stamp}.json"
    stamped.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    latest = out_dir / f"{label}-latest.json"
    tmp = latest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(latest)
    return latest


def iter_known(catalogs: Iterable[Catalog]) -> Dict[str, ModelInfo]:
    merged: Dict[str, ModelInfo] = {}
    for cat in catalogs:
        merged.update(cat.models)
    return merged
