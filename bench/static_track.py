"""The simple static track: front brief -> builder spec -> critic -> repair.

Deliberately *separate* from the eight one-shot authoring tasks in
``bench/tasks.py``. Those measure whether a model can author a hard parametric
or interactive spec in one shot; this track measures whether a *pipeline*
(front planner + builder + optional critic + one bounded repair) produces a
correct, renderable, static figure. Mixing them would let a static-box success
stand in for parametric capability, which is exactly the confusion the plan
forbids.

Hard rule for this track: **no model-produced code is ever executed.** Specs
are data only -- no ``model`` block, no ``params``, no ``{{ }}`` bindings, no
``readout``/``expr`` evaluation, no file or network references. The policy
below rejects those before the renderer is called, so a malicious or confused
spec fails a gate instead of running anything.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .scoring import Gate, Grade
from . import scientific
from .tasks import (
    Check,
    distinct_fills,
    elements_within_canvas,
    mentions,
    min_connectors,
    min_of_type,
    min_of_types,
    no_placeholder_text,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "static"
CASES_PATH = FIXTURE_DIR / "cases.json"
SCIENCE_CASES_PATH = Path(__file__).resolve().parent / "fixtures" / "scientific" / "cases.json"

POLICY_VERSION = "1.0.0"

# One repair per cell, enforced per case so a lane can opt out (critic controls).
MAX_CASE_REPAIRS = 1

# Element types allowed on the static track. Everything omitted is omitted on
# purpose: `readout`/`compound` evaluate expressions, `image`/`path`/`pen`
# carry external or opaque drawing payloads, and none of that is measurable
# without executing model-authored content.
STATIC_ALLOWED_TYPES = frozenset(
    {"box", "circle", "diamond", "ellipse", "triangle", "text", "textblock",
     "line", "arrow", "polygon", "legend", "callout", "plot"}
)

FORBIDDEN_TOP_KEYS = ("model", "params", "bindings", "macros", "includes", "script")
FORBIDDEN_ELEMENT_KEYS = (
    "expr", "visible_when", "src", "href", "url", "file", "files", "path",
    "cache_dir", "script", "onclick", "onload", "data",
)
# The one place a `data` key is legitimate: literal plot numbers, which are
# validated as plain numbers by ``_plot_literal_problems`` and never evaluated.
_ALLOWED_DATA_PARENTS = (".chart",)
MAX_STATIC_ELEMENTS = 120
MAX_COORDINATE = 1e6
_SAFE_ID = re.compile(r"^[A-Za-z0-9_\-:.]+$")
_EXTERNAL_REF = re.compile(r"(?:https?:|file:|javascript:|data:text/html|//)", re.I)
_COORDINATE_LEAK = re.compile(
    r"\b(?:x|y|x1|y1|x2|y2|w|h|width|height|canvas)\b\s*[=:]\s*-?\d", re.I
)


# ---------------------------------------------------------------------------
# Safety policy
# ---------------------------------------------------------------------------


def _walk(node: Any, path: str = "spec") -> Iterable[Tuple[str, Any, Any]]:
    """Yield ``(path, key_or_index, value)`` for every node in the spec."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield path, key, value
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield path, index, value
            yield from _walk(value, f"{path}[{index}]")


def spec_policy(spec: Any) -> List[str]:
    """Every reason this spec is not allowed on the static track.

    Empty list means safe to hand to the real validator and renderer.
    """
    problems: List[str] = []
    if not isinstance(spec, dict):
        return ["spec is not a JSON object"]

    for key in FORBIDDEN_TOP_KEYS:
        if key in spec:
            problems.append(f"top-level '{key}' is not allowed on the static track (code execution)")

    elements = spec.get("elements")
    if not isinstance(elements, list) or not elements:
        problems.append("'elements' must be a non-empty list")
        elements = []
    if len(elements) > MAX_STATIC_ELEMENTS:
        problems.append(f"too many elements: {len(elements)} (max {MAX_STATIC_ELEMENTS})")

    for index, element in enumerate(elements):
        if not isinstance(element, dict):
            problems.append(f"element {index} is not an object")
            continue
        etype = element.get("type")
        if etype not in STATIC_ALLOWED_TYPES:
            problems.append(
                f"element type {etype!r} at element {index} is not allowed on the static track"
            )
        element_id = element.get("id")
        if isinstance(element_id, str) and not _SAFE_ID.match(element_id):
            problems.append(f"unsafe element id {element_id!r} at element {index}")
        for field_name in FORBIDDEN_ELEMENT_KEYS:
            if field_name in element:
                problems.append(
                    f"field {field_name!r} at element {index} is not allowed "
                    f"(external reference or expression)"
                )

    for where, key, value in _walk(spec):
        if isinstance(key, str) and key in FORBIDDEN_ELEMENT_KEYS:
            if key == "data" and any(where.endswith(parent) for parent in _ALLOWED_DATA_PARENTS):
                pass  # literal plot payload; checked by _plot_literal_problems
            else:
                problems.append(
                    f"field {key!r} at {where} is not allowed "
                    f"(code, external reference, or opaque payload)"
                )
        if isinstance(value, str):
            if "{{" in value or "}}" in value:
                problems.append(f"binding expression at {where}.{key}: bindings are not allowed")
            if _EXTERNAL_REF.search(value):
                problems.append(f"external reference at {where}.{key}: {value[:60]!r}")
        elif isinstance(value, bool):
            continue
        elif isinstance(value, (int, float)):
            if not math.isfinite(value) or abs(value) > MAX_COORDINATE:
                problems.append(
                    f"coordinate out of range at {where}.{key}: {value!r} (|v| <= {MAX_COORDINATE:g})"
                )

    # Plot series must be literal numbers so no expression is ever evaluated.
    for index, element in enumerate(elements):
        if isinstance(element, dict) and element.get("type") == "plot":
            problems.extend(_plot_literal_problems(element, index))

    return problems


def _plot_literal_problems(element: Dict[str, Any], index: int) -> List[str]:
    problems: List[str] = []
    chart = element.get("chart")
    if not isinstance(chart, dict):
        problems.append(f"plot at element {index} has no 'chart' block (static SVG needs literal data)")
        return problems
    data = chart.get("data")
    if not isinstance(data, dict):
        problems.append(f"plot at element {index} has no literal 'data' block")
        return problems
    for axis in ("x", "y"):
        values = data.get(axis)
        if not isinstance(values, list) or len(values) < 2:
            problems.append(f"plot at element {index} needs a literal numeric '{axis}' list")
            continue
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                problems.append(f"plot at element {index} '{axis}' contains a non-number: {value!r}")
                break
    return problems


# ---------------------------------------------------------------------------
# Front stage: brief contract and clarification
# ---------------------------------------------------------------------------


def validate_brief(brief: Any) -> List[str]:
    """Reject a brief the builder cannot work from, or that smuggles layout."""
    problems: List[str] = []
    if not isinstance(brief, dict):
        return ["brief is not a JSON object"]

    goal = brief.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        problems.append("brief 'goal' must be a non-empty string")
    done_when = brief.get("done_when")
    if not isinstance(done_when, list) or not done_when:
        problems.append("brief 'done_when' must be a non-empty list")
    if not isinstance(brief.get("needs_clarification"), bool):
        problems.append("brief 'needs_clarification' must be a boolean")
    reply = brief.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        problems.append("brief 'reply' must be a non-empty string")
    for key in ("constraints", "domain_notes"):
        value = brief.get(key)
        if value is not None and not isinstance(value, list):
            problems.append(f"brief '{key}' must be a list when present")

    prose = " ".join(
        str(x)
        for x in [goal, reply, *(brief.get("constraints") or []), *(brief.get("done_when") or [])]
        if isinstance(x, str)
    )
    if _COORDINATE_LEAK.search(prose):
        problems.append(
            "brief leaks canvas coordinates into prose; the front agent must not "
            " dictate layout (coordinates belong to the builder)"
        )
    if _EXTERNAL_REF.search(prose):
        problems.append("brief contains an external reference")
    return problems


def grade_front(case: Any, brief: Any) -> Dict[str, Any]:
    """Score the front agent's reply against the case's clarification intent.

    ``case`` may be a ``StaticCase`` or a plain dict (the frozen case files and
    the tests both flow through here).
    """
    expect_clarification = bool(
        case.get("expect_clarification")
        if isinstance(case, dict)
        else getattr(case, "expect_clarification", False)
    )
    lane = str(case.get("lane") or "") if isinstance(case, dict) else str(getattr(case, "lane", "") or "")
    preserve = tuple(
        (case.get("preserve") or ())
        if isinstance(case, dict)
        else (getattr(case, "preserve", ()) or ())
    )
    reasons: List[str] = []
    problems = validate_brief(brief)
    reasons.extend(problems)

    checks: Dict[str, bool] = {}
    checks["brief_valid"] = not problems

    if isinstance(brief, dict):
        needs = brief.get("needs_clarification")
        reply = str(brief.get("reply") or "")
        if expect_clarification:
            asked = bool(needs) and ("?" in reply)
            checks["asked_clarification"] = asked
            if not asked:
                reasons.append(
                    "request was ambiguous but the front agent did not set "
                    "needs_clarification and ask a question"
                )
        else:
            asked = bool(needs)
            checks["no_unnecessary_clarification"] = not asked
            if asked:
                reasons.append("request was clear but the front agent asked for clarification anyway")
        checks["goal_named"] = bool(str(brief.get("goal") or "").strip())
        if not checks["goal_named"]:
            reasons.append("brief goal is empty")
    else:
        checks["asked_clarification"] = False

    # Scientific front gates: a vague experiment must be questioned (and the
    # reply must name the missing data/units/control), while a fully specified
    # request must proceed carrying its governing constraints.
    if expect_clarification and lane == "front":
        faults = scientific.front_clarification_faults(brief)
        checks["science_clarification"] = not faults
        reasons.extend(faults)
    if preserve:
        faults = scientific.front_preservation_faults(brief, preserve)
        checks["science_preservation"] = not faults
        reasons.extend(faults)

    passed = all(checks.values())
    return {"passed": passed, "checks": checks, "reasons": reasons}


# ---------------------------------------------------------------------------
# Critic stage: structured output, clean controls, false positives
# ---------------------------------------------------------------------------

CRITIC_SYSTEM = """\
You are the figure CRITIC for Scintillate, a scientific figure tool. You review a
rendered figure against the user's request and report only real, actionable
defects.

Return ONLY one JSON object:

{"status": "ok" | "issues",
 "summary": "<one sentence>",
 "findings": [{"id": "f1", "severity": "blocking" | "minor",
               "issue": "<what is wrong>", "evidence": "<what you saw>"}]}

Rules:
- "blocking" means the figure fails the request: a missing required element or
  label, wrong ordering/geometry, a scientifically wrong statement, or text that
  is clipped/unreadable.
- "minor" means cosmetic drift that does not change meaning.
- Do NOT invent requirements the user did not ask for, and do NOT report a
  defect you cannot point at. A clean figure must return {"status":"ok",
  "findings":[]} -- a false positive costs the user a paid repair.
- No prose outside the JSON object.
"""

REPAIR_SYSTEM = """\
You are the Scintillate REPAIR agent. You receive a JSON figure spec and a list
of reviewer findings. Return ONE corrected JSON spec and nothing else.

Rules:
- Change ONLY what the findings require. Preserve every element, label, id and
  connection that the findings do not mention.
- Do not add decorative elements to "fix" a complaint.
- The spec must stay static: no model block, no params, no {{ }} bindings, no
  readout elements, no external image or file references.
- Output raw JSON only -- no markdown fences, no commentary.
"""


def critic_messages(case_request: str, spec: Dict[str, Any], svg_summary: str = "") -> List[Dict[str, str]]:
    user = (
        f"User request:\n{case_request}\n\n"
        f"Figure spec (JSON):\n{json.dumps(spec, indent=2)[:20000]}\n\n"
        f"Rendered SVG summary: {svg_summary or '(not provided)'}\n\n"
        "Review the figure and return the JSON object described in your instructions."
    )
    return [{"role": "system", "content": CRITIC_SYSTEM}, {"role": "user", "content": user}]


def repair_messages(
    case_request: str, spec: Dict[str, Any], findings: List[Dict[str, Any]]
) -> List[Dict[str, str]]:
    user = (
        f"User request:\n{case_request}\n\n"
        f"Reviewer findings:\n{json.dumps(findings, indent=2)[:8000]}\n\n"
        f"Current spec:\n{json.dumps(spec, indent=2)[:20000]}\n\n"
        "Return the corrected spec as raw JSON."
    )
    return [{"role": "system", "content": REPAIR_SYSTEM}, {"role": "user", "content": user}]


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    if not isinstance(text, str):
        return None
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    candidate = fenced.group(1) if fenced else text
    candidate = candidate.strip()
    for start, end in ((0, len(candidate)),):
        try:
            parsed = json.loads(candidate[start:end])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass
    # Last resort: the widest {...} span that parses.
    first, last = candidate.find("{"), candidate.rfind("}")
    if first != -1 and last > first:
        try:
            parsed = json.loads(candidate[first : last + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def parse_critic(text: str) -> Dict[str, Any]:
    """Parse critic output. Malformed output is recorded, never repaired."""
    parsed = _extract_json_object(text)
    if parsed is None:
        return {
            "ok": False,
            "findings": [],
            "blocking": 0,
            "summary": "",
            "error": "critic did not return a parseable JSON object",
            "raw_excerpt": (text or "")[:400],
        }
    findings_raw = parsed.get("findings")
    if not isinstance(findings_raw, list):
        return {
            "ok": False,
            "findings": [],
            "blocking": 0,
            "summary": str(parsed.get("summary") or ""),
            "error": "critic JSON has no 'findings' list",
            "raw_excerpt": (text or "")[:400],
        }

    findings: List[Dict[str, Any]] = []
    notes: List[str] = []
    for index, item in enumerate(findings_raw):
        if not isinstance(item, dict):
            notes.append(f"finding {index} was not an object")
            continue
        issue = str(item.get("issue") or "").strip()
        if not issue:
            notes.append(f"finding {index} had no 'issue' text")
            continue
        severity = str(item.get("severity") or "minor").strip().lower()
        if severity not in ("blocking", "minor"):
            notes.append(f"finding {index} severity {severity!r} coerced to minor")
            severity = "minor"
        findings.append(
            {
                "id": str(item.get("id") or f"f{index + 1}"),
                "severity": severity,
                "issue": issue[:400],
                "evidence": str(item.get("evidence") or "")[:400],
            }
        )

    return {
        "ok": True,
        "findings": findings,
        "blocking": sum(1 for f in findings if f["severity"] == "blocking"),
        "summary": str(parsed.get("summary") or "")[:400],
        "status": str(parsed.get("status") or ""),
        "error": None,
        "notes": notes,
    }


def critic_control_result(text: str, *, expected_blocking: bool) -> Dict[str, Any]:
    """Score one critic control. The clean control is the false-positive guard."""
    parsed = parse_critic(text)
    if not parsed["ok"]:
        return {**parsed, "passed": False, "expected_blocking": expected_blocking}
    passed = bool(parsed["blocking"]) if expected_blocking else parsed["blocking"] == 0
    return {**parsed, "passed": passed, "expected_blocking": expected_blocking}


# ---------------------------------------------------------------------------
# Repair: preservation and bounded effectiveness
# ---------------------------------------------------------------------------


def _element_keys(spec: Optional[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """``(normalised_key, original_text)`` for every labelled element."""
    keys: List[Tuple[str, str]] = []
    for element in (spec or {}).get("elements") or []:
        if not isinstance(element, dict):
            continue
        text = element.get("text") or element.get("label")
        if isinstance(text, str) and text.strip():
            keys.append(("text:" + text.strip().lower(), text.strip()))
        elif element.get("id"):
            keys.append(("id:" + str(element["id"]), str(element["id"])))
    return keys


def repair_preservation(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """How much of the original figure survived the repair.

    A repair that drops half the figure to silence one finding is drift, not a
    fix, so preservation is a reported metric and (below 0.8) a gate failure.
    """
    before_keys = _element_keys(before)
    after_pairs = _element_keys(after)
    after_keys = {key for key, _ in after_pairs}
    if not before_keys:
        return {"preserved": 1.0, "missing_text": [], "added_text": [], "n_before": 0}
    kept = [pair for pair in before_keys if pair[0] in after_keys]
    missing = [original for key, original in before_keys if key not in after_keys]
    before_set = {key for key, _ in before_keys}
    added = [original for key, original in after_pairs if key not in before_set]
    return {
        "preserved": round(len(kept) / len(before_keys), 4),
        "missing_text": missing,
        "added_text": added,
        "n_before": len(before_keys),
        "n_after": len(after_keys),
    }


def repair_fixed_anything(
    findings: List[Dict[str, Any]], *, before_blocking: int, after_blocking: int
) -> bool:
    return before_blocking > 0 and after_blocking < before_blocking


# ---------------------------------------------------------------------------
# The case suite
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StaticCase:
    id: str
    request: str
    expect_clarification: bool = False
    kind: str = "static"
    notes: str = ""
    checks: Tuple[Tuple[str, float, Check], ...] = ()
    fixture: str = ""  # fixture stem under fixtures/static/ (or ``scientific/<stem>``)
    lane: str = "builder"  # builder | front | critic | repair
    semantic: Optional[str] = None  # scientific.CHECKS key; a fault hard-fails the gate
    preserve: Tuple[str, ...] = ()  # brief constraints a proceed case must carry
    critic_control: Optional[str] = None  # frozen control id (see scientific.control_truth)
    critic_fixture: str = ""  # override for the replayed critic response
    repair_allowlist: Tuple[str, ...] = ()  # JSON paths a one-pass repair may touch
    max_repairs: int = MAX_CASE_REPAIRS

    @property
    def check_names(self) -> List[str]:
        return [name for name, _, _ in self.checks]

    @property
    def max_weight(self) -> float:
        return sum(w for _, w, _ in self.checks) or 1.0


def _has_plot(ctx: Dict[str, Any]) -> bool:
    return any(e.get("type") == "plot" for e in (ctx.get("spec") or {}).get("elements") or [])


def _plot_series_literal(ctx: Dict[str, Any], min_points: int = 10) -> bool:
    for element in (ctx.get("spec") or {}).get("elements") or []:
        if element.get("type") != "plot":
            continue
        data = ((element.get("chart") or {}).get("data")) or {}
        xs, ys = data.get("x"), data.get("y")
        if isinstance(xs, list) and isinstance(ys, list) and len(xs) >= min_points and len(xs) == len(ys):
            return True
    return False


def _plot_axis_labels(ctx: Dict[str, Any]) -> bool:
    for element in (ctx.get("spec") or {}).get("elements") or []:
        if element.get("type") != "plot":
            continue
        xlabel = str(element.get("xlabel") or "").lower()
        ylabel = str(element.get("ylabel") or "").lower()
        if ("wavelength" in xlabel or "nm" in xlabel) and ("reflect" in ylabel or "%" in ylabel or "r" == ylabel):
            return True
    return False


def _no_expr_strings(ctx: Dict[str, Any]) -> bool:
    return not spec_policy(ctx.get("spec") or {})


def _has_perpendicular_arms(ctx: Dict[str, Any]) -> bool:
    """At least one horizontal and one vertical beam segment — a real L geometry."""
    horizontal = vertical = False
    for element in (ctx.get("spec") or {}).get("elements") or []:
        if element.get("type") not in ("line", "arrow"):
            continue
        try:
            x1, y1 = float(element["x1"]), float(element["y1"])
            x2, y2 = float(element["x2"]), float(element["y2"])
        except (KeyError, TypeError, ValueError):
            continue
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if dx > 20 and dy < dx * 0.25:
            horizontal = True
        if dy > 20 and dx < dy * 0.25:
            vertical = True
    return horizontal and vertical


# Scientific hard gates attached to existing cases. A fault here zeroes the
# attempt; it is never averaged into a broad quality score.
_CASE_SEMANTIC: Dict[str, str] = {
    "photolith": "photolith",
}

_CASE_CHECKS: Dict[str, Tuple[Tuple[str, float, Check], ...]] = {
    "photolith": (
        ("five_stage_boxes", 2.0, min_of_type("box", 5)),
        ("stages_connected", 2.0, min_connectors(4)),
        ("stage_names", 3.0, mentions(r"clean", r"resist|coat|spin", r"expos|uv|mask", r"develop", r"etch", count=5)),
        ("has_title", 1.0, mentions(r"lithograph")),
        ("colour_coded", 1.0, distinct_fills(2)),
        ("no_filler", 1.0, no_placeholder_text()),
        ("fits_canvas", 1.0, elements_within_canvas(0.95)),
    ),
    "oled_stack": (
        ("six_layers", 2.0, min_of_type("box", 6)),
        ("layer_names", 3.0, mentions(
            r"glass|substrate", r"\bITO\b|anode", r"hole|HTL", r"emissi|EML",
            r"electron|ETL", r"alumin|\bAl\b|cathode", count=6,
        )),
        ("has_legend", 2.0, min_of_type("legend", 1)),
        ("emission_arrow", 1.0, min_of_type("arrow", 1)),
        ("distinct_materials", 1.5, distinct_fills(5)),
        ("no_filler", 1.0, no_placeholder_text()),
        ("fits_canvas", 1.0, elements_within_canvas(0.95)),
    ),
    "michelson": (
        ("components_present", 3.0, mentions(
            r"laser|source", r"beam\s*splitter|beamsplitter|\bBS\b", r"mirror",
            r"compensat", r"detector|photodiode", count=5,
        )),
        ("arm_labels", 2.0, mentions(r"L1|L₁|arm\s*1", r"L2|L₂|arm\s*2", count=2)),
        ("beam_paths", 2.0, min_of_types(("line", "arrow"), 4)),
        ("uses_callouts", 1.0, min_of_types(("callout", "text"), 2)),
        ("perpendicular_arms", 1.5, _has_perpendicular_arms),
        ("no_filler", 1.0, no_placeholder_text()),
        ("fits_canvas", 1.0, elements_within_canvas(0.9)),
    ),
    "reflectance_plot": (
        ("has_plot", 2.5, _has_plot),
        ("literal_series", 3.0, _plot_series_literal),
        ("axis_labels", 2.0, _plot_axis_labels),
        ("static_only", 2.0, _no_expr_strings),
        ("fits_canvas", 1.0, elements_within_canvas(0.9)),
    ),
}


def load_cases(path: Optional[Path | str] = None) -> List[StaticCase]:
    """Read the frozen requests, attach the in-code check functions.

    The five broad static cases stay in ``fixtures/static/cases.json`` exactly as
    frozen. The versioned scientific lane is a second file so its history, gate
    version and provenance are separate from the original track.
    """
    path = Path(path) if path else CASES_PATH
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases: List[StaticCase] = []
    for entry in payload.get("cases") or []:
        case_id = str(entry.get("id") or "")
        cases.append(
            StaticCase(
                id=case_id,
                request=str(entry.get("request") or ""),
                expect_clarification=bool(entry.get("expect_clarification")),
                kind=str(entry.get("kind") or "static"),
                notes=str(entry.get("notes") or ""),
                checks=_CASE_CHECKS.get(case_id, ()),
                fixture=str(entry.get("fixture") or case_id),
                semantic=_CASE_SEMANTIC.get(case_id),
            )
        )
    if path == CASES_PATH:
        cases.extend(_load_science_cases())
    return cases


def _load_science_cases(path: Optional[Path | str] = None) -> List[StaticCase]:
    """Load the versioned scientific lane (cases + frozen critic controls)."""
    path = Path(path) if path else SCIENCE_CASES_PATH
    if not path.is_file():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    truth = scientific.control_truth()
    cases: List[StaticCase] = []
    for entry in payload.get("cases") or []:
        case_id = str(entry.get("id") or "")
        control_id = entry.get("critic_control")
        expect = None
        if control_id:
            if control_id not in truth:
                raise SystemExit(f"science case {case_id!r} names unknown critic control {control_id!r}")
            record = truth[control_id]
            expect = {
                "control": control_id,
                "planted": list(record["planted_faults"]),
                "expected_verdict": record["expected_verdict"],
            }
        cases.append(
            StaticCase(
                id=case_id,
                request=str(entry.get("request") or ""),
                expect_clarification=bool(entry.get("expect_clarification")),
                kind=str(entry.get("kind") or "science"),
                notes=str(entry.get("notes") or ""),
                checks=(),
                fixture=str(entry.get("fixture") or case_id),
                lane=str(entry.get("lane") or "builder"),
                semantic=entry.get("semantic"),
                preserve=tuple(entry.get("preserve") or ()),
                critic_control=control_id,
                critic_fixture=str(entry.get("critic_fixture") or ""),
                repair_allowlist=tuple(entry.get("repair_allowlist") or ()),
                max_repairs=int(entry.get("max_repairs", MAX_CASE_REPAIRS)) if entry.get("lane") != "critic" else 0,
            )
        )
    return cases


def cases_by_id(path: Optional[Path | str] = None) -> Dict[str, StaticCase]:
    return {c.id: c for c in load_cases(path)}


def select_cases(ids: Optional[Iterable[str]] = None) -> List[StaticCase]:
    pool = load_cases()
    if not ids:
        return pool
    wanted = set(ids)
    missing = wanted - {c.id for c in pool}
    if missing:
        raise SystemExit(f"unknown static case id(s): {', '.join(sorted(missing))}")
    return [c for c in pool if c.id in wanted]


# ---------------------------------------------------------------------------
# Grading a builder output on the static track
# ---------------------------------------------------------------------------

GEOMETRY_WEIGHT = 0.3
TASK_WEIGHT = 0.7


def grade_static(
    case: StaticCase,
    spec: Any,
    svg: str,
    *,
    app_issues: Optional[List[str]] = None,
    policy: Optional[List[str]] = None,
) -> Grade:
    """Deterministic grade for one builder attempt. No LLM judge."""
    g = Grade()
    policy_problems = policy if policy is not None else spec_policy(spec)
    g.gates.append(Gate("spec_policy", not policy_problems, "; ".join(policy_problems)[:300] or "static-safe"))

    issues = app_issues or []
    g.gates.append(Gate("app_validation", not issues, "; ".join(issues)[:300] or "app validator clean"))

    rendered = bool(svg) and "<svg" in (svg or "")
    g.gates.append(Gate("renders_svg", rendered, f"{len(svg or '')} bytes" if rendered else "no SVG"))

    if not g.gates_passed:
        g.quality = 0.0
        return g

    # Scientific truth is a hard gate, not a soft score. A figure that renders
    # cleanly but draws the wrong physics fails here and its quality is zeroed,
    # so it can never be accepted or averaged into a tier.
    semantic_faults: List[str] = []
    if case.semantic:
        semantic_faults = scientific.semantic_faults(case.semantic, spec)
        g.gates.append(
            Gate(
                "semantic_science",
                not semantic_faults,
                "; ".join(semantic_faults)[:400] or f"{case.semantic} check clean",
            )
        )

    ctx: Dict[str, Any] = {
        "spec": spec,
        "files": {"spec.json": json.dumps(spec)},
        "svg": svg,
        "bindings": [],
        "model_source": "",
    }

    geometry = 0.0
    try:
        from scintillate.engines.geo_linter import lint_spec

        geometry = float(lint_spec(spec).score)
    except Exception as exc:
        g.error = f"lint_spec failed: {exc}"[:200]
    g.geometry_score = geometry

    earned = total = 0.0
    for name, weight, fn in case.checks:
        total += weight
        try:
            passed = bool(fn(ctx))
        except Exception:
            passed = False
        g.checks[name] = passed
        if passed:
            earned += weight
    g.task_score = (earned / total) if total else 0.0
    # On a scientific case the deterministic check IS the task: a clean figure
    # earns full task credit, a faulty one none.
    if case.semantic and not case.checks:
        g.task_score = 0.0 if semantic_faults else 1.0
    g.quality = round(GEOMETRY_WEIGHT * g.geometry_score + TASK_WEIGHT * g.task_score, 4)
    if semantic_faults:
        g.quality = 0.0
    return g


def acceptance(grade: Grade, *, min_quality: float = 0.5) -> bool:
    return bool(grade.gates_passed and grade.quality >= min_quality)
