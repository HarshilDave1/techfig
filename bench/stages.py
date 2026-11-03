"""Pipeline stage registry: what runs, on which model, at what cost and privacy.

A Scintillate pipeline is not one model. It is a front planner, a builder, an
optional critic, a bounded repair pass, and (when a figure is judged from an
image) a vision reader. Each is a separate paid dispatch, so each is declared
here with its own model, effort, declared privacy, capability requirements and
fallback chain.

Declared privacy is stored, not inferred: a config that *says* private while a
stage runs on an anonymised model is a bug we want visible in the registry, so
validation cross-checks the declaration against the live catalog and refuses a
mismatch in both directions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .catalog import Catalog

CONFIG_PATH = Path(__file__).resolve().parent / "pipeline_configs.json"

# Roles with a fixed meaning. `vision` is only dispatched when a task asks for
# image judgement; the rest exist in every config.
ROLES = ("front", "builder", "critic", "repair", "vision")
REQUIRED_ROLES = ("front", "builder")

TIERS = ("best", "best-private", "fast", "cheap", "baseline")

KNOWN_CAPABILITIES = ("vision", "reasoning", "json_mode")

MAX_FALLBACK_DEPTH = 3


@dataclass(frozen=True)
class Stage:
    """One dispatch target, plus the chain to try if it fails."""

    role: str
    model: str
    max_tokens: int = 4096
    temperature: float = 0.2
    effort: Optional[str] = None
    provider: str = "a0"
    privacy: str = ""  # declared; validated against the catalog
    capabilities: Tuple[str, ...] = ()
    fallback: Tuple["Stage", ...] = ()

    @classmethod
    def from_dict(cls, role: str, data: Dict[str, Any]) -> "Stage":
        fallback = tuple(
            cls.from_dict(role, item)
            for item in (data.get("fallback") or [])
            if isinstance(item, dict)
        )
        return cls(
            role=role,
            model=str(data.get("model") or ""),
            max_tokens=int(data.get("max_tokens") or 4096),
            temperature=float(data.get("temperature", 0.2)),
            effort=(str(data["effort"]) if data.get("effort") else None),
            provider=str(data.get("provider") or "a0"),
            privacy=str(data.get("privacy") or "").strip().lower(),
            capabilities=tuple(str(c) for c in (data.get("capabilities") or [])),
            fallback=fallback,
        )

    def chain(self, _depth: int = 0) -> Tuple["Stage", ...]:
        """Self followed by its fallbacks, depth-limited to catch a cycle."""
        out: List[Stage] = [self]
        if _depth >= MAX_FALLBACK_DEPTH:
            return tuple(out)
        for fb in self.fallback:
            out.extend(fb.chain(_depth + 1))
        return tuple(out)

    def as_row(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "model": self.model,
            "provider": self.provider,
            "effort": self.effort,
            "privacy": self.privacy,
            "capabilities": list(self.capabilities),
            "max_tokens": self.max_tokens,
        }


@dataclass
class PipelineConfig:
    """A complete, candidate pipeline for one product tier."""

    id: str
    label: str
    tier: str
    stages: Dict[str, Stage] = field(default_factory=dict)
    required_privacy: str = "any"  # "any" | "private"
    notes: str = ""

    # ------------------------------------------------------------ structure

    def stage(self, role: str) -> Optional[Stage]:
        return self.stages.get(role)

    def roles(self) -> List[str]:
        return [r for r in ROLES if r in self.stages]

    def all_stages(self) -> List[Stage]:
        """Every dispatch target including fallbacks, de-duplicated by role+model."""
        seen: Dict[Tuple[str, str], Stage] = {}
        for stage in self.stages.values():
            for item in stage.chain():
                seen.setdefault((item.role, item.model), item)
        return list(seen.values())

    def privacy_of(self, role: str) -> str:
        stage = self.stages.get(role)
        return stage.privacy if stage else ""

    @property
    def is_private(self) -> bool:
        return self.required_privacy == "private"

    # ----------------------------------------------------------- validation

    def validate(self, catalog: Catalog) -> List[str]:
        """Every reason this config must not be dispatched. Empty means usable.

        Fail-closed by design: the runner refuses to dispatch a config with any
        issue, and tests assert that each of these branches fires.
        """
        issues: List[str] = []

        if self.tier not in TIERS:
            issues.append(f"unknown tier {self.tier!r}")
        if self.required_privacy not in ("any", "private"):
            issues.append(f"unknown required_privacy {self.required_privacy!r}")

        for role in self.stages:
            if role not in ROLES:
                issues.append(f"unknown stage role {role!r}")

        for role in REQUIRED_ROLES:
            if role not in self.stages:
                issues.append(f"required stage {role!r} is missing")

        for role, stage in self.stages.items():
            if role not in ROLES:
                continue
            for item in stage.chain():
                label = role if item is stage else f"{role} fallback"
                prefix = f"{label} -> {item.model or '<unset>'}"

                if not item.model:
                    issues.append(f"{label}: no model set")
                    continue

                if item.provider != "a0":
                    issues.append(f"{prefix}: unsupported provider {item.provider!r}")

                for cap in item.capabilities:
                    if cap not in KNOWN_CAPABILITIES:
                        issues.append(f"{prefix}: unknown capability {cap!r}")

                ok, reason = catalog.eligibility(
                    item.model,
                    require_private=self.is_private,
                    require_vision=(role == "vision") or ("vision" in item.capabilities),
                    effort=item.effort,
                    max_tokens=item.max_tokens,
                )
                if not ok:
                    issues.append(f"{prefix}: {reason}")
                    continue

                info = catalog.get(item.model)
                assert info is not None
                if "vision" in item.capabilities and not info.vision:
                    issues.append(f"{prefix}: declares vision but catalog says it has none")
                if "reasoning" in item.capabilities and not info.reasoning:
                    issues.append(f"{prefix}: declares reasoning but catalog says it has none")
                if item.effort and "reasoning" in item.capabilities and not info.reasoning:
                    issues.append(f"{prefix}: effort set on a non-reasoning model")

                # Declared privacy must match the snapshot. A stale declaration is
                # how a "private" tier silently ships an anonymised call.
                if item.privacy and info.privacy and item.privacy != info.privacy:
                    issues.append(
                        f"{prefix}: declares privacy {item.privacy!r} but catalog says "
                        f"{info.privacy!r} -- refresh the registry against the snapshot"
                    )
                if not item.privacy:
                    issues.append(f"{prefix}: privacy not declared in the registry")
                elif self.is_private and item.privacy != "private":
                    issues.append(
                        f"{prefix}: private tier requires every stage (including "
                        f"fallbacks) to be private, declared {item.privacy!r}"
                    )

        return issues

    # --------------------------------------------------------------- report

    def to_public(self, catalog: Optional[Catalog] = None) -> Dict[str, Any]:
        rows = []
        for role in self.roles():
            stage = self.stages[role]
            row = stage.as_row()
            row["fallback"] = [fb.model for fb in stage.fallback]
            info = catalog.get(stage.model) if catalog else None
            row["catalog"] = (
                {
                    "privacy": info.privacy,
                    "input_usd": info.input_usd,
                    "cache_usd": info.cache_usd,
                    "output_usd": info.output_usd,
                    "vision": info.vision,
                    "effort_options": list(info.effort_options),
                    "max_output": info.max_output,
                }
                if info
                else None
            )
            rows.append(row)
        return {
            "id": self.id,
            "label": self.label,
            "tier": self.tier,
            "required_privacy": self.required_privacy,
            "notes": self.notes,
            "stages": rows,
        }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_configs(path: Optional[Path | str] = None) -> List[PipelineConfig]:
    path = Path(path) if path else CONFIG_PATH
    payload = json.loads(path.read_text(encoding="utf-8"))
    out: List[PipelineConfig] = []
    for entry in payload.get("configs") or []:
        stages: Dict[str, Stage] = {}
        for role, data in (entry.get("stages") or {}).items():
            if isinstance(data, dict):
                stages[role] = Stage.from_dict(role, data)
        out.append(
            PipelineConfig(
                id=str(entry.get("id") or ""),
                label=str(entry.get("label") or entry.get("id") or ""),
                tier=str(entry.get("tier") or ""),
                stages=stages,
                required_privacy=str(entry.get("required_privacy") or "any"),
                notes=str(entry.get("notes") or ""),
            )
        )
    return out


def configs_by_id(path: Optional[Path | str] = None) -> Dict[str, PipelineConfig]:
    return {c.id: c for c in load_configs(path)}


def select_configs(
    ids: Optional[Iterable[str]] = None,
    tiers: Optional[Iterable[str]] = None,
    path: Optional[Path | str] = None,
) -> List[PipelineConfig]:
    pool = load_configs(path)
    if ids:
        wanted = set(ids)
        missing = wanted - {c.id for c in pool}
        if missing:
            raise SystemExit(f"unknown config id(s): {', '.join(sorted(missing))}")
        pool = [c for c in pool if c.id in wanted]
    if tiers:
        wanted_tiers = set(tiers)
        pool = [c for c in pool if c.tier in wanted_tiers]
    return pool


def registry_version(path: Optional[Path | str] = None) -> str:
    path = Path(path) if path else CONFIG_PATH
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("version") or "")
    except Exception:
        return ""
