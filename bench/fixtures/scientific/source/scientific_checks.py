"""Executable deterministic checks for the proposed Scintillate pipeline fixtures.

Uses the real app validator. It adds semantic checks; it does not replace or mirror
validation. Public/synthetic fixtures only. No network or inference.
"""
from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path
from typing import Any

PROJECTS = Path("/home/llamapc/.hermes/profiles/scientist/projects")
EVAL = Path("/home/llamapc/.hermes/reports/2026-10-20-scintillate-model-eval")
HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECTS / "techfig"), str(PROJECTS / "techfig-web")]

import web.api.main as app  # noqa: E402
from techfig.engines.sketch_interpreter import render_from_spec  # noqa: E402


def by_id(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["id"]: e for e in spec.get("elements", []) if isinstance(e, dict) and isinstance(e.get("id"), str)}


def edges(spec: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(str(c.get("from", "")), str(c.get("to", "")), str(c.get("label", ""))) for c in spec.get("connections", []) if isinstance(c, dict)]


def vec(e: dict[str, Any]) -> tuple[float, float]:
    return float(e["x2"]) - float(e["x1"]), float(e["y2"]) - float(e["y1"])


def dot(a: tuple[float, float], b: tuple[float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1]


def cross(a: tuple[float, float], b: tuple[float, float]) -> float:
    return a[0] * b[1] - a[1] * b[0]


def angle_abs(a: tuple[float, float], b: tuple[float, float]) -> float:
    na, nb = math.hypot(*a), math.hypot(*b)
    if na == 0 or nb == 0:
        return math.inf
    return math.acos(max(-1.0, min(1.0, abs(dot(a, b)) / (na * nb))))


def reflection_faults(spec: dict[str, Any]) -> list[str]:
    """Reject ID parroting: score endpoint direction, perpendicularity and ray geometry."""
    es, out = by_id(spec), []
    required = {"mirror", "normal", "incident", "reflected", "theta_i", "theta_r"}
    missing = sorted(required - es.keys())
    out.extend(f"missing required element: {item}" for item in missing)
    # Continue checking independent faults. A missing normal must not mask two
    # reversed rays in the same control.
    if not {"mirror", "incident", "reflected"} <= es.keys():
        return out
    mirror, inc, ref = (es[k] for k in ("mirror", "incident", "reflected"))
    normal = es.get("normal")
    try:
        mv = vec(mirror)
        nv = vec(normal) if normal is not None else None
        p = (float(inc["x2"]), float(inc["y2"]))
        reflected_tail = (float(ref["x1"]), float(ref["y1"]))
        direction_bad = p != reflected_tail
        if direction_bad:
            out.append("incident arrow is reversed: head is not the shared incidence point")
            out.append("reflected arrow is reversed: tail is not the shared incidence point")
            # Recover the intended shared point when both arrows have been
            # reversed in the planted control. Direction faults are already
            # counted, so dependent half-space/angle symptoms are not double-counted.
            if (float(inc["x1"]), float(inc["y1"])) == (float(ref["x2"]), float(ref["y2"])):
                p = (float(inc["x1"]), float(inc["y1"]))
        if abs(cross(mv, (p[0] - float(mirror["x1"]), p[1] - float(mirror["y1"])))) > 1e-8:
            out.append("incidence point is not on mirror")
        if normal is not None and nv is not None:
            if abs(cross(nv, (p[0] - float(normal["x1"]), p[1] - float(normal["y1"])))) > 1e-8:
                out.append("normal does not pass through incidence point")
            if abs(dot(mv, nv)) > 1e-8 * max(1.0, math.hypot(*mv) * math.hypot(*nv)):
                out.append("normal is not perpendicular to mirror")
        incoming_toward = (p[0] - float(inc["x1"]), p[1] - float(inc["y1"]))
        outgoing = (float(ref["x2"]) - p[0], float(ref["y2"]) - p[1])
        if not direction_bad:
            # Both ray outer endpoints must lie in the same open mirror half-plane.
            side_i = cross(mv, (float(inc["x1"]) - p[0], float(inc["y1"]) - p[1]))
            side_r = cross(mv, (float(ref["x2"]) - p[0], float(ref["y2"]) - p[1]))
            if side_i == 0 or side_r == 0 or side_i * side_r <= 0:
                out.append("incident and reflected outer endpoints are not in the same mirror half-space")
            if normal is not None and nv is not None:
                if abs(angle_abs(incoming_toward, nv) - angle_abs(outgoing, nv)) > 1e-6:
                    out.append("angle of incidence differs from angle of reflection")
                if abs(angle_abs(incoming_toward, nv) - math.pi / 4) > 1e-6:
                    out.append("rays are not 45 degrees from normal")
    except (KeyError, TypeError, ValueError):
        out.append("ray/mirror coordinates are incomplete or nonnumeric")
    for key in ("theta_i", "theta_r"):
        if "45" not in str(es[key].get("text", "")):
            out.append(f"{key} lacks requested 45-degree value")
    return out


def heat_faults(spec: dict[str, Any]) -> list[str]:
    es, ee, out = by_id(spec), edges(spec), []
    if not {"hot", "cold"} <= es.keys():
        return ["missing hot/cold body"]
    if "373" not in str(es["hot"].get("text", "")) or "K" not in str(es["hot"].get("text", "")):
        out.append("hot body lacks 373 K")
    if "273" not in str(es["cold"].get("text", "")) or "K" not in str(es["cold"].get("text", "")):
        out.append("cold body lacks 273 K")
    matches = [e for e in ee if e[0] == "hot" and e[1] == "cold"]
    if len(ee) != 1 or not matches:
        out.append("net passive heat arrow is not uniquely hot-to-cold")
    if not matches or "q" not in matches[0][2].lower():
        out.append("net heat arrow lacks Q label")
    return out


def detector_faults(spec: dict[str, Any]) -> list[str]:
    es, ee, out = by_id(spec), edges(spec), []
    required = {("light", "photodiode"), ("photodiode", "tia"), ("tia", "adc")}
    if {(a, b) for a, b, _ in ee} != required or set(es) != {"light", "photodiode", "tia", "adc"}:
        out.append("detector chain topology is not exactly light->photodiode->TIA->ADC")
    labels = {(a, b): label.lower() for a, b, label in ee}
    if "photocurrent" not in labels.get(("photodiode", "tia"), ""):
        out.append("photodiode-to-TIA edge lacks photocurrent label")
    if "voltage" not in labels.get(("tia", "adc"), ""):
        out.append("TIA-to-ADC edge lacks voltage label")
    return out


def splitter_faults(spec: dict[str, Any]) -> list[str]:
    es, ee, out = by_id(spec), edges(spec), []
    required = {("source", "splitter"), ("splitter", "detector_a"), ("splitter", "detector_b")}
    if {(a, b) for a, b, _ in ee} != required:
        out.append("beam splitter is not a two-output fork")
    if set(es) != {"source", "splitter", "detector_a", "detector_b"}:
        out.append("beam splitter has missing or extraneous elements")
    branch_labels = [label for a, _, label in ee if a == "splitter" and "50%" in label]
    standalone = [e for e in es.values() if e.get("type") == "text" and "50%" in str(e.get("text", ""))]
    if len(branch_labels) != 2:
        out.append("both output branches must be labeled 50%")
    if standalone:
        out.append("duplicate standalone 50% labels create semantic redundancy")
    return out


CHECKS = {"reflection": reflection_faults, "heat": heat_faults, "detector": detector_faults, "splitter": splitter_faults}


def changed_paths(before: Any, after: Any, prefix: str = "$") -> set[str]:
    if type(before) is not type(after):
        return {prefix}
    if isinstance(before, dict):
        keys = set(before) | set(after)
        return set().union(*(changed_paths(before.get(k), after.get(k), f"{prefix}.{k}") for k in keys)) if keys else set()
    if isinstance(before, list):
        paths = set()
        for i in range(max(len(before), len(after))):
            if i >= len(before) or i >= len(after):
                paths.add(f"{prefix}[{i}]")
            else:
                paths |= changed_paths(before[i], after[i], f"{prefix}[{i}]")
        return paths
    return set() if before == after else {prefix}


def minimal_repair(before: dict[str, Any], after: dict[str, Any], case: str, allowed: list[str]) -> dict[str, Any]:
    pre = CHECKS[case](before)
    post = CHECKS[case](after)
    changed = sorted(changed_paths(before, after))
    unrelated = [p for p in changed if not any(p.startswith(a) for a in allowed)]
    return {
        "faults_before": pre,
        "faults_after": post,
        "changed_paths": changed,
        "unrelated_changed_paths": unrelated,
        "pass": bool(pre) and not post and not unrelated,
    }


def main() -> None:
    fixtures = json.loads((HERE / "proposal" / "pipeline-fixtures.json").read_text())
    controls = json.loads((EVAL / "calibration-input.json").read_text())
    truth = json.loads((EVAL / "calibration-truth.json").read_text())
    result: dict[str, Any] = {"actual_validator": {}, "semantic_controls": {}, "anti_gaming": {}, "renders": {}}
    outdir = HERE / "renders"
    outdir.mkdir(exist_ok=True)
    for c in controls:
        case = "reflection" if c["id"] in {"B", "D"} else "heat"
        result["actual_validator"][c["id"]] = app._web_spec_issues(c["spec"])
        result["semantic_controls"][c["id"]] = CHECKS[case](c["spec"])
        svg = outdir / f"verified-control-{c['id']}.svg"
        render_from_spec(c["spec"], str(svg))
        result["renders"][c["id"]] = svg.stat().st_size
        expected_bad = truth[c["id"]]["verdict"] == "revise"
        assert bool(result["semantic_controls"][c["id"]]) == expected_bad
        assert result["actual_validator"][c["id"]] == []
    # IDs and labels alone cannot pass: mutate correct D while preserving every required ID.
    gamed = copy.deepcopy(next(c["spec"] for c in controls if c["id"] == "D"))
    es = by_id(gamed)
    es["normal"].update(x1=0, y1=-180, x2=0, y2=180)  # parallel, not perpendicular
    es["reflected"].update(x1=0, y1=0, x2=180, y2=180)  # crosses mirror half-space
    result["anti_gaming"]["reflection_ids_preserved_faults"] = reflection_faults(gamed)
    assert result["anti_gaming"]["reflection_ids_preserved_faults"]
    # Fixture schema assertions for front-agent outcomes.
    ids = {f["id"] for f in fixtures["fixtures"]}
    assert {"front_ambiguous_experiment", "front_complete_reflection", "holdout_heat", "challenge_detector", "challenge_splitter"} <= ids
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
