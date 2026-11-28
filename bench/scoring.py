"""Deterministic grading. No LLM judge, no network, no randomness.

Structure is deliberately tiered rather than a single weighted average,
because a blended score hides the question that matters most -- did the
figure render at all -- behind cosmetic points.

    Tier 0  gates      binary. Any failure zeroes quality for that attempt.
    Tier 1  quality    geometry and (for widgets) runtime health, 0-1.
    Tier 2  task       hand-written per-task correctness assertions, 0-1.
    Tier 3  cost       tokens, latency, USD. Recorded, never blended in.

Quality = 0.35 * geometry + 0.65 * task-correctness, gated by Tier 0.
Task-correctness dominates because "renders cleanly but draws the wrong
thing" must not score well.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

GEOMETRY_WEIGHT = 0.35
TASK_WEIGHT = 0.65


@dataclass
class Gate:
    name: str
    passed: Optional[bool]  # None == not applicable / skipped
    detail: str = ""

    @property
    def blocking_failure(self) -> bool:
        return self.passed is False


@dataclass
class Grade:
    """Full grading result for one attempt."""

    gates: List[Gate] = field(default_factory=list)
    geometry_score: float = 0.0
    task_score: float = 0.0
    quality: float = 0.0
    checks: Dict[str, bool] = field(default_factory=dict)
    issues: Dict[str, int] = field(default_factory=dict)
    html: Dict[str, Any] = field(default_factory=dict)
    parse_notes: List[str] = field(default_factory=list)
    unsupported_types: List[str] = field(default_factory=list)
    error: Optional[str] = None
    artifacts: Dict[str, str] = field(default_factory=dict)

    @property
    def gates_passed(self) -> bool:
        return not any(g.blocking_failure for g in self.gates)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gates": [{"name": g.name, "passed": g.passed, "detail": g.detail} for g in self.gates],
            "gates_passed": self.gates_passed,
            "geometry_score": round(self.geometry_score, 4),
            "task_score": round(self.task_score, 4),
            "quality": round(self.quality, 4),
            "checks": self.checks,
            "issues": self.issues,
            "html": self.html,
            "parse_notes": self.parse_notes,
            "unsupported_types": self.unsupported_types,
            "error": self.error,
            "artifacts": self.artifacts,
        }


def grade(
    task,
    raw_text: str,
    workdir: Path,
    *,
    run_html_lint: bool = True,
    verify_parity: bool = True,
) -> Grade:
    """Grade one model attempt at one task.

    ``workdir`` receives the emitted files and every rendered artifact, so a
    surprising score can always be traced back to what the model actually
    produced.
    """
    from .prompt import parse_files

    g = Grade()
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "raw_response.txt").write_text(raw_text, encoding="utf-8")

    # ---------------------------------------------------------- Tier 0 gates
    files, notes = parse_files(raw_text, task.required_files)
    g.parse_notes = notes

    for name, body in files.items():
        safe = Path(name).name
        (workdir / safe).write_text(body, encoding="utf-8")
    g.artifacts["files"] = ", ".join(sorted(files))

    missing = [f for f in task.required_files if f not in files]
    g.gates.append(
        Gate(
            "files_present",
            not missing,
            f"missing: {', '.join(missing)}" if missing else f"{len(files)} file(s)",
        )
    )
    if missing:
        return _finalize(g, task)

    # G2: spec parses
    spec: Optional[Dict[str, Any]] = None
    if "spec.json" in files:
        try:
            spec = json.loads(files["spec.json"])
            if not isinstance(spec, dict):
                raise ValueError("top level is not a JSON object")
            if not isinstance(spec.get("elements"), list) or not spec["elements"]:
                raise ValueError("'elements' missing or empty")
            g.gates.append(Gate("spec_parses", True, f"{len(spec['elements'])} elements"))
        except Exception as exc:
            g.gates.append(Gate("spec_parses", False, f"{type(exc).__name__}: {exc}"[:200]))
            return _finalize(g, task)
    else:
        g.gates.append(Gate("spec_parses", None, "task emits no spec.json"))

    ctx: Dict[str, Any] = {
        "spec": spec,
        "files": files,
        "model_source": files.get("model.py", ""),
        "bindings": [],
        "svg": "",
        "html": "",
        "model_callables": {},
    }

    # G3: no invented element types. The single best cheap-model discriminator,
    # and the "lying green" failure the jev benchmark already established:
    # zero overlaps means nothing if the linter silently skipped unknown types.
    if spec is not None:
        from scintillate.engines.geo_linter import unsupported_elements

        unsupported = unsupported_elements(spec)
        bad_types = sorted({str(e.get("type")) for e in unsupported})
        g.unsupported_types = bad_types
        g.gates.append(
            Gate(
                "schema_types_valid",
                not bad_types,
                f"invented: {', '.join(bad_types)}" if bad_types else "all types known",
            )
        )

    # G4: parametric resolution
    if spec is not None:
        try:
            from scintillate.engines.params import resolve_spec

            resolved, bindings = resolve_spec(spec, base_dir=str(workdir))
            ctx["resolved_spec"] = resolved
            ctx["bindings"] = bindings
            g.gates.append(Gate("spec_resolves", True, f"{len(bindings)} binding(s)"))
        except Exception as exc:
            g.gates.append(Gate("spec_resolves", False, f"{type(exc).__name__}: {exc}"[:200]))
            return _finalize(g, task)

    # G5: renders to SVG
    if spec is not None:
        svg_path = workdir / "diagram.svg"
        try:
            from scintillate.engines.sketch_interpreter import render_from_spec

            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                render_from_spec(spec, str(svg_path), base_dir=str(workdir))
            svg_text = svg_path.read_text(encoding="utf-8") if svg_path.is_file() else ""
            if len(svg_text) < 100 or "<svg" not in svg_text:
                raise ValueError("SVG output empty or malformed")
            ctx["svg"] = svg_text
            g.artifacts["svg"] = svg_path.name
            g.gates.append(Gate("renders_svg", True, f"{len(svg_text)} bytes"))
        except Exception as exc:
            g.gates.append(Gate("renders_svg", False, f"{type(exc).__name__}: {exc}"[:200]))
            return _finalize(g, task)

    # G6: Python/JS model parity
    if "model.py" in files:
        g.gates.append(_parity_gate(spec, files["model.py"], workdir, verify_parity))
        ctx["model_callables"] = _load_model_callables(files["model.py"])

    # G7 / G8: the artifact the task is actually about
    if task.kind == "interactive":
        g.gates.append(_interactive_gate(spec, workdir, ctx))
    elif task.kind == "explainer":
        g.gates.append(_explainer_gate(files, workdir, ctx))

    if not g.gates_passed:
        return _finalize(g, task)

    # ------------------------------------------------------- Tier 1 quality
    if spec is not None:
        from scintillate.engines.geo_linter import lint_spec

        try:
            report = lint_spec(spec)
            g.geometry_score = float(report.score)
            g.issues = {
                "alignment": len(report.alignment_issues),
                "grid": len(report.grid_issues),
                "overlap": len(report.overlap_issues),
                "total": report.total_issues,
            }
        except Exception as exc:
            g.geometry_score = 0.0
            g.issues = {"error": 1}
            g.error = f"lint_spec failed: {exc}"[:200]

    if task.kind == "interactive" and run_html_lint and ctx.get("html"):
        g.html = _lint_widget(workdir / "widget.html")
        # Runtime health folds into geometry: a widget with dead controls is
        # not a working figure however tidy its layout.
        health = g.html.get("health")
        if health is not None:
            g.geometry_score = 0.5 * g.geometry_score + 0.5 * health

    # --------------------------------------------------- Tier 2 task checks
    earned = 0.0
    total = 0.0
    for name, weight, fn in task.checks:
        total += weight
        try:
            passed = bool(fn(ctx))
        except Exception:
            passed = False
        g.checks[name] = passed
        if passed:
            earned += weight
    g.task_score = (earned / total) if total else 0.0

    return _finalize(g, task)


def _finalize(g: Grade, task) -> Grade:
    if not g.gates_passed:
        g.quality = 0.0
        g.geometry_score = 0.0
        g.task_score = 0.0
        for name, _, _ in task.checks:
            g.checks.setdefault(name, False)
    else:
        g.quality = GEOMETRY_WEIGHT * g.geometry_score + TASK_WEIGHT * g.task_score
    return g


# ---------------------------------------------------------------------------
# Individual gates
# ---------------------------------------------------------------------------


def _parity_gate(spec, model_source: str, workdir: Path, enabled: bool) -> Gate:
    """Python model and its JS transpilation must agree numerically."""
    if not enabled:
        return Gate("model_parity", None, "disabled by flag")
    try:
        from scintillate.engines.model_transpile import verify_model
    except Exception as exc:
        return Gate("model_parity", None, f"unavailable: {exc}"[:120])

    param_ranges: Dict[str, Tuple[float, float]] = {}
    for p in (spec or {}).get("params", []) or []:
        if isinstance(p, dict) and "min" in p and "max" in p:
            try:
                param_ranges[p["name"]] = (float(p["min"]), float(p["max"]))
            except (TypeError, ValueError):
                continue

    extra = {}
    model_block = (spec or {}).get("model")
    if isinstance(model_block, dict) and isinstance(model_block.get("verify"), dict):
        extra = model_block["verify"]

    try:
        report = verify_model(model_source, param_ranges, n_samples=25, extra_ranges=extra)
    except Exception as exc:
        # A rejected AST surfaces here, and that IS a real failure: the model
        # wrote code scintillate will not execute.
        return Gate("model_parity", False, f"{type(exc).__name__}: {exc}"[:200])

    if report.get("ok") is None:
        return Gate("model_parity", None, str(report.get("skipped", "skipped"))[:120])

    # A real parity failure has mismatches. verify_model also reports ok=False
    # when it checked nothing at all -- every function took an argument that is
    # not a declared param, so none could be sampled. That is "not verified",
    # not "wrong", and failing it would penalise correct code for using a
    # helper argument.
    mismatches = report.get("mismatches") or []
    if mismatches:
        return Gate(
            "model_parity", False, f"{len(mismatches)} mismatch(es): {str(mismatches[:1])[:160]}"
        )

    n = report.get("n_checked", 0)
    if not n:
        skipped = report.get("skipped_functions") or []
        names = ", ".join(str(s.get("name")) for s in skipped[:4]) if skipped else "none"
        return Gate(
            "model_parity",
            None,
            f"nothing cross-checked -- no function had all args in a declared "
            f"param range (skipped: {names}). Declare model.verify ranges to cover them.",
        )

    if report.get("ok"):
        return Gate("model_parity", True, f"{n} sample(s), max err {report.get('max_abs_err')}")
    return Gate("model_parity", False, f"verify_model reported failure: {str(report)[:160]}")


def _interactive_gate(spec, workdir: Path, ctx: Dict[str, Any]) -> Gate:
    try:
        from scintillate.engines.interactive_svg import create_interactive_svg

        out = workdir / "widget.html"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            create_interactive_svg(
                spec, str(out), title="benchmark widget", base_dir=str(workdir)
            )
        html = out.read_text(encoding="utf-8") if out.is_file() else ""
        if len(html) < 500:
            raise ValueError("widget HTML suspiciously small")
        ctx["html"] = html
        return Gate("widget_builds", True, f"{len(html)} bytes")
    except Exception as exc:
        return Gate("widget_builds", False, f"{type(exc).__name__}: {exc}"[:200])


def _explainer_gate(files: Dict[str, str], workdir: Path, ctx: Dict[str, Any]) -> Gate:
    try:
        from scintillate.engines.explain import render_explainer

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            html = render_explainer(files["explainer.md"], base_dir=str(workdir))
        if len(html) < 500:
            raise ValueError("explainer HTML suspiciously small")
        (workdir / "explainer.html").write_text(html, encoding="utf-8")
        ctx["html"] = html
        return Gate("explainer_builds", True, f"{len(html)} bytes")
    except Exception as exc:
        return Gate("explainer_builds", False, f"{type(exc).__name__}: {exc}"[:200])


def _lint_widget(path: Path) -> Dict[str, Any]:
    """Playwright runtime check. Expensive -- interactive tasks only."""
    try:
        from scintillate.engines.html_linter import lint_html

        report = lint_html(str(path))
    except Exception as exc:
        return {"skipped": f"{type(exc).__name__}: {exc}"[:160], "health": None}

    if report.get("ok") is None:
        return {"skipped": report.get("skipped", "unavailable"), "health": None}

    inert = len(report.get("inert_controls") or [])
    js_errors = len(report.get("js_errors") or [])
    overlaps = sum(len(v) for v in (report.get("text_overlaps") or {}).values())

    # Dead controls and JS errors are disqualifying for an interactive figure;
    # text collisions are cosmetic. Weighted accordingly.
    health = 1.0
    health -= min(0.5, 0.25 * inert)
    health -= min(0.3, 0.15 * js_errors)
    health -= min(0.2, 0.04 * overlaps)
    return {
        "inert_controls": inert,
        "js_errors": js_errors,
        "text_overlaps": overlaps,
        "linter_score": report.get("score"),
        "health": round(max(0.0, health), 4),
    }


def _load_model_callables(source: str) -> Dict[str, Any]:
    """Expose model functions to task checks that verify the physics.

    Goes through scintillate's own restricted loader, so anything callable here is
    something scintillate would really execute.
    """
    try:
        from scintillate.engines.params import load_model

        # load_model takes the whole spec and reads its "model" block.
        return load_model({"model": {"source": source}}, None) or {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def aggregate(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Collapse per-attempt rows into per-(model, task) and per-model summaries."""

    by_model_task: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in rows:
        by_model_task.setdefault((r["model"], r["task"]), []).append(r)

    cells: List[Dict[str, Any]] = []
    for (model, task), attempts in sorted(by_model_task.items()):
        qualities = [a["grade"]["quality"] for a in attempts]
        gate_pass = [1.0 if a["grade"]["gates_passed"] else 0.0 for a in attempts]
        cells.append(
            {
                "model": model,
                "task": task,
                "tier": attempts[0].get("tier", ""),
                "difficulty": attempts[0].get("difficulty", ""),
                "n": len(attempts),
                "quality_mean": _mean(qualities),
                "quality_stdev": _stdev(qualities),
                "quality_min": min(qualities) if qualities else 0.0,
                "quality_max": max(qualities) if qualities else 0.0,
                "gate_pass_rate": _mean(gate_pass),
                "geometry_mean": _mean([a["grade"]["geometry_score"] for a in attempts]),
                "task_mean": _mean([a["grade"]["task_score"] for a in attempts]),
                "invented_types_rate": _mean(
                    [1.0 if a["grade"]["unsupported_types"] else 0.0 for a in attempts]
                ),
                "latency_mean": _mean([a["cost"]["latency_s"] for a in attempts]),
                "usd_mean": _mean_opt([a["cost"]["usd"] for a in attempts]),
                "tokens_mean": _mean(
                    [a["cost"]["input_tokens"] + a["cost"]["output_tokens"] for a in attempts]
                ),
                "errors": [a["grade"]["error"] for a in attempts if a["grade"].get("error")],
                "gate_failures": _gate_failure_counts(attempts),
            }
        )

    by_model: Dict[str, List[Dict[str, Any]]] = {}
    for c in cells:
        by_model.setdefault(c["model"], []).append(c)

    summaries: List[Dict[str, Any]] = []
    for model, model_cells in by_model.items():
        model_rows = [r for r in rows if r["model"] == model]
        usd_values = [r["cost"]["usd"] for r in model_rows]
        priced = [u for u in usd_values if u is not None]
        summaries.append(
            {
                "model": model,
                "display": model_rows[0].get("display", model),
                "tier": model_rows[0].get("tier", ""),
                "n_attempts": len(model_rows),
                "quality_mean": _mean([c["quality_mean"] for c in model_cells]),
                "gate_pass_rate": _mean([c["gate_pass_rate"] for c in model_cells]),
                "invented_types_rate": _mean([c["invented_types_rate"] for c in model_cells]),
                "geometry_mean": _mean([c["geometry_mean"] for c in model_cells]),
                "task_mean": _mean([c["task_mean"] for c in model_cells]),
                "latency_mean": _mean([c["latency_mean"] for c in model_cells]),
                "usd_total": sum(priced) if priced else None,
                "usd_per_task": (sum(priced) / len(model_cells)) if priced else None,
                "priced": len(priced) == len(usd_values) and bool(priced),
                "by_difficulty": {
                    d: _mean([c["quality_mean"] for c in model_cells if c["difficulty"] == d])
                    for d in ("easy", "medium", "hard")
                    if any(c["difficulty"] == d for c in model_cells)
                },
                "error_rate": _mean(
                    [1.0 if r.get("call_error") else 0.0 for r in model_rows]
                ),
            }
        )

    summaries.sort(key=lambda s: s["quality_mean"], reverse=True)
    return {"cells": cells, "models": summaries}


def _gate_failure_counts(attempts: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for a in attempts:
        for gate in a["grade"]["gates"]:
            if gate["passed"] is False:
                counts[gate["name"]] = counts.get(gate["name"], 0) + 1
    return counts


def _mean(values: List[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def _mean_opt(values: List[Optional[float]]) -> Optional[float]:
    present = [v for v in values if v is not None]
    if not present or len(present) != len(values):
        return None
    return round(sum(present) / len(present), 8)


def _stdev(values: List[float]) -> float:
    import statistics

    if len(values) < 2:
        return 0.0
    return round(statistics.stdev(values), 4)
