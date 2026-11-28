"""Model invocation, the tier roster, and offline fixture providers.

Real models go through litellm against whatever OpenAI-compatible endpoint
``scintillate.engines.llm_defaults`` resolves. Fixture providers need no network
and exist so the harness itself can be tested and regression-checked without
spending money -- see ``python -m bench selftest``.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

ROSTER_PATH = Path(__file__).resolve().parent / "models.json"


@dataclass
class ModelSpec:
    """One benchmarked model."""

    id: str
    tier: str
    display: str = ""
    usd_per_m_input: Optional[float] = None
    usd_per_m_output: Optional[float] = None

    def __post_init__(self) -> None:
        if not self.display:
            self.display = self.id

    def cost_usd(self, input_tokens: int, output_tokens: int) -> Optional[float]:
        """None when pricing is unknown -- never silently zero."""
        if self.usd_per_m_input is None or self.usd_per_m_output is None:
            return None
        return (
            input_tokens / 1e6 * self.usd_per_m_input
            + output_tokens / 1e6 * self.usd_per_m_output
        )


@dataclass
class Completion:
    """One model response."""

    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_s: float = 0.0
    error: Optional[str] = None
    finish_reason: str = ""

    @property
    def ok(self) -> bool:
        return self.error is None


# ---------------------------------------------------------------------------
# Roster
# ---------------------------------------------------------------------------


def load_roster(path: Path | str = ROSTER_PATH) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def roster_models(
    roster: Optional[Dict[str, Any]] = None,
    tiers: Optional[List[str]] = None,
    ids: Optional[List[str]] = None,
) -> List[ModelSpec]:
    """Flatten the roster to ModelSpecs, optionally filtered by tier or id."""
    roster = roster or load_roster()
    out: List[ModelSpec] = []
    for tier_name, tier in (roster.get("tiers") or {}).items():
        if tiers and tier_name not in tiers:
            continue
        for entry in tier.get("models") or []:
            out.append(
                ModelSpec(
                    id=entry["id"],
                    tier=tier_name,
                    display=entry.get("display", ""),
                    usd_per_m_input=entry.get("usd_per_m_input"),
                    usd_per_m_output=entry.get("usd_per_m_output"),
                )
            )
    if ids:
        wanted = set(ids)
        known = {m.id for m in out}
        # An id not in the roster is still runnable -- it just has no pricing.
        out = [m for m in out if m.id in wanted]
        for extra in sorted(wanted - known):
            out.append(ModelSpec(id=extra, tier="unlisted"))
    return out


def tier_metadata(roster: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, str]]:
    roster = roster or load_roster()
    return {
        name: {"label": t.get("label", name), "intent": t.get("intent", "")}
        for name, t in (roster.get("tiers") or {}).items()
    }


# ---------------------------------------------------------------------------
# Live calls
# ---------------------------------------------------------------------------


def call_model(
    model: ModelSpec,
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.2,
    max_tokens: int = 8192,
    timeout_s: float = 300.0,
    seed: Optional[int] = None,
    task_id: Optional[str] = None,
) -> Completion:
    """One completion. Never raises -- transport failures come back as errors
    so one dead model cannot abort a multi-hour sweep."""
    if model.id.startswith("fixture:"):
        return _fixture_completion(model.id, messages, task_id)

    import warnings

    warnings.filterwarnings("ignore")
    import litellm

    litellm.suppress_debug_info = True

    from scintillate.engines.llm_defaults import completion_kwargs

    kwargs = completion_kwargs(temperature=temperature)
    if seed is not None:
        kwargs["seed"] = seed

    started = time.time()
    try:
        resp = litellm.completion(
            model=model.id,
            messages=messages,
            max_tokens=max_tokens,
            timeout=timeout_s,
            **kwargs,
        )
    except Exception as exc:  # transport, quota, auth, unknown-model
        return Completion(
            text="",
            latency_s=time.time() - started,
            error=f"{type(exc).__name__}: {exc}"[:800],
        )

    latency = time.time() - started
    choice = resp.choices[0] if getattr(resp, "choices", None) else None
    text = ""
    finish = ""
    if choice is not None:
        text = (getattr(choice.message, "content", None) or "") if choice.message else ""
        finish = getattr(choice, "finish_reason", "") or ""

    usage = getattr(resp, "usage", None)
    tin = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
    tout = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0

    if not text.strip():
        return Completion(
            text="",
            input_tokens=tin,
            output_tokens=tout,
            latency_s=latency,
            finish_reason=finish,
            error=f"empty response (finish_reason={finish!r})",
        )

    return Completion(
        text=text,
        input_tokens=tin,
        output_tokens=tout,
        latency_s=latency,
        finish_reason=finish,
    )


def probe_model(model: ModelSpec, timeout_s: float = 60.0) -> Dict[str, Any]:
    """Cheapest possible reachability check for one model id."""
    comp = call_model(
        model,
        [{"role": "user", "content": "Reply with the single word: OK"}],
        # Reasoning models spend hidden tokens before answering; 8 gave
        # finish_reason='length' on gemini-3-5-flash-lite (false FAIL).
        max_tokens=64,
        timeout_s=timeout_s,
    )
    return {
        "id": model.id,
        "tier": model.tier,
        "display": model.display,
        "reachable": comp.ok,
        "latency_s": round(comp.latency_s, 3),
        "reply": comp.text.strip()[:60],
        "error": comp.error,
        "priced": model.usd_per_m_input is not None,
    }


# ---------------------------------------------------------------------------
# Fixture providers (offline)
# ---------------------------------------------------------------------------

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def _fixture_completion(
    model_id: str,
    messages: List[Dict[str, str]],
    task_id: Optional[str] = None,
) -> Completion:
    """Replay a canned response. ``fixture:<name>`` reads ``fixtures/<name>/``.

    Used to exercise the full grading pipeline with zero cost and zero
    variance, so a change in scores after a scintillate edit is unambiguously
    caused by that edit.
    """
    name = model_id.split(":", 1)[1]
    task_id = task_id or _task_id_from_messages(messages)
    path = FIXTURE_DIR / name / f"{task_id}.txt"
    if not path.is_file():
        return Completion(
            text="",
            error=f"no fixture at {path.relative_to(FIXTURE_DIR.parent)}",
        )
    text = path.read_text(encoding="utf-8")
    return Completion(
        text=text,
        input_tokens=len(messages[-1]["content"]) // 4,
        output_tokens=len(text) // 4,
        latency_s=0.0,
        finish_reason="stop",
    )


_TASK_MARKER = "# Your task\n\n"


def _task_id_from_messages(messages: List[Dict[str, str]]) -> str:
    """Fallback fixture lookup when the task id was not passed in.

    Matching on prompt text is inherently ambiguous, so an ambiguous match is
    reported as unknown rather than silently resolved to whichever task is
    declared first -- a misrouted fixture would surface as a bogus model
    failure.
    """
    from .tasks import TASKS

    user = messages[-1].get("content", "")
    body = user.split(_TASK_MARKER, 1)[-1]
    hits = []
    for task in TASKS:
        head = task.prompt.split("\n", 1)[0][:60]
        if head and head in body:
            hits.append(task.id)
    return hits[0] if len(hits) == 1 else "unknown"
