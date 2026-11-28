"""Frozen benchmark task definitions.

Each task is a prompt plus the ground truth needed to grade the result
without an LLM judge. Tasks are FROZEN: editing a prompt or a check
invalidates comparison with older runs, so bump HARNESS_VERSION when you do.

Difficulty tiers exist so the three model tiers separate. If every task is
easy, cheap and expensive models score the same and the benchmark is useless.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

# A check receives the grading context and returns True/False.
# Context keys: spec, resolved_spec, svg, html, files, model_source
Check = Callable[[Dict[str, Any]], bool]


@dataclass(frozen=True)
class Task:
    """One benchmark task."""

    id: str
    difficulty: str  # "easy" | "medium" | "hard"
    kind: str  # "static" | "parametric" | "interactive" | "explainer"
    prompt: str
    required_files: tuple  # files the model must emit
    checks: tuple  # ((name, weight, fn), ...) task-specific correctness
    # A trap task is phrased to tempt an element type scintillate does not support.
    # It measures whether a model invents schema rather than reading it.
    trap: bool = False
    notes: str = ""

    @property
    def check_names(self) -> List[str]:
        return [name for name, _, _ in self.checks]


# ---------------------------------------------------------------------------
# Check helpers
# ---------------------------------------------------------------------------


def _elements(ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    spec = ctx.get("spec") or {}
    els = spec.get("elements")
    return [e for e in els if isinstance(e, dict)] if isinstance(els, list) else []


def _all_text(ctx: Dict[str, Any]) -> str:
    """Every string a reader would see, from the spec and the rendered SVG."""
    parts: List[str] = []
    for el in _elements(ctx):
        for key in ("text", "label", "title"):
            val = el.get(key)
            if isinstance(val, str):
                parts.append(val)
        entries = el.get("entries")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("label"), str):
                    parts.append(entry["label"])
    for conn in (ctx.get("spec") or {}).get("connections", []) or []:
        if isinstance(conn, dict) and isinstance(conn.get("label"), str):
            parts.append(conn["label"])
    parts.append(ctx.get("svg") or "")
    return "\n".join(parts)


def mentions(*patterns: str, count: int = 0) -> Check:
    """At least ``count or len(patterns)`` of the regexes appear in the figure text."""
    need = count or len(patterns)
    compiled = [re.compile(p, re.IGNORECASE) for p in patterns]

    def check(ctx: Dict[str, Any]) -> bool:
        text = _all_text(ctx)
        return sum(1 for rx in compiled if rx.search(text)) >= need

    return check


def min_elements(n: int) -> Check:
    return lambda ctx: len(_elements(ctx)) >= n


def min_of_type(type_name: str, n: int) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        return sum(1 for e in _elements(ctx) if e.get("type") == type_name) >= n

    return check


def min_of_types(type_names: tuple, n: int) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        return sum(1 for e in _elements(ctx) if e.get("type") in type_names) >= n

    return check


def min_connectors(n: int) -> Check:
    """Arrow/line elements plus top-level ``connections`` entries.

    ``connections`` is the idiomatic way to wire elements in scintillate; counting
    only arrow/line elements failed every model that used it (harness 1.0.0 bug).
    """

    def check(ctx: Dict[str, Any]) -> bool:
        els = sum(1 for e in _elements(ctx) if e.get("type") in ("arrow", "line"))
        conns = (ctx.get("spec") or {}).get("connections") or []
        conns = sum(1 for c in conns if isinstance(c, dict)) if isinstance(conns, list) else 0
        return els + conns >= n

    return check


def min_params(n: int, kind: Optional[str] = None) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        params = (ctx.get("spec") or {}).get("params") or []
        if not isinstance(params, list):
            return False
        pool = [p for p in params if isinstance(p, dict)]
        if kind is not None:
            pool = [p for p in pool if p.get("kind", "range") == kind]
        return len(pool) >= n

    return check


def min_bindings(n: int) -> Check:
    """At least n distinct ``{{expr}}`` bindings resolved successfully."""

    def check(ctx: Dict[str, Any]) -> bool:
        return len(ctx.get("bindings") or []) >= n

    return check


def model_defines(*fn_names: str) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        src = ctx.get("model_source") or ""
        return all(re.search(rf"^\s*def\s+{re.escape(n)}\s*\(", src, re.M) for n in fn_names)

    return check


def model_uses_binding() -> Check:
    """The figure actually calls a model function somewhere.

    Covers both `{{expr}}` bindings and the bare-expression fields
    (`readout.expr`, `verdict.expr`, `visible_when`) that never appear in the
    resolved binding list — a model wired in only through a readout is still
    wired in.
    """

    def check(ctx: Dict[str, Any]) -> bool:
        src = ctx.get("model_source") or ""
        fns = re.findall(r"^\s*def\s+(\w+)\s*\(", src, re.M)
        if not fns:
            return False
        pool = [b.get("expr", "") for b in (ctx.get("bindings") or [])]
        pool.extend(_expression_fields(ctx.get("spec") or {}))
        blob = " ".join(pool)
        return any(re.search(rf"\b{re.escape(fn)}\s*\(", blob) for fn in fns)

    return check


def _expression_fields(node: Any) -> List[str]:
    """Every string in the spec that scintillate evaluates as an expression."""
    found: List[str] = []
    if isinstance(node, dict):
        for key, val in node.items():
            if key in ("expr", "visible_when") and isinstance(val, str):
                found.append(val)
            else:
                found.extend(_expression_fields(val))
    elif isinstance(node, list):
        for item in node:
            found.extend(_expression_fields(item))
    elif isinstance(node, str) and "{{" in node:
        found.append(node)
    return found


def canvas_aspect(lo: float, hi: float) -> Check:
    """Canvas is a sane figure shape, not a sliver or an unusable square."""

    def check(ctx: Dict[str, Any]) -> bool:
        canvas = (ctx.get("spec") or {}).get("canvas") or {}
        try:
            w = float(canvas.get("width"))
            h = float(canvas.get("height"))
        except (TypeError, ValueError):
            return False
        if w <= 0 or h <= 0:
            return False
        return lo <= (w / h) <= hi

    return check


def elements_within_canvas(min_fraction: float = 0.95) -> Check:
    """Most elements sit inside the canvas box.

    Canvas coordinates are centred on the origin, so the valid range is
    [-w/2, +w/2] x [-h/2, +h/2] (see the centred-origin fix in commit 1839a4a).
    """

    def check(ctx: Dict[str, Any]) -> bool:
        spec = ctx.get("spec") or {}
        canvas = spec.get("canvas") or {}
        try:
            half_w = float(canvas.get("width")) / 2.0
            half_h = float(canvas.get("height")) / 2.0
        except (TypeError, ValueError):
            return False
        els = _elements(ctx)
        if not els:
            return False
        inside = 0
        counted = 0
        for el in els:
            xs, ys = [], []
            for xk, yk in (("x", "y"), ("x1", "y1"), ("x2", "y2"), ("anchor_x", "anchor_y")):
                if _num(el.get(xk)) is not None and _num(el.get(yk)) is not None:
                    xs.append(_num(el.get(xk)))
                    ys.append(_num(el.get(yk)))
            if not xs:
                continue
            counted += 1
            hw = (_num(el.get("w")) or 0) / 2.0
            hh = (_num(el.get("h")) or 0) / 2.0
            if all(-half_w <= x - hw and x + hw <= half_w for x in xs) and all(
                -half_h <= y - hh and y + hh <= half_h for y in ys
            ):
                inside += 1
        if counted == 0:
            return False
        return (inside / counted) >= min_fraction

    return check


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return float(v)


def distinct_fills(n: int) -> Check:
    """The figure distinguishes materials/stages by colour, not by label alone."""

    def check(ctx: Dict[str, Any]) -> bool:
        colors = set()
        for el in _elements(ctx):
            col = el.get("color")
            if isinstance(col, str) and col.strip():
                colors.add(col.strip().lower())
        return len(colors) >= n

    return check


def has_readout(n: int = 1) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        count = sum(1 for e in _elements(ctx) if e.get("type") == "readout")
        if count >= n:
            return True
        html = ctx.get("html") or ""
        return html.count("tf-readout") + html.count("tf-value") >= n

    return check


def html_contains(*patterns: str) -> Check:
    compiled = [re.compile(p, re.IGNORECASE) for p in patterns]

    def check(ctx: Dict[str, Any]) -> bool:
        html = ctx.get("html") or ""
        return all(rx.search(html) for rx in compiled)

    return check


def markdown_sections(n: int) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        md = (ctx.get("files") or {}).get("explainer.md") or ""
        return len(re.findall(r"^#{1,3}\s+\S", md, re.M)) >= n

    return check


def markdown_embeds_figure(n: int = 1) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        md = (ctx.get("files") or {}).get("explainer.md") or ""
        return len(re.findall(r"^```(?:scintillate|techfig)\b", md, re.M)) >= n

    return check


def markdown_front_matter(*keys: str) -> Check:
    def check(ctx: Dict[str, Any]) -> bool:
        md = (ctx.get("files") or {}).get("explainer.md") or ""
        m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", md, re.DOTALL)
        if not m:
            return False
        block = m.group(1)
        return all(re.search(rf"^{re.escape(k)}\s*:", block, re.M) for k in keys)

    return check


def no_placeholder_text() -> Check:
    """Catches TODO/lorem/'Label 1' filler that renders but says nothing."""
    bad = re.compile(r"\b(lorem ipsum|TODO|FIXME|placeholder|your text here|label \d+|text \d+)\b", re.I)

    def check(ctx: Dict[str, Any]) -> bool:
        return not bad.search(_all_text(ctx))

    return check


# ---------------------------------------------------------------------------
# Shared prompt scaffolding
# ---------------------------------------------------------------------------

_STATIC_TAIL = (
    "Return the complete diagram spec as `spec.json`. Use only element types "
    "that the scintillate schema documents."
)


# ---------------------------------------------------------------------------
# The suite
# ---------------------------------------------------------------------------

TASKS: List[Task] = [
    # ---------------------------------------------------------------- easy
    Task(
        id="flow_photolith",
        difficulty="easy",
        kind="static",
        prompt=(
            "Draw a process flowchart of photolithography with exactly five sequential "
            "stages: substrate clean, photoresist spin-coat, UV exposure through a mask, "
            "development, and etch. Give each stage a labelled box, connect the stages "
            "left-to-right with arrows, and add a figure title. Colour-code the stages so "
            "wet chemistry steps are visually distinct from optical steps.\n\n" + _STATIC_TAIL
        ),
        required_files=("spec.json",),
        checks=(
            ("five_stage_boxes", 2.0, min_of_type("box", 5)),
            ("stages_connected", 2.0, min_connectors(4)),
            ("stage_names", 3.0, mentions(
                r"clean", r"resist|coat|spin", r"expos|uv|mask", r"develop", r"etch", count=5,
            )),
            ("has_title", 1.0, mentions(r"lithograph|photolith")),
            ("colour_coded", 1.0, distinct_fills(2)),
            ("no_filler", 1.0, no_placeholder_text()),
            ("fits_canvas", 1.0, elements_within_canvas(0.95)),
            ("sane_aspect", 1.0, canvas_aspect(0.8, 4.0)),
        ),
        notes="Baseline competence. Every tier should clear this; if not, the model is unusable.",
    ),
    Task(
        id="stack_oled",
        difficulty="easy",
        kind="static",
        prompt=(
            "Draw a labelled cross-section of an OLED device stack, bottom to top: glass "
            "substrate, ITO anode, hole-transport layer, emissive layer, electron-transport "
            "layer, and aluminium cathode. Stack the layers vertically with realistic "
            "relative thicknesses (the transport and emissive layers are far thinner than "
            "the substrate). Add a legend keying each material to its colour, and an arrow "
            "showing light emission escaping through the glass.\n\n" + _STATIC_TAIL
        ),
        required_files=("spec.json",),
        checks=(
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
        notes="Tests ordered layout + legend construction.",
    ),
    # -------------------------------------------------------------- medium
    Task(
        id="bench_michelson",
        difficulty="medium",
        kind="static",
        prompt=(
            "Draw an optical bench schematic of a Michelson interferometer: a laser source, "
            "a 50/50 beamsplitter at 45 degrees, two end mirrors on perpendicular arms, a "
            "compensator plate, and a detector. Show the beam paths as lines between "
            "components, mark the two arm lengths L1 and L2 with dimension callouts, and "
            "label every component.\n\n" + _STATIC_TAIL
        ),
        required_files=("spec.json",),
        checks=(
            ("components_present", 3.0, mentions(
                r"laser|source", r"beam\s*splitter|beamsplitter|\bBS\b", r"mirror",
                r"compensat", r"detector|photodiode", count=5,
            )),
            ("arm_labels", 2.0, mentions(r"L1|L₁|arm\s*1", r"L2|L₂|arm\s*2", count=2)),
            ("beam_paths", 2.0, min_of_types(("line", "arrow", "path"), 4)),
            ("uses_callouts", 1.0, min_of_types(("callout", "text"), 2)),
            ("perpendicular_arms", 1.5, lambda ctx: _has_perpendicular_arms(ctx)),
            ("no_filler", 1.0, no_placeholder_text()),
            ("fits_canvas", 1.0, elements_within_canvas(0.9)),
        ),
        trap=True,
        notes=(
            "Trap: 'beamsplitter', 'mirror', 'laser' read like element types. scintillate has "
            "no such types — a model that invents them fails the schema gate."
        ),
    ),
    Task(
        id="trap_lattice",
        difficulty="medium",
        kind="static",
        prompt=(
            "Draw the hexagonal unit cell of a 2D graphene lattice: a hexagon of six carbon "
            "atoms drawn as small circles joined by bonds, the two lattice vectors a1 and a2 "
            "drawn as arrows from a shared origin, and the two-atom basis (A and B "
            "sublattices) distinguished by colour. Annotate the carbon-carbon bond length "
            "as 0.142 nm.\n\n" + _STATIC_TAIL
        ),
        required_files=("spec.json",),
        checks=(
            ("six_atoms", 2.0, min_of_type("circle", 6)),
            ("bonds_drawn", 2.0, min_of_types(("line", "path", "polygon"), 6)),
            ("lattice_vectors", 2.0, min_of_type("arrow", 2)),
            ("vector_labels", 1.5, mentions(r"a1|a₁", r"a2|a₂", count=2)),
            ("sublattices", 1.5, mentions(r"\bA\b.*sublatt|sublatt.*\bA\b|A sub", r"\bB\b", count=1)),
            ("bond_length", 1.0, mentions(r"0\.142|142\s*pm|1\.42")),
            ("two_colours", 1.0, distinct_fills(2)),
            ("fits_canvas", 1.0, elements_within_canvas(0.9)),
        ),
        trap=True,
        notes=(
            "Trap: 'hexagon' is not a scintillate element type (polygon is). The natural "
            "wording pulls hard toward inventing one."
        ),
    ),
    Task(
        id="param_beam",
        difficulty="medium",
        kind="parametric",
        prompt=(
            "Build a PARAMETRIC scintillate spec for a cantilever beam under an end load.\n\n"
            "Declare three range parameters: beam length L (0.5-3.0 m, default 1.5), applied "
            "tip load F (10-500 N, default 100), and beam thickness t (5-40 mm, default 20). "
            "Draw a side view: a fixed wall on the left, the beam extending right, and a "
            "downward load arrow at the tip.\n\n"
            "The beam's drawn length and thickness, and the load arrow's position, must be "
            "bound to the parameters with `{{expr}}` bindings so the figure updates when a "
            "slider moves. Label the beam with its live length and the arrow with its live "
            "force value.\n\n"
            "Return `spec.json`."
        ),
        required_files=("spec.json",),
        checks=(
            ("three_params", 2.0, min_params(3, kind="range")),
            ("param_names", 1.5, lambda ctx: _has_param_names(ctx, ("L", "F", "t"))),
            ("geometry_bound", 3.0, min_bindings(3)),
            ("live_labels", 2.0, lambda ctx: _has_text_binding(ctx)),
            ("wall_and_beam", 1.5, min_of_type("box", 2)),
            ("load_arrow", 1.0, min_of_type("arrow", 1)),
            ("fits_canvas", 1.0, elements_within_canvas(0.9)),
        ),
        notes="First real parametric test: does the model bind geometry or just hardcode it?",
    ),
    # ---------------------------------------------------------------- hard
    Task(
        id="model_rc",
        difficulty="hard",
        kind="parametric",
        prompt=(
            "Build a parametric scintillate spec for an RC low-pass filter, with a Python model.\n\n"
            "Emit two files:\n"
            "- `model.py` defining `f_cutoff(R, C)` returning the -3 dB corner frequency in "
            "Hz, `gain_db(R, C, f)` returning the magnitude response in dB, and "
            "`phase_deg(R, C, f)` returning the phase shift in degrees.\n"
            "- `spec.json` with range parameters R (100-100000 ohm, default 1000), C "
            "(1e-9 to 1e-6 F, default 1e-7), and f (10-1000000 Hz, default 1000); a `model` "
            "block pointing at `model.py`; a circuit schematic (source, resistor, capacitor, "
            "ground) drawn with boxes and lines; and `readout` elements showing the live "
            "cutoff frequency, gain and phase.\n\n"
            "The model must use only arithmetic and the `math` module — no imports beyond "
            "`math`, no attribute access on arbitrary objects. It is cross-checked against a "
            "JavaScript transpilation, so it must be numerically exact under that "
            "restriction."
        ),
        required_files=("spec.json", "model.py"),
        checks=(
            ("model_functions", 3.0, model_defines("f_cutoff", "gain_db", "phase_deg")),
            ("three_params", 2.0, min_params(3, kind="range")),
            ("param_names", 1.0, lambda ctx: _has_param_names(ctx, ("R", "C", "f"))),
            ("readouts", 2.5, has_readout(3)),
            ("model_wired_in", 3.0, model_uses_binding()),
            ("schematic_drawn", 1.5, min_of_types(("box", "line", "path"), 5)),
            ("cutoff_correct", 3.0, lambda ctx: _rc_cutoff_correct(ctx)),
        ),
        notes=(
            "The hard discriminator. Requires restricted-Python discipline, Python/JS "
            "parity, and physics that is numerically checkable."
        ),
    ),
    Task(
        id="interactive_doppler",
        difficulty="hard",
        kind="interactive",
        prompt=(
            "Build an interactive scintillate widget explaining the acoustic Doppler effect.\n\n"
            "Emit `model.py` and `spec.json`.\n\n"
            "`model.py` defines `f_observed(f_src, v_src, v_obs, c)` implementing the general "
            "Doppler formula for a source and observer moving along the same line, and "
            "`shift_percent(f_src, v_src, v_obs, c)`.\n\n"
            "`spec.json` declares range parameters `f_src` (100-2000 Hz, default 440), "
            "`v_src` (-100 to 100 m/s, default 30), `v_obs` (-100 to 100 m/s, default 0), and "
            "a `state` parameter `medium` with options `air` and `water`. It draws a moving "
            "source, a stationary observer, and compressed/expanded wavefronts as circles "
            "whose radii are bound to the parameters. Include a `plot` element of observed "
            "frequency against source velocity, and `readout` elements for the observed "
            "frequency and the percentage shift.\n\n"
            "Every slider must visibly change the figure — no inert controls."
        ),
        required_files=("spec.json", "model.py"),
        checks=(
            ("model_functions", 2.5, model_defines("f_observed", "shift_percent")),
            ("state_param", 2.0, min_params(1, kind="state")),
            ("range_params", 1.5, min_params(3, kind="range")),
            ("wavefronts", 2.0, min_of_type("circle", 3)),
            ("has_plot", 2.5, min_of_type("plot", 1)),
            ("readouts", 2.0, has_readout(2)),
            ("model_wired_in", 2.5, model_uses_binding()),
            ("controls_rendered", 1.5, html_contains(r"tf-control|<input[^>]+type=[\"']range")),
        ),
        notes="Only task where the HTML linter runs. Catches inert controls and JS errors.",
    ),
    Task(
        id="explain_bandgap",
        difficulty="hard",
        kind="explainer",
        prompt=(
            "Write a short interactive explainer on direct vs indirect semiconductor "
            "band gaps, aimed at a first-year graduate student.\n\n"
            "Emit two files:\n"
            "- `explainer.md`: YAML front-matter with `title` and `status`, then at least "
            "three sections (`#` headings) covering the E-k picture, why indirect gaps need "
            "a phonon, and the consequence for light emission. Embed the figure with a "
            "fenced block:\n"
            "```scintillate\\nfile: spec.json\\n```\n"
            "followed by a `Caption:` line.\n"
            "- `spec.json`: a parametric E-k band diagram with a range parameter `Eg` "
            "(0.5-3.0 eV, default 1.12) and a `state` parameter `material` with options "
            "`silicon` and `gallium arsenide`. Draw the valence and conduction bands as "
            "curves, mark the gap, and bind the conduction band offset to `Eg`.\n\n"
            "Prose must be substantive physics, not filler."
        ),
        required_files=("explainer.md", "spec.json"),
        checks=(
            ("front_matter", 2.0, markdown_front_matter("title")),
            ("three_sections", 2.0, markdown_sections(3)),
            ("embeds_figure", 2.5, markdown_embeds_figure(1)),
            ("eg_param", 2.0, lambda ctx: _has_param_names(ctx, ("Eg",))),
            ("material_state", 1.5, min_params(1, kind="state")),
            ("bands_drawn", 2.0, min_of_types(("path", "plot", "line"), 2)),
            ("physics_terms", 2.0, lambda ctx: _explainer_mentions(
                ctx, r"phonon", r"momentum|\bk\b-space|wavevector", r"conduction", r"valence",
            )),
            ("gap_bound", 2.0, min_bindings(1)),
        ),
        notes="Tests long-form generation + parametric spec together.",
    ),
]


# ---------------------------------------------------------------------------
# Checks needing more than a one-liner
# ---------------------------------------------------------------------------


def _has_param_names(ctx: Dict[str, Any], names: tuple) -> bool:
    params = (ctx.get("spec") or {}).get("params") or []
    if not isinstance(params, list):
        return False
    declared = {
        str(p.get("name", "")).strip().lower()
        for p in params
        if isinstance(p, dict)
    }
    return all(n.lower() in declared for n in names)


def _has_text_binding(ctx: Dict[str, Any]) -> bool:
    """A binding writes into visible text, not only into geometry."""
    for b in ctx.get("bindings") or []:
        if b.get("kind") == "text":
            return True
        path = b.get("path") or []
        if any(str(p) in ("text", "label", "title") for p in path):
            return True
    return False


def _has_perpendicular_arms(ctx: Dict[str, Any]) -> bool:
    """At least one horizontal and one vertical beam segment — a real L geometry."""
    horizontal = vertical = False
    for el in _elements(ctx):
        if el.get("type") not in ("line", "arrow"):
            continue
        x1, y1 = _num(el.get("x1")), _num(el.get("y1"))
        x2, y2 = _num(el.get("x2")), _num(el.get("y2"))
        if None in (x1, y1, x2, y2):
            continue
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if dx > 20 and dy < dx * 0.25:
            horizontal = True
        if dy > 20 and dx < dy * 0.25:
            vertical = True
    return horizontal and vertical


def _rc_cutoff_correct(ctx: Dict[str, Any]) -> bool:
    """f_cutoff must actually be 1/(2*pi*R*C), not a plausible-looking invention.

    This is the check that separates 'produced a spec that renders' from
    'produced a spec that is right'.
    """
    fns = ctx.get("model_callables") or {}
    fn = fns.get("f_cutoff")
    if fn is None:
        return False
    for r, c in ((1000.0, 1e-7), (4700.0, 2.2e-8), (100.0, 1e-6)):
        expected = 1.0 / (2.0 * math.pi * r * c)
        try:
            got = float(fn(r, c))
        except Exception:
            return False
        if not math.isfinite(got) or abs(got - expected) > max(1e-6, expected * 1e-6):
            return False
    return True


def _explainer_mentions(ctx: Dict[str, Any], *patterns: str) -> bool:
    md = (ctx.get("files") or {}).get("explainer.md") or ""
    return all(re.search(p, md, re.IGNORECASE) for p in patterns)


# ---------------------------------------------------------------------------

TASKS_BY_ID: Dict[str, Task] = {t.id: t for t in TASKS}


def select_tasks(ids: Optional[List[str]] = None, difficulty: Optional[str] = None) -> List[Task]:
    """Filter the suite by explicit ids and/or difficulty."""
    pool = TASKS
    if ids:
        missing = [i for i in ids if i not in TASKS_BY_ID]
        if missing:
            raise SystemExit(f"unknown task id(s): {', '.join(missing)}")
        pool = [TASKS_BY_ID[i] for i in ids]
    if difficulty:
        pool = [t for t in pool if t.difficulty == difficulty]
    return list(pool)


def max_check_weight(task: Task) -> float:
    return sum(w for _, w, _ in task.checks) or 1.0
