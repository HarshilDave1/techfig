"""Prompt assembly and model-output parsing.

Frozen alongside the tasks: what the model is shown changes scores enormously,
so PROMPT_VERSION is recorded in every result row and runs with different
versions are flagged as incomparable in the report.

The model is a single-shot spec author: it sees the scintillate skill doc plus one
worked example and returns a file bundle. It does not get tool access and does
not iterate. That isolates "can this model author a correct spec" from "can
this model drive an agent loop", which is a separate question.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Tuple

from .tasks import Task

PROMPT_VERSION = "1.1.0"

REPO_ROOT = Path(__file__).resolve().parent.parent

# The worked example shipped to the model. Mirrors how the skill ships in
# practice: the spec doc plus one real, complete, parametric example.
EXAMPLE_DIR = REPO_ROOT / "examples" / "arc_thin_film"

SYSTEM_PROMPT = """\
You are a scientific figure author using scintillate, a code-first diagram toolkit.

You write JSON diagram specs and restricted-Python model code. You never write \
SVG, HTML or JavaScript by hand — scintillate renders those from your spec.

OUTPUT FORMAT (strict)

Return each file in its own fenced block, tagged with its filename:

```file:spec.json
{ ... }
```

```file:model.py
def example(x):
    return x * math.pi
```

Rules:
- Emit exactly the files requested — no more, no fewer.
- `spec.json` must be a single valid JSON object. No comments, no trailing commas.
- No prose outside the fenced blocks. No explanation. Files only.
"""


def _element_type_reference() -> str:
    """The authoritative element-type list, read from the linter at runtime.

    Sourced from code rather than hardcoded so the prompt cannot drift out of
    sync with what scintillate actually accepts.
    """
    from scintillate.engines.geo_linter import DIAGRAM_ELEMENT_TYPES

    return ", ".join(f"`{t}`" for t in sorted(DIAGRAM_ELEMENT_TYPES))


def _element_field_reference() -> str:
    """The per-type field table, lifted from scintillate's own sketch prompt.

    Hand-copying this table would guarantee drift: the benchmark would start
    penalising models for using fields scintillate had since added, or rewarding
    fields it had dropped. Extracting it at runtime keeps the benchmark
    measuring the model rather than the staleness of this file.
    """
    from scintillate.engines.sketch_interpreter import SKETCH_PROMPT

    start = SKETCH_PROMPT.find("## Available element types")
    end = SKETCH_PROMPT.find("## Coordinate system")
    if start == -1 or end == -1 or end <= start:
        # Degrade to the bare type list rather than shipping a silently
        # truncated reference.
        return "## Available element types\n\n" + _element_type_reference()
    return SKETCH_PROMPT[start:end].rstrip()


SCHEMA_BRIEF = """\
## Spec structure

```json
{
  "canvas": {"width": 900, "height": 520},
  "style": {"name": "nature"},
  "params":   [ ... optional, for parametric figures ... ],
  "model":    { "file": "model.py" },
  "elements": [ ... ],
  "connections": [ ... optional ... ]
}
```

## Coordinates

The origin is the **centre** of the canvas. A 900x520 canvas spans x in
[-450, +450] and y in [-260, +260]. `y` increases downward. Elements placed
outside that box are clipped.

`box`, `circle`, `diamond`, `ellipse`, `triangle` are positioned by their
**centre** (`x`, `y`) with size (`w`, `h` or `r`). `line` and `arrow` use
`x1`, `y1`, `x2`, `y2`. `callout` uses `x`, `y` for the label and
`anchor_x`, `anchor_y` for the point it indicates.

## Element types

Only these `type` values exist. Anything else is rejected outright:

{ELEMENT_TYPES}

There is no `rectangle`, `hexagon`, `pentagon`, `arc`, `mirror`, `lens`,
`laser`, `beamsplitter`, `connector`, `curve`, `label` or `group` type. Build
those out of the types above — a hexagon is a `polygon`, a rounded block is a
`box`, an optical component is a `box`/`circle`/`ellipse` with a `text` label,
a connector is an `arrow` or a `connections` entry.

{ELEMENT_FIELDS}

## The `plot` element

`plot` draws a framed set of axes with data series. It needs **both** blocks:
`series` drives the live interactive redraw, and `chart` drives the static SVG
render. Omitting `chart` makes the spec fail to render:

```json
{"type": "plot", "id": "resp", "x": 220, "y": -40, "w": 380, "h": 250,
 "xlabel": "Wavelength (nm)", "ylabel": "Reflectance",
 "xlim": [400, 800], "ylim": [0, 0.1],
 "series": [{"x": "{{ sweep(n1, d, 400, 800, 50)[0] }}",
             "y": "{{ sweep(n1, d, 400, 800, 50)[1] }}",
             "label": "R(lambda)"}],
 "chart": {"type": "line",
           "data": {"x": "{{ sweep(n1, d, 400, 800, 50)[0] }}",
                    "y": "{{ sweep(n1, d, 400, 800, 50)[1] }}"},
           "x_col": "x", "y_col": "y", "title": "R(lambda)"}}
```

A bound series calls a model function returning `[xs, ys]` — two parallel
lists, not a list of points.

## The `readout` element

A readout shows a live computed number. Note `expr` is a **bare expression
with no `{{ }}` wrapper** — it is already an expression field:

```json
{"type": "readout", "id": "r1", "x": 220, "y": 150,
 "expr": "f_cutoff(R, C)", "format": ".1f",
 "label": "Cutoff frequency", "unit": "Hz", "font_size": 14}
```

`format` is a Python format spec (`.2f`, `.4f`, `.1e`, `d`). An optional
`verdict` adds a pass/fail label:
`"verdict": {"expr": "R_arc(n1, d, lam) < 0.01", "true": "below 1 %", "false": "above 1 %"}`

## Parametric specs

`params` declares controls:

```json
{"name": "d", "min": 50, "max": 200, "step": 1, "value": 100,
 "label": "Thickness", "unit": "nm"}
```

A discrete control uses `"kind": "state"` with `"options": ["a", "b"]`.

Any string field may be an expression: `"{{ d * 2 }}"`. If the whole string is
a single `{{...}}` it resolves to a number or list; otherwise it interpolates
into text: `"d = {{ d }} nm"`.

`visible_when` takes an expression to show/hide an element conditionally.

## Model code

`model.py` exposes functions to expressions by name — `{{ R(n1, d, lam) }}`
calls `def R(n1, d, lam)`.

Model code runs under a **restricted AST subset** and is transpiled to
JavaScript, then cross-checked numerically against Python. Therefore:

- **Write no import statements at all.** `math` is already bound in the model
  namespace. `import math` is rejected and fails the whole spec. Just call
  `math.pi`, `math.sqrt`, `math.cos`, `math.log10`, `math.atan2` directly.
- Allowed `math` names (exhaustive — anything else fails the spec):
  {MATH_NAMES}. There is no `math.radians`/`math.degrees`; write
  `x * math.pi / 180` instead.
- Also available without import: `abs`, `min`, `max`, `round`, `len`, `sum`.
- Allowed syntax: arithmetic, comparisons, `if`/`else`, assignment, bounded
  `for i in range(n)` loops, list building via `.append`, and `return`.
- Rejected: every import (including `numpy`), attribute access on anything
  other than `math` and lists, dunder names, comprehensions, f-strings,
  classes, decorators, `try`, `while`, lambdas.
- Return plain floats. A function used in a numeric binding must not return a
  dict, tuple or string. (A function returning `[xs, ys]` is fine for `plot`
  data.)

Parity is checked by sampling each function over its arguments' declared param
ranges. A function taking an argument that is **not** a declared param (a
physical constant, a sample count) cannot be sampled, so give those arguments
explicit ranges in `model.verify`:

```json
"model": {
  "file": "model.py",
  "verify": {
    "f_observed": {"c": [300, 1500]},
    "sweep_vsrc": {"c": [300, 1500], "n": [10, 40]}
  }
}
```
"""


def _read_example() -> Tuple[str, str]:
    """(spec.json, model.py) of the worked example, or empty strings."""
    spec_path = EXAMPLE_DIR / "spec.json"
    model_path = EXAMPLE_DIR / "model.py"
    spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    model_text = model_path.read_text(encoding="utf-8") if model_path.is_file() else ""
    return spec_text, model_text


def _compact_example(spec_text: str, max_elements: int = 6) -> str:
    """Trim the example spec so it teaches shape without dominating the prompt."""
    try:
        spec = json.loads(spec_text)
    except Exception:
        return spec_text
    els = spec.get("elements")
    if isinstance(els, list) and len(els) > max_elements:
        spec["elements"] = els[:max_elements]
        spec["_elements_truncated"] = f"{len(els) - max_elements} more elements omitted"
    return json.dumps(spec, indent=2, ensure_ascii=False)


def _math_name_reference() -> str:
    """Allowed ``math.*`` names, read from the transpiler at runtime.

    A hand-copied list advertised radians/degrees/sinh etc., which the
    transpiler rejects -- models were failed for following the prompt.
    """
    from scintillate.engines import model_transpile as mt

    names = sorted(set(mt._MATH_FUNCS) | set(mt._MATH_CONST))
    return "`" + " ".join(names) + "`"


def build_messages(task: Task) -> List[Dict[str, str]]:
    """Assemble the chat messages for one task. Deterministic."""
    spec_text, model_text = _read_example()

    reference = SCHEMA_BRIEF.replace("{ELEMENT_TYPES}", _element_type_reference())
    reference = reference.replace("{ELEMENT_FIELDS}", _element_field_reference())
    reference = reference.replace("{MATH_NAMES}", _math_name_reference())

    example_block = ""
    if spec_text:
        example_block = (
            "## Worked example\n\n"
            "A complete parametric spec for an anti-reflective coating "
            "(elements trimmed for brevity):\n\n"
            "```json\n" + _compact_example(spec_text) + "\n```\n"
        )
        if model_text:
            example_block += (
                "\nIts model module:\n\n```python\n" + model_text.strip() + "\n```\n"
            )

    files_line = ", ".join(f"`{f}`" for f in task.required_files)

    user = (
        f"# scintillate reference\n\n{reference}\n\n"
        f"{example_block}\n"
        "---\n\n"
        f"# Your task\n\n{task.prompt}\n\n"
        f"Emit exactly these files, each in its own ```file:NAME fenced block: {files_line}\n"
        "Output the files and nothing else."
    )

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


# ---------------------------------------------------------------------------
# Parsing model output back into files
# ---------------------------------------------------------------------------

# Primary form: ```file:spec.json
_FILE_FENCE = re.compile(
    r"```[ \t]*file[:=][ \t]*([A-Za-z0-9_.\-/]+)[^\n]*\n(.*?)```",
    re.DOTALL,
)

# Tolerated variants models drift into, e.g. ```json spec.json or ```python model.py
_TAGGED_FENCE = re.compile(
    r"```[ \t]*(?:json|python|py|markdown|md)?[ \t]+([A-Za-z0-9_\-]+\.(?:json|py|md))[^\n]*\n(.*?)```",
    re.DOTALL,
)

# Last resort: a bare language-tagged fence, mapped onto the expected filename.
_BARE_FENCE = re.compile(r"```[ \t]*(json|python|py|markdown|md)[ \t]*\n(.*?)```", re.DOTALL)

_LANG_TO_EXT = {"json": ".json", "python": ".py", "py": ".py", "markdown": ".md", "md": ".md"}


def parse_files(text: str, required: tuple) -> Tuple[Dict[str, str], List[str]]:
    """Extract the emitted file bundle from raw model output.

    Lenient by design: the benchmark measures figure authoring, not fence
    punctuation. Every fallback used is recorded so lenience stays visible
    rather than silently inflating scores.

    Returns ``(files, notes)``.
    """
    files: Dict[str, str] = {}
    notes: List[str] = []

    for name, body in _FILE_FENCE.findall(text):
        files.setdefault(Path(name).name, body.strip())

    if not files:
        for name, body in _TAGGED_FENCE.findall(text):
            files.setdefault(Path(name).name, body.strip())
        if files:
            notes.append("parsed via tagged-fence fallback (filename after language tag)")

    missing = [f for f in required if f not in files]
    if missing:
        bare = _BARE_FENCE.findall(text)
        for lang, body in bare:
            ext = _LANG_TO_EXT[lang]
            target = next((m for m in missing if m.endswith(ext) and m not in files), None)
            if target:
                files[target] = body.strip()
                notes.append(f"recovered {target} from an untagged ```{lang} fence")
                missing = [f for f in required if f not in files]

    # A single required JSON file and raw JSON with no fence at all.
    if not files and len(required) == 1 and required[0].endswith(".json"):
        stripped = text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            files[required[0]] = stripped
            notes.append("recovered spec from unfenced raw JSON")

    extra = sorted(set(files) - set(required))
    if extra:
        notes.append(f"emitted unrequested file(s): {', '.join(extra)}")

    return files, notes
