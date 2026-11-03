# TechFig: technical graphic toolkit

Code-first figures for research. Outputs are editable files (SVG, PNG/PDF charts, `.pptx`, TikZ), not baked pixels.

## What it produces

- **SVG diagrams**: open in Inkscape; every node and label is editable
- **matplotlib/seaborn figures**: SVG, PNG, or PDF with journal style presets
- **PowerPoint decks**: real `.pptx` with layouts and speaker notes
- **LaTeX/TikZ**: `.tex` for paper inclusion
- **Sketch → diagram**: vision model → geometric JSON → clean SVG

## Architecture

```
Engine layer (pure Python, no AI)  →  Agent layer (LLM workflow)  →  CLI
```

Engines are ordinary Python functions: structured input in, files out. The optional AI layer maps natural language onto those calls.

### Sketch-to-diagram flow

```
Image → LLM vision (sketch prompt) → JSON spec → diagram engine → editable SVG
```

1. Send the image plus `get_sketch_prompt` output to a vision model (Claude, GPT-4V, …).
2. Pass the JSON to `reconstruct_diagram` for a clean SVG.

## Installation

```bash
pip install techfig              # base (charts, diagrams, slides, TikZ)
pip install "techfig[interactive]" # + Plotly interactive charts
pip install "techfig[animation]" # + Matplotlib physics animations

# Manim diagram animations need system Cairo and FFMPEG.
```

Developers can clone and use `uv`:

```bash
git clone https://github.com/harshil/techfig.git
cd techfig
uv sync
```

## Quick start

```bash
techfig chart --data results.csv --type bar --style nature -o fig1.svg

# Diagram from JSON
techfig diagram --input nodes.json -o flow.svg

# Sketch photo → diagram SVG
techfig sketch whiteboard_sketch.jpg -o diagram.svg

# Reconstruct from vision JSON
techfig reconstruct spec.json -o diagram.svg

# Built-in template
techfig reconstruct techfig/templates/optical_bench.json -o optical_bench.svg --pretty

# Optional "pretty" 3D image pass
techfig reconstruct spec.json -o diagram.svg --pretty --pretty-model openai/dall-e-3

# Print the vision system prompt for sketch interpretation
techfig prompt

# Slides from JSON
techfig slides --input outline.json -o talk.pptx

# LaTeX/TikZ export
techfig tikz --mode chart --data results.csv --chart-type bar -o fig.tex

# Batch from a manifest
techfig batch --input manifest.yaml

# List style presets
techfig styles

# Interactive HTML widget from a parametric diagram spec
techfig interactive spec.json -o widget.html

# Cross-check model functions (Python vs Node)
techfig verify-model spec.json

# Explainer page from markdown + diagram specs
techfig explain explainer.md -o page.html

# Validate interactive HTML (inert controls, overlaps, runtime errors)
techfig critique --html widget.html
```

## Command reference

| Command | Usage | Description |
| --- | --- | --- |
| `chart` | `techfig chart --data <file> --type <type> -o <out>` | Statistical charts (SVG, PNG, or interactive Plotly) |
| `diagram` | `techfig diagram --input <nodes.json> -o <out>` | Structural node-and-edge diagrams |
| `reconstruct` | `techfig reconstruct <spec.json> -o <out.svg>` | Clean SVG from diagram spec JSON |
| `interactive` | `techfig interactive <spec.json> -o <out.html> [--title <t>]` | Self-contained HTML widget with live slider bindings |
| `verify-model` | `techfig verify-model <spec.json> [--samples <N>]` | Cross-check model functions between Python and Node |
| `explain` | `techfig explain <doc.md> -o <out.html>` | Standalone interactive explainer from markdown |
| `critique` | `techfig critique --input <spec.json> --svg-output <out.svg> [--fix]` | Deterministic SVG geometric critique (alignment, overlaps, layout) |
| `critique --html` | `techfig critique --html <widget.html> [--json]` | Playwright checks: inert controls, readouts, text collision |
| `slides` | `techfig slides --input <slides.json> -o <out.pptx>` | PowerPoint presentations |
| `tikz` | `techfig tikz --mode [chart\|diagram] ... -o <out.tex>` | Charts or diagrams to LaTeX/TikZ |
| `sketch` | `techfig sketch <image> -o <out.svg>` | Whiteboard/paper sketch → clean SVG |
| `animate` | `techfig animate <spec.json> -o <out.mp4>` | Diagram animation via Manim |
| `animate-svg` | `techfig animate-svg <input.svg> -o <out.svg>` | CSS/SMIL animations on an existing SVG |
| `panel` | `techfig panel <spec.json> -o <out>` | Multi-panel figures |
| `equation` | `techfig equation "<latex>" -o <out>` | LaTeX math equations |
| `math-widget` | `techfig math-widget <spec.json> -o <out.html>` | Interactive math formula widget |
| `components` | `techfig components [list\|search\|index\|render\|stats\|show]` | Standard and lab-folder component libraries |
| `styles` | `techfig styles` | List style presets |
| `prompt` | `techfig prompt` | Print vision system prompt for sketch interpretation |
| `config` | `techfig config [list\|set] ...` | Configuration |
| `export` | `techfig export <in> -o <out> [--dpi <N>]` | Convert figure formats |
| `batch` | `techfig batch --input <manifest> [-o <dir>]` | Batch render from a manifest |

## Parametric specs and interactive explainers

Diagram specs support parametric bindings, restricted-Python models, and interactive HTML explainers:

- **`params`**: top-level parameters with continuous ranges (`min`, `max`, `step`, `value`, `label`, `unit`) or discrete toggles (`kind: "state"`, `options: [...]`).
- **`{{expr}}`**: expressions bound to SVG geometry, text, or styling; evaluated in Python and in client-side JavaScript.
- **`model`**: Python model module (`{"file": "model.py"}` or `{"source": "..."}`) exposing functions by name to `{{expr}}`, transpiled to vanilla JS. Numerically checked with Node via `techfig verify-model`.
- **`readout`**: live formatted numeric values, optional boolean verdict labels (`tf-verdict-true` / `tf-verdict-false`).
- **`state` and `visible_when`**: discrete state parameters as `<select>` controls. Elements or connections can use `"visible_when": "{{expr}}"` for conditional visibility.
- **Static path unchanged**: parametric specs still render to SVG via `techfig reconstruct` at the declared default parameter values.

### Execution model and security

- **Restricted AST subset**: expressions and model code pass a strict AST allow-list. Allowed: basic arithmetic, whitelisted `math` functions, assignments, bounded loops (`MAX_LOOP_ITERATIONS = 100,000`), conditionals. Rejected: dunders (`__...`), arbitrary attribute access, imports, annotations, unsupported builtins. Sequence allocations and power ops are size-bounded.
- **Path confinement**: model and figure paths (`model.file`, explain `file:`) must stay under the spec directory (`resolved.is_relative_to(base)`). `..` and absolute escapes are rejected.
- **Residual risks**: no hard wall-clock process timeout or OS container isolation. Author model code runs in-process. Treat specs and models as executable code; load only from trusted sources.
- **Math rendering**: the HTML explainer uses a built-in light markdown formatter when the optional `markdown` package is missing, and does not ship KaTeX/MathJax. LaTeX in explainer markdown (`$...$`, `$$...$$`) currently shows as raw text.

See `examples/arc_thin_film/` for a single-layer anti-reflective coating model, parametric cross-section, live reflectance plot, and explainer page.

## Styles

Built-in presets: `nature`, `science`, `dark`, `presentation`, `minimal`, `metal`, `semiconductor`, `glass`, `dielectric`, `substrate`

Custom styles: YAML files (see `templates/styles/example_custom.yaml`).

## Examples

Working scripts and demos live under `examples/`:

- `examples/arc_thin_film/`: interactive anti-reflective coating explainer (restricted-Python model, live spectral plot, cross-section, build script)
- `examples/optical_diagram_spec.json`: optical bench and ray diagram
- `examples/organic_figures/`: freehand tools (`polygon`, `pen`, `compound` union/cut) for clouds, trees, bacteria
- `examples/hybrid_figures/`: vector labels with generated 3D/photoreal insets (`type: image`)

## Development

```bash
pip install -e ".[dev]"
pytest tests/ -v
```
