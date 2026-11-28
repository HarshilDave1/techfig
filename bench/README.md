# scintillate benchmark

Measures two things with one harness:

1. **Which models can author scintillate specs** — so the cheap / balanced / smart
   product tiers can be set from evidence instead of guesswork.
2. **Whether a scintillate change helped** — same models, same tasks, different
   commit.

Grading is **fully deterministic**. No LLM judge: every number comes from
scintillate's own engines (`geo_linter`, `params`, `model_transpile`,
`html_linter`, `explain`). That keeps the benchmark cheap, reproducible, and
free of a second source of noise.

## Quick start

```bash
# 0. Check which model ids actually answer. Do this FIRST — an unreachable
#    id scores zero and reads as a bad model.
python -m bench probe

# 1. Prove the harness works (offline, no network, no cost)
python -m bench selftest

# 2. Run the sweep
python -m bench run --repeats 3 --label baseline

# 3. Render the report over every run so far
python -m bench report
open bench_results/report.html
```

## What a model is asked to do

A model is a **single-shot spec author**. It sees a scintillate reference (element
table and coordinate rules extracted from scintillate's own source at runtime), one
worked example, and a task description. It returns a file bundle:

````
```file:spec.json
{ ... }
```
```file:model.py
def f_cutoff(R, C):
    return 1.0 / (2.0 * math.pi * R * C)
```
````

It gets no tools and does not iterate. That isolates *can this model author a
correct spec* from *can this model drive an agent loop* — a separate question
worth a separate suite, kept separate so one score does not move for two
unrelated reasons.

## Scoring

Tiered on purpose. A single weighted average would hide the question that
matters most — did the figure render at all — behind cosmetic points.

**Tier 0 — gates (binary).** Any failure zeroes quality for that attempt.

| Gate | Meaning |
|---|---|
| `files_present` | emitted every requested file |
| `spec_parses` | valid JSON object with a non-empty `elements` list |
| `schema_types_valid` | **no invented element types** |
| `spec_resolves` | `params.resolve_spec` succeeds — bindings and model code are legal |
| `renders_svg` | `render_from_spec` produces a real SVG |
| `model_parity` | Python model and its JS transpilation agree numerically |
| `widget_builds` / `explainer_builds` | the artifact the task is about actually builds |

`schema_types_valid` is the single best cheap-model discriminator. A weak model
invents `"type": "rectangle"` or `"hexagon"`; the geometry linter silently skips
element types it does not know, so *zero overlaps* on a spec full of invented
types is a **lying green**. The gate exists to make that impossible.

**Tier 1 — quality (0–1).** `geo_linter` score, with alignment / grid / overlap
counts kept separate so the diagnostic survives. For interactive tasks the
Playwright linter folds in runtime health: inert controls and JS errors are
disqualifying, text collisions are cosmetic.

**Tier 2 — task correctness (0–1).** Hand-written per-task assertions: the six
OLED layers are named, the lattice vectors are drawn, `f_cutoff` really returns
`1/(2πRC)`. This is what catches *rendered fine, drew the wrong thing*.

**Tier 3 — cost.** Tokens, latency, USD. **Recorded, never blended into
quality.** The report plots the cost–quality frontier and leaves the trade-off
to you; there is deliberately no single "value" number.

```
quality = 0.35 * geometry + 0.65 * task-correctness     (0 if any gate fails)
```

Task correctness dominates because a tidy figure of the wrong thing is worth
less than a slightly untidy figure of the right thing.

## The task suite

Eight tasks spanning the difficulty range. If every task were easy all three
tiers would score the same and the benchmark would teach nothing.

| Task | Difficulty | Kind | Probes |
|---|---|---|---|
| `flow_photolith` | easy | static | baseline competence — every tier should clear it |
| `stack_oled` | easy | static | ordered layout, legend construction |
| `bench_michelson` | medium | static | **trap** — "beamsplitter"/"mirror" read like element types |
| `trap_lattice` | medium | static | **trap** — "hexagon" is not a type (`polygon` is) |
| `param_beam` | medium | parametric | does it bind geometry, or hardcode it? |
| `model_rc` | hard | parametric + model | restricted Python, Python/JS parity, checkable physics |
| `interactive_doppler` | hard | interactive | live widget; the only task running Playwright |
| `explain_bandgap` | hard | explainer | long-form prose plus a parametric spec |

`python -m bench tasks` lists them; `--show <id>` prints the exact prompt a
model receives.

## Reading the report

- **Tier verdict** — best model per roster tier.
- **Cost–quality frontier** — the headline. Up and to the left wins; ★ marks
  models nothing else beats on both axes. Switch the x-axis to latency or
  tokens when pricing is unknown.
- **Leaderboard** — with a Δ column against any earlier run.
- **Model × task heatmap** — where a tier actually breaks down.
- **Failure analysis** — which gate stopped each failed attempt. Fix this first.
- **Per-task detail** — check-level pass rates. *A check every model fails is
  usually an unclear prompt or a scintillate gap, not a model gap.*

The page warns you when a comparison is invalid: different harness/prompt
versions, mismatched repeat counts, a dirty working tree, or attempts that died
before grading.

## Tracking scintillate changes

```bash
git checkout main          && python -m bench run --label before
git checkout my-fix        && python -m bench run --label after
python -m bench report     # pick "after", compare against "before"
```

Every run records the git SHA, branch and **whether the tree was dirty**. A run
from a dirty tree is flagged in the report, because the commit does not describe
the code that produced the scores.

Two things make these deltas trustworthy:

- **`--repeats 3` minimum.** LLM output is nondeterministic. One attempt per
  cell is not a measurement, and below three the spread exceeds most effects
  you would want to detect. The report shows ± across repeats and warns when
  repeats are low.
- **`python -m bench selftest`** grades checked-in fixtures with no network at
  all. The known-good fixture should keep clearing its gates across scintillate
  changes; if it stops, that is a scintillate regression, and selftest exits
  non-zero. Cheap enough for CI.

## Configuration

Models and prices live in `bench/models.json`, grouped by tier. **Prices are
not fetched** — update them and bump `pricing_as_of` when they change, so old
runs stay interpretable. A model with `usd_per_m_input: null` reports `n/a`
rather than a misleading `$0`.

Model ids resolve against whatever `LLM_API_BASE` points at (see
`scintillate/engines/llm_defaults.py`). The shipped roster is a **template** — the
ids are not verified for you. Run `python -m bench probe` before trusting a
sweep.

## Frozen contracts

`HARNESS_VERSION` (`bench/__init__.py`) and `PROMPT_VERSION`
(`bench/prompt.py`) are recorded in every result. Bump them whenever you change
a prompt, a task, a gate or a check weight — the report then marks runs across
that boundary as not comparable, instead of silently mixing a grading change
into what looks like a model result.

The element table and coordinate rules in the prompt are **extracted from
scintillate's source at runtime** rather than copied. Copying would guarantee drift:
the benchmark would eventually penalise models for using fields scintillate had
since added.

## Files

```
bench/
  tasks.py      frozen task definitions + check helpers
  prompt.py     prompt assembly (versioned) + file-bundle parsing
  providers.py  model calls, tier roster, pricing, offline fixtures
  scoring.py    the four tiers + aggregation
  runner.py     the sweep; writes bench_results/<run_id>/run.json
  report.py     run JSONs -> one self-contained HTML page
  models.json   tier roster + pricing (edit this)
  fixtures/     canned responses for the offline selftest
```

Results and artifacts land in `bench_results/` (gitignored). Every attempt
keeps the raw model response and every rendered file, so a surprising score can
always be traced to what the model actually produced — without paying to
re-run it.
