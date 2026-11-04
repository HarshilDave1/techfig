# Pipeline track: budgeted tier evaluation

This directory now has two tracks. They answer different questions and their
scores are **not** comparable.

| Track | What it measures | Entry point |
|---|---|---|
| Single-author (`tasks.py`) | can one model author a hard parametric/interactive spec in one shot | `python -m bench run` |
| Pipeline (`static_track.py`) | does front -> builder -> critic -> repair produce a correct, renderable *static* figure, and what does it cost | `python -m bench pipeline` |

A static pipeline pass is never evidence of parametric capability. Keep them apart.

## Commands

```bash
PY=.venv/bin/python

# 1. free catalog snapshot + diff (no inference ever)
$PY -m bench discover --fetch          # baseline or change report
$PY -m bench discover --fetch          # identical -> "no changes", no dispatch

# 2. bounded weekly candidate plan (dry-run; never promotes, never schedules)
$PY -m bench weekly                    # plan + projected cost only
$PY -m bench weekly --yes              # authorised, still registry-gated

# 3. campaigns
$PY -m bench pipeline --phase canary  --mode mock --repeats 1       # free
$PY -m bench pipeline --phase compare --mode mock --repeats 3 --report
$PY -m bench pipeline --phase canary  --mode measured --yes         # spends budget

# 4. the page a human opens
$PY -m bench report --pipeline
# stable read-only app URL (no restart needed, file is served by the app):
#   http://127.0.0.1:8020/eval-report.html
```

`--mode measured` refuses to run without `--yes`, and every dispatch still needs
a ledger reservation.

## Files

| File | Role |
|---|---|
| `catalog.py` | snapshot: ids, privacy, prices, cache rates, capabilities; eligibility; diff |
| `stages.py` + `pipeline_configs.json` | stage registry: model/provider/effort/privacy/capabilities/fallbacks |
| `ledger.py` | flock-guarded reservation ledger, $5 initial / $10 monthly / lifetime ceiling |
| `transport.py` | metered call (reserve -> dispatch -> settle), fixture transport for offline runs |
| `adapters.py` | real app `_run_plan`/`_run_build`/`_web_spec_issues`/renderer + critic/repair calls |
| `static_track.py` | frozen static cases, spec safety policy, brief/critic/repair contracts, grading |
| `pipeline_runner.py` | campaign phases, resume, metrics, tier recommendation with hard gates |
| `discovery.py` | zero-spend catalog diff and weekly candidate planning |
| `report.py` | both HTML views (`render_from_dir`, `render_pipeline_from_dir`) |
| `tests/` | 88 offline tests: privacy, budget, concurrency, safety, measured-mode resume, report, discovery |

## Safety rules that are enforced, not documented

* **No reservation, no dispatch.** The reservation is written and fsynced before
  the request; `BudgetExceeded` propagates and the provider is never contacted.
* **One attempt id, one provider call.** `MeteredTransport` refuses to send a
  dispatch id the ledger has already recorded (`AlreadyDispatched`), whether the
  reservation is open or settled. A resumed campaign therefore cannot pay twice
  for a stage whose paid output was unusable and was never cached; the cell is
  marked `indeterminate` with a failed `resume_payload_available` gate instead.
* **Unknown means ineligible.** Unknown model, privacy label, or price fails
  validation. E2EE ids are not private aliases and are rejected for ordinary
  inference.
* **Privacy is end-to-end, and enforced at the seam.** A private tier requires
  every stage, fallback, critic and vision call to be private, the declared
  privacy must match the snapshot, and the adapter passes
  `require_private=True` to the transport for any stage declared private.
* **Missing usage is charged, not forgiven.** No usage block, an error or a
  timeout charges the full reservation.
* **A failed front stage buys nothing else.** If the front returns no brief, the
  builder is not dispatched: the cell is marked `front_failed` and gated on
  `front_brief`.
* **No model code execution.** The static track rejects `model`, `params`,
  `script`, `readout`, `expr`, `visible_when`, `src`/`href`/`file`, `{{ }}`
  bindings, image/compound/path/pen elements, out-of-range coordinates and unsafe
  ids before the renderer is called -- including those keys when they are nested
  (the literal `plot.chart.data` payload is the only allowed `data` key).
* **Mock is never a result.** Fixture runs are stamped `provenance: mock` and the
  ranking engine returns `provisional` for every tier.

## What the numbers mean

* `quality_mean`: deterministic checks (0.3 geometry + 0.7 task correctness),
  gated to zero when any gate fails.
* `first_pass_mean` vs `post_repair_mean`: repair value is visible, not folded in.
* `latency_p50/p95`: end-to-end per cell, and per stage.
* `cost_per_success`: total spend (failures, critics, repairs included) divided by
  accepted figures. `n/a` when nothing was accepted.
* Tier gates: privacy, `n >= 3` repeats per case, acceptance >= 60%, quality >=
  0.5. Fast and Cheap are allowed to be the same configuration.
* `spend.usd` is this campaign's own bill (lifetime ledger delta); `spend.cumulative_month_usd`
  is the month-to-date total shared by every manual and cron campaign. The $5
  initial bucket is also counted against the $10 monthly cap, so month 1 is
  capped at $10 in total, not $15 -- the conservative reading.

## Known limitations

* Layout cleanup uses the deterministic greedy picker; the Jev picker is
  unmetered inference and is disabled during evaluation.
* Vision stages are declared, validated and priced, but the static fixtures do
  not exercise them yet.
* Repair is capped at one attempt, and its effect is measured by re-grading
  deterministically rather than by a second critic call.
* The static track's `reflectance_plot` case can fail PNG rasterisation on hosts
  where cairo/freetype misbehaves; the SVG artifact is authoritative and the PNG
  error is recorded, not hidden.
