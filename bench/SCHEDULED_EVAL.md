# Scheduled reevaluation (isolated entrypoint)

`bench/scheduled_eval.py` is the execution side that `bench.discovery.run_weekly`
never had. It is additive: no existing bench module, registry, config, fixture,
result or ledger was changed.

It does **not** install a schedule, edit the registry, promote a model, or touch
the measured comparison's artifacts. Scheduler enablement is gated on a first
successful corrected comparison; the harness/scorer/lane/timing fixes belong to
`t_ba43c09c`.

## Commands

Daily — free catalog refresh, zero inference, zero ledger:

```
python -m bench.scheduled_eval daily --json
```

Weekly — plan by default; spends only with `--yes`:

```
python -m bench.scheduled_eval weekly --json            # plan: no dispatch, pending retained
python -m bench.scheduled_eval weekly --yes --json      # dispatch affected reviewed configs
```

## Exact deterministic command for the scheduler

Run from the repo root with the repo venv. Both commands are safe to call from
cron (no clock, random or model input affects the decision; the campaign id is
derived from the catalog sha plus the config/case/repeat set):

```
cd /home/llamapc/.hermes/profiles/scientist/projects/techfig && \
  /home/llamapc/.hermes/profiles/scientist/projects/techfig/.venv/bin/python \
  -m bench.scheduled_eval daily --json >> /home/llamapc/.hermes/reports/2026-10-20-scintillate-tier-eval/discovery/scheduled-eval-cli.jsonl
```

```
cd /home/llamapc/.hermes/profiles/scientist/projects/techfig && \
  /home/llamapc/.hermes/profiles/scientist/projects/techfig/.venv/bin/python \
  -m bench.scheduled_eval weekly --yes --json >> /home/llamapc/.hermes/reports/2026-10-20-scintillate-tier-eval/discovery/scheduled-eval-cli.jsonl
```

(The checkout directory is still named `techfig`; it moves only when the GitHub
repository itself is renamed, which is a separate human step.)

Do not enable either job yet. When the controller records the first successful
corrected comparison, install the weekly line (daily optional) as a shell/cron
job. Exit code `0` means a handled outcome (including `planned`,
`pending_review`, `refused`, `budget_refused`, `already_running`); `2` means an
operational failure (network, missing catalog, unreadable registry).

## What a weekly run may do

* Fetch the catalog (free), snapshot and diff it in the discovery state dir.
* Dispatch **only** ids that appear in `changed` / `added` of that diff (plus
  previously retained work) **and** are named by a config in
  `bench/pipeline_configs.json`, through `pipeline_runner.run_campaign`.
* Use the canonical `DEFAULT_LEDGER_DIR` ledger, the `monthly` bucket, the
  canonical `route_policy.json`, `>= 3` repeats and a bounded subset of the
  public `compare` cases (`--max-cases`, `--max-configs`).
* Refuse — before any reservation — unknown pricing, unknown/un-audited
  privacy, E2EE, offline/retired (removed) ids, quarantined routes, and configs
  that fail registry validation.

## What it will never do

* Dispatch a catalog candidate that has no reviewed registry config. It is
  reported as `unreviewed` and retained; a human must add it to
  `bench/pipeline_configs.json` and the next weekly run picks it up.
* Consume a pending diff before a campaign actually processed it. The journal
  (`scheduled-eval-state.json`) keeps an entry `pending` until the campaign
  produced rows for every owning config; an unchanged catalog costs zero calls
  and creates no ledger entry.
* Run two invocations at once: `flock` on `scheduled-eval.lock`.
* Promote anything: every report carries `"promotion": "none"`.

## State written (discovery state dir, never the ledger or results)

| file | purpose |
|---|---|
| `scheduled-eval.lock` | per-invocation exclusive lock |
| `scheduled-eval-state.json` | per-model journal: `pending` / `unreviewed` / `refused` / `completed` |
| `catalog-*.json`, `catalog-latest.json`, `discovery-log.jsonl` | written by the existing `discovery.run_discovery` |

## Tests

```
.venv/bin/python -m pytest bench/tests/test_scheduled_eval.py -q
```

Fake provider responses only; synthetic catalog and synthetic reviewed
registry; every case asserts the ledger state and the number of calls.
