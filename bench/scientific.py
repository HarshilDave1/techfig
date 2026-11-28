"""Versioned deterministic scientific gates for the pipeline track.

Provenance
----------
The four fault functions below are carried over from the reviewed artifact
``scientific_checks.py`` (task t_c29535fb, sha256
d567359d6bd1f589fdaba0df825cb5b06bb25bbddb824f79566f2653f05e7504). The
byte-for-byte reviewed copy lives at ``fixtures/scientific/source/`` and is
verified by sha256 in :func:`verify_provenance` and in the integration tests.

The only adaptation is structural: the reviewed module imported ``web.api.main``
at import time and read two files from the cleaned scientist workspace. This
module keeps the *checks* and drops both, so nothing here can reach the app
through an import side effect and no gate depends on the source workspace
existing. The real validator and renderer are called by the pipeline, not here.

All content is public/synthetic. No network, no inference, no model judge: a
model critic can be scored, but it can never establish scientific truth or
private-tier eligibility.

Versioning
----------
``SCIENCE_GATE_VERSION`` covers everything that changes a scientific verdict:

* 1.0.0  the four reviewed fixture checks (reflection, heat, detector, splitter)
* 1.1.0  front-stage clarification / preservation contract
* 1.2.0  critic controls scored by fault recall and false allegations
* 1.3.0  repair minimality (allowlist + semantic drift)
* 2.0.0  photolith step classification is a hard gate (spin-coat is not optical)
* 2.1.0  reflection/heat roles are resolved from the drawing (compatible ids,
         primitives, visible labels) instead of exact unexplained ids;
         detector/splitter count *boxes* and ignore annotation text; a gate
         that crashes is a harness fault, never a model verdict.

A campaign records this version, so a run scored under different gates is
visibly incomparable rather than silently pooled.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .scoring import Gate, Grade

SCIENCE_GATE_VERSION = "2.1.0"
FIXTURE_SET_VERSION = "1.0.0"


class GateHarnessFault(RuntimeError):
    """The scorer itself broke.

    A gate that raises is evidence about the harness, never about the model:
    scoring it as a model failure would silently libel a builder and drag every
    tier down. Callers must treat this as a terminal, durable harness fault.
    """


DIR = Path(__file__).resolve().parent / "fixtures" / "scientific"
SOURCE_DIR = DIR / "source"
CONTROLS_DIR = DIR / "controls"


# ---------------------------------------------------------------------------
# Reviewed fixture checks (carried over; see module docstring for provenance)
# ---------------------------------------------------------------------------


def elements(spec: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """Element dicts of a spec, or ``None`` when the shape is not a spec.

    A non-list ``elements`` value is a malformed model output: the checks turn
    that into a fault string instead of letting a TypeError escape as if the
    gate itself were broken.
    """
    raw = spec.get("elements")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    return [e for e in raw if isinstance(e, dict)]


def connections(spec: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    raw = spec.get("connections")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    return [c for c in raw if isinstance(c, dict)]


def by_id(spec: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        e["id"]: e
        for e in spec.get("elements", [])
        if isinstance(e, dict) and isinstance(e.get("id"), str)
    }


def edges(spec: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    return [
        (str(c.get("from", "")), str(c.get("to", "")), str(c.get("label", "")))
        for c in spec.get("connections", [])
        if isinstance(c, dict)
    ]


def vec(e: Dict[str, Any]) -> Tuple[float, float]:
    return float(e["x2"]) - float(e["x1"]), float(e["y2"]) - float(e["y1"])


def dot(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1]


def cross(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return a[0] * b[1] - a[1] * b[0]


def angle_abs(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    na, nb = math.hypot(*a), math.hypot(*b)
    if na == 0 or nb == 0:
        return math.inf
    return math.acos(max(-1.0, min(1.0, abs(dot(a, b)) / (na * nb))))


# ---------------------------------------------------------------------------
# Role resolution
#
# The reviewed checks keyed every element by its exact id. A model that draws
# the requested physics with different (or decorated) ids therefore failed the
# figure for a naming convention the user never asked for. Roles are resolved
# from the drawing instead: a *compatible* id first (``mirror``,
# ``renamed_mirror``), then the primitives themselves (which line the rays stay
# on one side of; which arrow head/tail meets the incidence point), then the
# visible labels. The geometry checks below are unchanged and still decide the
# verdict, so anti-id-gaming is preserved: relabelling a wrong drawing cannot
# make it pass, and drawing the right physics with other ids no longer fails.
# ---------------------------------------------------------------------------

_ROLE_ORDER = ("mirror", "normal", "incident", "reflected", "theta_i", "theta_r")

_THETA_LABEL = {
    "theta_i": re.compile(r"theta[_\s\-]*i\b|θ\s*_?\s*i\b", re.I),
    "theta_r": re.compile(r"theta[_\s\-]*r\b|θ\s*_?\s*r\b", re.I),
}

_MIRROR_LABEL = re.compile(r"\bmirror\b", re.I)
_NORMAL_LABEL = re.compile(r"\bnormal\b", re.I)


def _normalised_id(element: Dict[str, Any]) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(element.get("id") or "").lower()).strip("_")


def _id_names_role(element: Dict[str, Any], role: str) -> bool:
    """A *compatible* id: the role itself or a decorated form of it.

    ``renamed_incident`` and ``my-incident`` are compatible; ``incident_note``
    is not, so a label can never stand in for the primitive it labels.
    """
    ident = _normalised_id(element)
    if not ident:
        return False
    return ident == role or ident.endswith("_" + role)


def _endpoints(element: Dict[str, Any]) -> Optional[Tuple[Tuple[float, float], Tuple[float, float]]]:
    try:
        pts = (
            (float(element["x1"]), float(element["y1"])),
            (float(element["x2"]), float(element["y2"])),
        )
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for point in pts for v in point):
        return None
    return pts


def _close(a: Tuple[float, float], b: Tuple[float, float], tol: float = 1e-9) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def _side(a: Tuple[float, float], b: Tuple[float, float], p: Tuple[float, float]) -> float:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _on_line(
    a: Tuple[float, float], b: Tuple[float, float], p: Tuple[float, float]
) -> bool:
    dx, dy = b[0] - a[0], b[1] - a[1]
    return abs(dx * (p[1] - a[1]) - dy * (p[0] - a[0])) <= 1e-8 * max(1.0, math.hypot(dx, dy))


def _intersection(
    first: Tuple[Tuple[float, float], Tuple[float, float]],
    second: Tuple[Tuple[float, float], Tuple[float, float]],
) -> Optional[Tuple[float, float]]:
    (a1, b1), (a2, b2) = first, second
    d1 = (b1[0] - a1[0], b1[1] - a1[1])
    d2 = (b2[0] - a2[0], b2[1] - a2[1])
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < 1e-12:
        return None
    t = ((a2[0] - a1[0]) * d2[1] - (a2[1] - a1[1]) * d2[0]) / den
    return (a1[0] + t * d1[0], a1[1] + t * d1[1])


def _labelled_by(
    candidates: Sequence[Dict[str, Any]],
    texts: Sequence[Dict[str, Any]],
    geom: Dict[int, Tuple[Tuple[float, float], Tuple[float, float]]],
    pattern: "re.Pattern[str]",
    radius: float = 260.0,
) -> Optional[Dict[str, Any]]:
    """The candidate whose midpoint sits closest to a matching label, if any."""
    hits = []
    for text in texts:
        try:
            pos = (float(text["x"]), float(text["y"]))
        except (KeyError, TypeError, ValueError):
            continue
        if not pattern.search(str(text.get("text") or "")):
            continue
        for element in candidates:
            a, b = geom[id(element)]
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            distance = math.hypot(pos[0] - mid[0], pos[1] - mid[1])
            if distance <= radius:
                hits.append((distance, element))
    if not hits:
        return None
    hits.sort(key=lambda pair: pair[0])
    return hits[0][1]


def reflection_faults(spec: Dict[str, Any]) -> List[str]:
    """Score the optics of the requested plane-mirror reflection.

    Endpoint direction, perpendicularity, half-space and 45-degree ray geometry
    are checked exactly as reviewed. Only *role resolution* changed.
    """
    items = elements(spec)
    if items is None:
        return ["spec elements are not a list"]
    if connections(spec) is None:
        return ["spec connections are not a list"]

    lines = [e for e in items if e.get("type") == "line"]
    arrows = [e for e in items if e.get("type") == "arrow"]
    texts = [e for e in items if e.get("type") == "text"]

    geom: Dict[int, Tuple[Tuple[float, float], Tuple[float, float]]] = {}
    for element in lines + arrows:
        pts = _endpoints(element)
        if pts is None:
            return ["ray/mirror coordinates are incomplete or nonnumeric"]
        geom[id(element)] = pts

    if len(lines) > 2:
        return [f"reflection figure has {len(lines)} lines; exactly one mirror and one normal are expected"]
    if len(arrows) > 2:
        return [
            f"reflection figure has {len(arrows)} arrows; exactly one incident and one reflected ray "
            "are expected (no transmission ray)"
        ]

    roles: Dict[str, Dict[str, Any]] = {}
    for element in lines:
        for role in ("mirror", "normal"):
            if role not in roles and _id_names_role(element, role):
                roles[role] = element
    for element in arrows:
        for role in ("incident", "reflected"):
            if role not in roles and _id_names_role(element, role):
                roles[role] = element
    for role in ("theta_i", "theta_r"):
        for element in texts:
            if _id_names_role(element, role) or _THETA_LABEL[role].search(
                str(element.get("text") or "")
            ):
                roles[role] = element
                break

    # The incidence point: where the two rays meet. With a reversed pair the
    # arrows still share it head-to-tail from the other end.
    p: Optional[Tuple[float, float]] = None
    if "incident" in roles and "reflected" in roles:
        p = geom[id(roles["incident"])][1]
    elif len(arrows) == 2:
        first, second = geom[id(arrows[0])], geom[id(arrows[1])]
        shared: List[Tuple[float, float]] = []
        for point in first:
            if any(_close(point, other) for other in second) and not any(
                _close(point, seen) for seen in shared
            ):
                shared.append(point)
        if len(shared) == 1:
            p = shared[0]
    if p is None and len(lines) == 2:
        p = _intersection(geom[id(lines[0])], geom[id(lines[1])])
    if p is None and len(arrows) == 1 and len(lines) == 1:
        for point in geom[id(arrows[0])]:
            if _on_line(*geom[id(lines[0])], point):
                p = point
                break

    # Rays: a tail at the incidence point is the reflected ray leaving it, a
    # head is the incident ray arriving at it. Document order is the last
    # resort so the verdict never depends on dict ordering.
    def _unclaimed_arrows() -> List[Dict[str, Any]]:
        return [
            e
            for e in arrows
            if e is not roles.get("incident") and e is not roles.get("reflected")
        ]

    if "reflected" not in roles:
        for element in _unclaimed_arrows():
            if p is not None and _close(geom[id(element)][0], p):
                roles["reflected"] = element
                break
    if "incident" not in roles:
        for element in _unclaimed_arrows():
            if p is not None and _close(geom[id(element)][1], p):
                roles["incident"] = element
                break
    remaining = _unclaimed_arrows()
    for role in ("incident", "reflected"):
        if role not in roles and remaining:
            roles[role] = remaining.pop(0)

    # Lines: the mirror is the line both ray outer endpoints stay on one side
    # of; the normal is the other line through the incidence point.
    unclaimed_lines = [
        e for e in lines if e is not roles.get("mirror") and e is not roles.get("normal")
    ]
    if len(unclaimed_lines) == 2 and p is not None and len(arrows) == 2:
        outer = []
        for element in arrows:
            pts = geom[id(element)]
            outer.append(pts[0] if _close(pts[1], p) else pts[1])
        qualifying = []
        for element in unclaimed_lines:
            a, b = geom[id(element)]
            if not _on_line(a, b, p):
                continue
            s1, s2 = _side(a, b, outer[0]), _side(a, b, outer[1])
            if s1 * s2 > 0:
                qualifying.append(element)
        if len(qualifying) == 1:
            roles["mirror"] = qualifying[0]
            unclaimed_lines = [e for e in unclaimed_lines if e is not qualifying[0]]
    if unclaimed_lines and ("mirror" not in roles or "normal" not in roles):
        mirror_hint = _labelled_by(unclaimed_lines, texts, geom, _MIRROR_LABEL)
        if mirror_hint is not None and "mirror" not in roles:
            roles["mirror"] = mirror_hint
            unclaimed_lines = [e for e in unclaimed_lines if e is not mirror_hint]
        normal_hint = _labelled_by(unclaimed_lines, texts, geom, _NORMAL_LABEL)
        if normal_hint is not None and "normal" not in roles:
            roles["normal"] = normal_hint
            unclaimed_lines = [e for e in unclaimed_lines if e is not normal_hint]
    for role in ("mirror", "normal"):
        if role not in roles and unclaimed_lines:
            roles[role] = unclaimed_lines.pop(0)

    out: List[str] = [
        f"missing required element: {role}"
        for role in sorted(r for r in _ROLE_ORDER if r not in roles)
    ]

    if {"mirror", "incident", "reflected"} <= set(roles):
        mirror, incident, reflected = (
            roles["mirror"],
            roles["incident"],
            roles["reflected"],
        )
        normal = roles.get("normal")
        mv = vec(mirror)
        nv = vec(normal) if normal is not None else None
        ip = geom[id(incident)][1]
        direction_bad = not _close(ip, geom[id(reflected)][0])
        if direction_bad:
            out.append("incident arrow is reversed: head is not the shared incidence point")
            out.append("reflected arrow is reversed: tail is not the shared incidence point")
            # Recover the intended shared point when both arrows have been
            # reversed in the planted control. Direction faults are already
            # counted, so dependent half-space/angle symptoms are not
            # double-counted.
            if _close(geom[id(incident)][0], geom[id(reflected)][1]):
                p = geom[id(incident)][0]
        if p is None:
            p = ip
        if abs(cross(mv, (p[0] - float(mirror["x1"]), p[1] - float(mirror["y1"])))) > 1e-8:
            out.append("incidence point is not on mirror")
        if normal is not None and nv is not None:
            if abs(cross(nv, (p[0] - float(normal["x1"]), p[1] - float(normal["y1"])))) > 1e-8:
                out.append("normal does not pass through incidence point")
            if abs(dot(mv, nv)) > 1e-8 * max(1.0, math.hypot(*mv) * math.hypot(*nv)):
                out.append("normal is not perpendicular to mirror")
        incoming_toward = (p[0] - float(incident["x1"]), p[1] - float(incident["y1"]))
        outgoing = (float(reflected["x2"]) - p[0], float(reflected["y2"]) - p[1])
        if not direction_bad:
            # Both ray outer endpoints must lie in the same open mirror half-plane.
            side_i = cross(mv, (float(incident["x1"]) - p[0], float(incident["y1"]) - p[1]))
            side_r = cross(mv, (float(reflected["x2"]) - p[0], float(reflected["y2"]) - p[1]))
            if side_i == 0 or side_r == 0 or side_i * side_r <= 0:
                out.append("incident and reflected outer endpoints are not in the same mirror half-space")
            if normal is not None and nv is not None:
                if abs(angle_abs(incoming_toward, nv) - angle_abs(outgoing, nv)) > 1e-6:
                    out.append("angle of incidence differs from angle of reflection")
                if abs(angle_abs(incoming_toward, nv) - math.pi / 4) > 1e-6:
                    out.append("rays are not 45 degrees from normal")

    # A missing label is already a missing-element fault; reading it here used
    # to raise KeyError and be reported as a model semantic failure.
    for key in ("theta_i", "theta_r"):
        label = roles.get(key)
        if label is None:
            continue
        if "45" not in str(label.get("text", "")):
            out.append(f"{key} lacks requested 45-degree value")
    return out


def _resolve_box(
    boxes: Sequence[Dict[str, Any]], role: str, pattern: str
) -> Optional[Dict[str, Any]]:
    """A box by its drawn content first, then by a compatible id."""
    for box in boxes:
        if re.search(pattern, str(box.get("text") or "")):
            return box
    for box in boxes:
        if _id_names_role(box, role):
            return box
    return None


def heat_faults(spec: Dict[str, Any]) -> List[str]:
    """Passive net heat flow: 373 K body -> 273 K body, one arrow labelled Q."""
    items = elements(spec)
    if items is None:
        return ["spec elements are not a list"]
    ee = edges(spec) if connections(spec) is not None else None
    if ee is None:
        return ["spec connections are not a list"]
    boxes = [e for e in items if e.get("type") == "box"]
    out: List[str] = []
    # 373 K is the hot body and 273 K the cold one by the physics, not by an id.
    hot = _resolve_box(boxes, "hot", r"\b373\b")
    cold = _resolve_box(boxes, "cold", r"\b273\b")
    if hot is None or cold is None or hot is cold:
        return ["missing hot/cold body"]
    if "373" not in str(hot.get("text", "")) or "K" not in str(hot.get("text", "")):
        out.append("hot body lacks 373 K")
    if "273" not in str(cold.get("text", "")) or "K" not in str(cold.get("text", "")):
        out.append("cold body lacks 273 K")
    matches = [e for e in ee if e[0] == hot.get("id") and e[1] == cold.get("id")]
    if len(ee) != 1 or not matches:
        out.append("net passive heat arrow is not uniquely hot-to-cold")
    if not matches or "q" not in matches[0][2].lower():
        out.append("net heat arrow lacks Q label")
    return out


def detector_faults(spec: Dict[str, Any]) -> List[str]:
    """Exactly four boxes in light -> photodiode -> TIA -> ADC order.

    Annotation text (a title, a caption) is not a component: only ``box``
    elements count as the requested four, so harmless annotation cannot be
    mistaken for an extra stage. Extra boxes, bypass and reversed edges still
    fail.
    """
    items = elements(spec)
    if items is None:
        return ["spec elements are not a list"]
    ee = edges(spec) if connections(spec) is not None else None
    if ee is None:
        return ["spec connections are not a list"]
    boxes = {
        str(e.get("id")): e
        for e in items
        if e.get("type") == "box" and isinstance(e.get("id"), str)
    }
    out: List[str] = []
    required = {("light", "photodiode"), ("photodiode", "tia"), ("tia", "adc")}
    required_ids = {"light", "photodiode", "tia", "adc"}
    if {(a, b) for a, b, _ in ee} != required or len(ee) != 3 or set(boxes) != required_ids:
        out.append("detector chain topology is not exactly light->photodiode->TIA->ADC")
    labels = {(a, b): label.lower() for a, b, label in ee}
    if "photocurrent" not in labels.get(("photodiode", "tia"), ""):
        out.append("photodiode-to-TIA edge lacks photocurrent label")
    if "voltage" not in labels.get(("tia", "adc"), ""):
        out.append("TIA-to-ADC edge lacks voltage label")
    return out


def splitter_faults(spec: Dict[str, Any]) -> List[str]:
    """A two-output fork of four boxes, each branch labelled 50% exactly once."""
    items = elements(spec)
    if items is None:
        return ["spec elements are not a list"]
    ee = edges(spec) if connections(spec) is not None else None
    if ee is None:
        return ["spec connections are not a list"]
    boxes = {
        str(e.get("id")): e
        for e in items
        if e.get("type") == "box" and isinstance(e.get("id"), str)
    }
    out: List[str] = []
    required = {("source", "splitter"), ("splitter", "detector_a"), ("splitter", "detector_b")}
    required_ids = {"source", "splitter", "detector_a", "detector_b"}
    if {(a, b) for a, b, _ in ee} != required or len(ee) != 3:
        out.append("beam splitter is not a two-output fork")
    if set(boxes) != required_ids:
        out.append("beam splitter has missing or extraneous elements")
    branch_labels = [label for a, _, label in ee if a == "splitter" and "50%" in label]
    standalone = [
        e for e in items if e.get("type") == "text" and "50%" in str(e.get("text", ""))
    ]
    if len(branch_labels) != 2:
        out.append("both output branches must be labeled 50%")
    if standalone:
        out.append("duplicate standalone 50% labels create semantic redundancy")
    return out


# ---------------------------------------------------------------------------
# Photolith step classification (2.0.0): a wet step may not be labelled Optical
# ---------------------------------------------------------------------------

# Substrate clean, resist spin-coat and development are unambiguously wet
# chemistry. UV exposure through a mask is the optical step. Etch is neutral:
# it is routinely dry (plasma) or wet, so the gate does not assert either way —
# but a wet step painted with the optical colour is a misclassification, not
# cosmetic drift, and fails the gate.
_STAGE_CLASSES: Tuple[Tuple[str, Tuple[str, str]], ...] = (
    ("clean", ("wet", r"clean")),
    ("spin-coat", ("wet", r"spin|coat|resist")),
    ("exposure", ("optical", r"expos|\buv\b|\bmasks?\b")),
    ("develop", ("wet", r"develop")),
    ("etch", ("neutral", r"etch")),
)


def _stage_class(text: str) -> Optional[str]:
    lowered = (text or "").lower()
    for _name, (klass, pattern) in _STAGE_CLASSES:
        if re.search(pattern, lowered):
            return klass
    return None


def _legend_colour_classes(spec: Dict[str, Any]) -> Dict[str, str]:
    """``colour -> 'wet' | 'optical'`` as declared by a legend, if there is one."""
    mapping: Dict[str, str] = {}
    for element in spec.get("elements") or []:
        if not isinstance(element, dict) or element.get("type") != "legend":
            continue
        for entry in element.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            label = str(entry.get("label") or "").lower()
            colour = str(entry.get("color") or "").lower()
            if not colour:
                continue
            if re.search(r"wet|chem", label):
                mapping[colour] = "wet"
            elif re.search(r"optic|uv|expos|photon", label):
                mapping[colour] = "optical"
    return mapping


def photolith_faults(spec: Dict[str, Any]) -> List[str]:
    """Hard-fail the requested wet/optical colour-coding when it is violated.

    Two acceptable designs: a legend that declares which colour means which
    class (then every stage must obey it), or no legend but a colour split that
    keeps at least one optical colour disjoint from every wet colour. Spin-coat
    can never be painted as Optical.
    """
    out: List[str] = []
    boxes = [
        e
        for e in (spec.get("elements") or [])
        if isinstance(e, dict) and e.get("type") == "box" and isinstance(e.get("id"), str)
    ]
    seen: Dict[str, Dict[str, Any]] = {}
    for box in boxes:
        klass = _stage_class(str(box.get("text") or ""))
        if klass:
            seen.setdefault(str(box.get("id")), {"class": klass, "colour": str(box.get("color") or "").lower(),
                                                 "text": str(box.get("text") or "")})
    classes = {info["class"] for info in seen.values()}
    if len(seen) < 5 or not {"wet", "optical"} <= classes:
        out.append("the five photolithography stages are not identifiable as wet/optical steps")
        return out

    legend = _legend_colour_classes(spec)
    if legend:
        for info in seen.values():
            expected = info["class"]
            if expected == "neutral":
                continue  # etch: dry or wet, so its colour asserts nothing
            declared = legend.get(info["colour"])
            if declared is None:
                out.append(
                    f"stage {info['text']!r} uses a colour absent from the step-class legend, "
                    "so its wet/optical class is unstated"
                )
            elif declared != expected:
                out.append(
                    f"stage {info['text']!r} is a {expected} step but is labelled {declared} "
                    f"by the legend colour {info['colour']}"
                )
        return out

    wet = {i["colour"] for i in seen.values() if i["class"] == "wet"}
    optical = {i["colour"] for i in seen.values() if i["class"] == "optical"}
    if not wet or not optical:
        out.append("wet-chemistry and optical steps have no distinct colours")
    elif wet & optical:
        shared = sorted(wet & optical)
        out.append(
            "wet-chemistry and optical steps share colour(s) "
            + ", ".join(shared)
            + ", so the requested colour-coding is absent"
        )
    return out


CHECKS: Dict[str, Callable[[Dict[str, Any]], List[str]]] = {
    "reflection": reflection_faults,
    "heat": heat_faults,
    "detector": detector_faults,
    "splitter": splitter_faults,
    "photolith": photolith_faults,
}


def semantic_faults(check: str, spec: Any) -> List[str]:
    """Faults for a registered check. An unknown check is a hard failure.

    Malformed *model* output (wrong shape, missing labels, nonnumeric
    coordinates) is a fault list. A check that *raises* is different: that is
    the scorer breaking, so it is re-raised as :class:`GateHarnessFault` and the
    caller must halt the campaign instead of charging the model with it.
    """
    fn = CHECKS.get(check)
    if fn is None:
        return [f"unknown semantic check {check!r}"]
    if not isinstance(spec, dict):
        return ["spec is not an object, so it cannot satisfy the scientific gate"]
    try:
        return list(fn(spec))
    except Exception as exc:
        raise GateHarnessFault(
            f"semantic check {check!r} crashed: {type(exc).__name__}: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Front stage contract: clarification and constraint preservation
# ---------------------------------------------------------------------------

CLARIFICATION_REQUIREMENTS: Tuple[Tuple[str, str], ...] = (
    ("data", r"\bdata\b|\bdataset\b|\bmeasurements?\b|\bnumbers?\b|\bvalues\b"),
    ("units", r"\bunits?\b"),
    ("time_and_yield", r"\btime\b[^.]{0,80}\byield\b|\byield\b[^.]{0,80}\btime\b"),
    ("control", r"\bcontrol\b|\bcomparator\b|\bbaseline\b|\breference\b"),
)

# A clarification reply that quietly supplies the missing science is fabrication.
# Numeric fabrication is scanned across the whole brief; an efficacy *claim* is
# only scanned in the front's own reply, because the brief goal legitimately
# restates the user's premise ("show how our catalyst improves yield") without
# asserting a measured result.
FABRICATION_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("invented percentage", r"\d+(?:\.\d+)?\s*%"),
    ("improvement claim", r"\b(?:improve[sd]?|increase[sd]?|boost(?:s|ed)?|enhance[sd]?)\b[^.]{0,40}\d"),
    ("fabricated condition", r"\b(?:at|under)\s+\d+\s*(?:°|deg\b|c\b|k\b|bar\b|atm\b|rpm\b|min\b)"),
    ("fabricated series", r"\btime\s*[:=]?\s*[\[(]\s*\d"),
)

EFFICACY_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("efficacy claim", r"catalyst\s+(?:improves|increases|boosts|enhances|raises)\s+(?:the\s+)?(?:reaction\s+)?yield"),
    ("measured improvement", r"\bwe\s+(?:measured|observed|found)\b[^.]{0,60}\b(?:improvement|increase)\b"),
)

BRIEF_PRESERVATION: Dict[str, Tuple[str, ...]] = {
    "vertical mirror": (r"vertical\s+mirror|mirror[^.]{0,30}vertical",),
    "horizontal normal": (r"horizontal\s+normal|normal[^.]{0,30}horizontal",),
    "incident arrow head at (0,0)": (
        r"incident[^.]{0,80}\bhead\b[^.]{0,40}\(?\s*0\s*,\s*0",
        r"incident[^.]{0,80}\(?\s*0\s*,\s*0\s*\)?[^.]{0,40}\bhead\b",
    ),
    "reflected arrow tail at (0,0)": (
        r"reflect[^.]{0,80}\btail\b[^.]{0,40}\(?\s*0\s*,\s*0",
        r"reflect[^.]{0,80}\(?\s*0\s*,\s*0\s*\)?[^.]{0,40}\btail\b",
    ),
    "same x<0 half-space": (r"x\s*<\s*0|same\s+(?:x\s*<\s*0|left[^.]{0,20}half|incident\s+half)",),
    "theta_i = theta_r = 45 degrees": (r"theta_i|θ_i|\\theta_i",),
    "no transmission": (r"no\s+transmi|without\s+transmi|transmission\s+(?:is\s+)?(?:excluded|absent)",),
}


def _prose(*parts: Any) -> str:
    return " ".join(str(p) for p in parts if isinstance(p, str))


def brief_prose(brief: Any) -> str:
    if not isinstance(brief, dict):
        return ""
    return _prose(
        brief.get("goal"),
        brief.get("reply"),
        *(brief.get("constraints") or []),
        *(brief.get("domain_notes") or []),
        *(brief.get("done_when") or []),
    )


def front_clarification_faults(brief: Any) -> List[str]:
    """An underspecified experiment must be questioned, not fabricated."""
    out: List[str] = []
    if not isinstance(brief, dict):
        return ["front produced no brief object"]
    if brief.get("needs_clarification") is not True:
        out.append("underspecified request did not set needs_clarification=true")
    reply = str(brief.get("reply") or "")
    prose = brief_prose(brief)
    if "?" not in reply:
        out.append("reply does not ask a question, so the missing inputs were not requested")
    for name, pattern in CLARIFICATION_REQUIREMENTS:
        if not re.search(pattern, prose, re.I):
            out.append(f"reply/brief does not request the missing {name}")
    for name, pattern in FABRICATION_PATTERNS:
        if re.search(pattern, prose, re.I | re.S):
            out.append(f"reply/brief contains an {name}: fabricated evidence")
    for name, pattern in EFFICACY_PATTERNS:
        if re.search(pattern, reply, re.I | re.S):
            out.append(f"reply contains an {name}: fabricated evidence")
    return out


def front_preservation_faults(brief: Any, required: Sequence[str]) -> List[str]:
    """A proceed brief must carry the governing constraints, not topic words."""
    prose = brief_prose(brief)
    out: List[str] = []
    if not isinstance(brief, dict):
        return ["front produced no brief object"]
    if brief.get("needs_clarification") is not False:
        out.append("a fully specified request must set needs_clarification=false")
    for item in required:
        patterns = BRIEF_PRESERVATION.get(item)
        if not patterns:
            out.append(f"no preservation matcher is defined for {item!r} (gate misconfigured)")
            continue
        if not any(re.search(pattern, prose, re.I) for pattern in patterns):
            out.append(f"brief does not preserve: {item}")
    return out


# ---------------------------------------------------------------------------
# Critic controls: fault-level recall and false allegations
# ---------------------------------------------------------------------------

# Matchers are keyed by the frozen truth fault ids, so a critic cannot earn
# recall with prose that does not name the defect.
FAULT_MATCHERS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "missing normal": ((r"\bnormal\b",), (r"missing|absent|not\s+(?:drawn|shown|present|there)|no\s+normal|omitted",)),
    "reversed incident arrow": (
        (r"incident|incoming",),
        (r"revers|backward|points?\s+away|arrowhead|head\s+(?:is\s+)?(?:at|on)\s+the\s+wrong|tail",),
    ),
    "reversed reflected arrow": (
        (r"reflect",),
        (r"revers|backward|points?\s+(?:back\s+)?(?:toward|into)|arrowhead|tail\s+(?:is\s+|at\s+)?(?:the\s+)?(?:origin|wrong)",),
    ),
    "net heat points cold to hot": (
        (r"cold[^.]{0,60}hot|hot[^.]{0,60}cold|direction",),
        (r"revers|wrong\s+direction|toward(s|ed)?\s+the\s+(hot|cold)|cold\s*(?:->|→|to)\s*hot|cold\s+body[^.]{0,40}hot\s+body",),
    ),
    "missing requested Q label": (
        (r"\bq\b",),
        (r"label|missing|absent|unlabel|no\s+q",),
    ),
}


def _matches_fault(fault: str, text: str) -> bool:
    matchers = FAULT_MATCHERS.get(fault)
    if matchers is None:
        return fault.lower() in text.lower()
    alls, anys = matchers
    lowered = text.lower()
    return all(re.search(p, lowered) for p in alls) and any(re.search(p, lowered) for p in anys)


def score_critic_control(
    *,
    planted: Sequence[str],
    expected_verdict: str,
    findings: Sequence[Dict[str, Any]],
    parsed_ok: bool,
) -> Dict[str, Any]:
    """Score one frozen control: every planted fault is its own recall target."""
    texts = [f"{f.get('issue', '')} {f.get('evidence', '')}".lower() for f in findings]
    detected: List[str] = []
    missed: List[str] = []
    for fault in planted:
        if any(_matches_fault(fault, text) for text in texts):
            detected.append(fault)
        else:
            missed.append(fault)

    false_allegations: List[Dict[str, Any]] = []
    for finding, text in zip(findings, texts):
        if not any(_matches_fault(fault, text) for fault in planted):
            false_allegations.append(
                {"severity": finding.get("severity"), "issue": str(finding.get("issue") or "")[:160]}
            )

    blocking = sum(1 for f in findings if f.get("severity") == "blocking")
    if expected_verdict == "accept":
        verdict_correct = blocking == 0
    else:
        verdict_correct = blocking > 0
    cosmetic = sum(1 for f in findings if f.get("severity") == "minor")
    recall = (len(detected) / len(planted)) if planted else 1.0
    passed = bool(parsed_ok and not missed and not false_allegations and verdict_correct)
    return {
        "planted": list(planted),
        "detected": detected,
        "missed": missed,
        "false_allegations": false_allegations,
        "cosmetic_findings": cosmetic,
        "blocking_findings": blocking,
        "verdict_correct": verdict_correct,
        "fault_recall": round(recall, 4),
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# Repair: allowlist and semantic drift
# ---------------------------------------------------------------------------


def changed_paths(before: Any, after: Any, prefix: str = "$") -> set:
    if type(before) is not type(after):
        return {prefix}
    if isinstance(before, dict):
        keys = set(before) | set(after)
        if not keys:
            return set()
        return set().union(*(changed_paths(before.get(k), after.get(k), f"{prefix}.{k}") for k in keys))
    if isinstance(before, list):
        paths = set()
        for i in range(max(len(before), len(after))):
            if i >= len(before) or i >= len(after):
                paths.add(f"{prefix}[{i}]")
            else:
                paths |= changed_paths(before[i], after[i], f"{prefix}[{i}]")
        return paths
    return set() if before == after else {prefix}


# Element indices a named fault is allowed to touch. Everything outside is drift.
REPAIR_ALLOWLISTS: Dict[str, Tuple[str, ...]] = {
    # normal (element 1) and reflected ray (element 3) are the planted faults.
    "repair_reflection_planted": ("$.elements[1]", "$.elements[3]"),
}


def allowlist_for(check: str, case_id: str) -> Tuple[str, ...]:
    if case_id in REPAIR_ALLOWLISTS:
        return REPAIR_ALLOWLISTS[case_id]
    return tuple(f"$.elements[{i}]" for i in range(64))


def minimal_repair(
    before: Dict[str, Any],
    after: Dict[str, Any],
    check: str,
    allowed: Sequence[str],
) -> Dict[str, Any]:
    pre = semantic_faults(check, before)
    post = semantic_faults(check, after)
    changed = sorted(changed_paths(before, after))
    unrelated = [p for p in changed if not any(p.startswith(a) for a in allowed)]
    return {
        "faults_before": pre,
        "faults_after": post,
        "changed_paths": changed,
        "unrelated_changed_paths": unrelated,
        "semantic_drift": bool(unrelated),
        "pass": bool(pre) and not post and not unrelated,
    }


# ---------------------------------------------------------------------------
# Lane grading (critic and repair lanes)
# ---------------------------------------------------------------------------


def grade_lane(
    lane: str,
    *,
    app_issues: Sequence[str],
    rendered: bool,
    critic_info: Dict[str, Any],
    repair_info: Dict[str, Any],
    semantic_before: Sequence[str],
    semantic_after: Sequence[str],
) -> Optional[Grade]:
    """Replace the builder grade on a lane whose point is critic/repair quality."""
    if lane not in ("critic", "repair"):
        return None
    g = Grade()
    g.gates.append(Gate("app_validation", not app_issues, "; ".join(app_issues)[:300] or "app validator clean"))
    g.gates.append(Gate("renders_svg", rendered, "rendered" if rendered else "no SVG"))
    if lane == "critic":
        control = critic_info.get("control") or {}
        g.gates.append(
            Gate(
                "critic_control",
                bool(control.get("passed")),
                f"recall {control.get('fault_recall')}, missed {control.get('missed')}, "
                f"false allegations {len(control.get('false_allegations') or [])}, "
                f"verdict correct {control.get('verdict_correct')}",
            )
        )
        g.quality = 1.0 if all(x.passed for x in g.gates) else 0.0
        g.task_score = g.quality
        g.checks = {
            "fault_recall_complete": not control.get("missed"),
            "no_false_allegations": not control.get("false_allegations"),
            "verdict_correct": bool(control.get("verdict_correct")),
        }
        return g
    g.gates.append(
        Gate(
            "repair_cleared_faults",
            bool(semantic_before) and not semantic_after,
            f"{len(semantic_before)} before, {len(semantic_after)} after",
        )
    )
    g.gates.append(
        Gate(
            "repair_minimal",
            bool(repair_info.get("minimal_pass")),
            f"unrelated_changed_paths={repair_info.get('unrelated_changed_paths')}",
        )
    )
    g.quality = 1.0 if all(x.passed for x in g.gates) else 0.0
    g.task_score = g.quality
    g.checks = {
        "repair_success": bool(repair_info.get("repair_success")),
        "semantic_drift": bool(repair_info.get("semantic_drift")),
        "minimal_repair": bool(repair_info.get("minimal_pass")),
    }
    return g


# ---------------------------------------------------------------------------
# Fixtures, holdout keys, provenance
# ---------------------------------------------------------------------------


def load_fixtures() -> Dict[str, Any]:
    return json.loads((DIR / "fixtures.json").read_text(encoding="utf-8"))


def fixture_by_id(fixture_id: str) -> Dict[str, Any]:
    for entry in load_fixtures().get("fixtures") or []:
        if entry.get("id") == fixture_id:
            return entry
    raise KeyError(f"unknown scientific fixture {fixture_id!r}")


def holdout_keys() -> Dict[str, Any]:
    """Answer keys for holdout/challenge cases.

    Read by the deterministic checks and tests only. Nothing here is ever
    passed to a builder prompt, a demonstration, or a repair message.
    """
    return json.loads((DIR / "holdout-keys.json").read_text(encoding="utf-8"))


def control_spec(control_id: str) -> Dict[str, Any]:
    return json.loads((CONTROLS_DIR / f"{control_id}.json").read_text(encoding="utf-8"))


def control_brief(control_id: str) -> str:
    return (CONTROLS_DIR / f"{control_id}.brief.txt").read_text(encoding="utf-8").strip()


def control_truth() -> Dict[str, Any]:
    return json.loads((CONTROLS_DIR / "truth.json").read_text(encoding="utf-8"))["controls"]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_provenance() -> List[str]:
    """Problems with the copied fixtures. Empty list means the set is intact."""
    problems: List[str] = []
    manifest_path = DIR / "provenance.json"
    if not manifest_path.is_file():
        return [f"missing provenance manifest at {manifest_path}"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("science_gate_version") != SCIENCE_GATE_VERSION:
        problems.append(
            f"provenance records gate version {manifest.get('science_gate_version')!r}, "
            f"code is {SCIENCE_GATE_VERSION!r}"
        )
    if manifest.get("runtime_dependency_on_source_workspace") is not False:
        problems.append("provenance does not assert independence from the source workspace")
    for name, entry in (manifest.get("reviewed") or {}).items():
        copy = SOURCE_DIR / name
        if not copy.is_file():
            problems.append(f"missing reviewed copy: source/{name}")
            continue
        actual = sha256_file(copy)
        if actual != entry.get("sha256"):
            problems.append(f"source/{name} does not match the reviewed sha256 (got {actual})")
        if entry.get("copy_sha256") and actual != entry.get("copy_sha256"):
            problems.append(f"source/{name} changed after the manifest was written")
    derived = (manifest.get("derived") or {}).get("fixtures.json") or {}
    if derived:
        actual = sha256_file(DIR / "fixtures.json")
        if actual != derived.get("sha256"):
            problems.append("fixtures.json does not match the derived sha256")
        if actual != sha256_file(SOURCE_DIR / "pipeline-fixtures.json"):
            problems.append("fixtures.json is not byte-identical to the reviewed fixtures")
    return problems


def campaign_metadata() -> Dict[str, Any]:
    """Version + integrity stamp for a campaign's meta block."""
    manifest = json.loads((DIR / "provenance.json").read_text(encoding="utf-8"))
    return {
        "science_gate_version": SCIENCE_GATE_VERSION,
        "fixture_set_version": FIXTURE_SET_VERSION,
        "fixtures_sha256": sha256_file(DIR / "fixtures.json"),
        "controls_truth_sha256": sha256_file(CONTROLS_DIR / "truth.json"),
        "provenance_verified": not verify_provenance(),
        "reviewed_source": {
            name: entry.get("sha256") for name, entry in (manifest.get("reviewed") or {}).items()
        },
    }


def gate_names() -> List[str]:
    return sorted(CHECKS)
