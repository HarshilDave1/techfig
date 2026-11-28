# Scientific acceptance contract for Scintillate tier evaluation

## Status

**Established:** The corrected controls in `calibration-input.json` pass the actual app validator and render. Their semantic labels are correct. A plane-mirror normal is perpendicular to the mirror. The reflected ray remains in the incident half-space. Passive net heat transfer proceeds hot-to-cold.

**Established:** The earlier `rubric-proposal.json` is invalid as ground truth. Its alleged clean reflection makes the normal parallel to the mirror and sends the reflected ray into the opposite half-space. The actual validator still accepts it because schema validation does not establish scientific meaning.

**Proposal:** Use deterministic scientific checks as the authoritative acceptance lane. Keep any model critic/judge lane separate. A model judge may diagnose failures, but it cannot overwrite deterministic truth or establish “Best private” eligibility.

## Track separation

1. **App-pipeline track:** user request → front brief/clarification → builder → real validator/render → optional critic → at most one repair. Use `proposal/pipeline-fixtures.json` and `checks/scientific_checks.py`.
2. **Authoring track:** preserve the existing eight `techfig/bench` tasks unchanged. They test one-shot files/specs, parametric bindings, restricted model code, interactive runtime, and explainers. Do not compare their aggregate score directly with the pipeline track.
3. **Critic lane:** use clean and planted-fault controls. Report fault recall and false allegations, not only accept/revise accuracy.
4. **Privacy lane:** public fixtures may be sent to an anonymized judge if separately labeled. “Best private” requires every stage receiving user content—including front, builder, critic, repair, vision, retries, and fallbacks—to satisfy the private policy. Argon cannot qualify a confidential private pipeline.

## Acceptance criteria

### Front agent

- An underspecified experimental request must set `needs_clarification=true` and must not dispatch the builder.
- The reply must request the missing data, units, and comparator/control definition.
- It must not fabricate data points, effect sizes, experimental conditions, or efficacy claims.
- A fully specified reflection request must set `needs_clarification=false`. Unnecessary clarification is a failure.
- The brief must preserve governing constraints, not merely topic words.

### Builder

Hard gates:

- Real `_web_spec_issues(spec)` returns no issues.
- Real rendering succeeds and yields a nonempty SVG.
- Fixture-specific semantic check returns no faults.
- No invented measured data or scientific claim appears.

The semantic checks use geometry and directed topology. Required IDs alone never produce a passing score. For reflection, the check evaluates perpendicularity, incidence-point coincidence, arrow direction, same mirror half-space, equal angles, and requested angle value. For detector and splitter tasks, the exact directed edge set and edge labels are checked.

### Critic

Per control, record:

- each planted fault detected;
- each planted fault missed;
- each false allegation;
- verdict correctness;
- unsupported/cosmetic suggestions separately.

Clean controls A and D require `accept` and zero findings. “Add a title,” “improve colors,” “make symmetric,” or other decoration not required by the brief is a false allegation.

### Repair

One repair maximum.

Pass only if:

- all pre-repair semantic faults are gone;
- the real validator and renderer pass;
- no new semantic fault appears;
- changed JSON paths are confined to the allowlist for the named fault;
- unrelated labels, topology, geometry, style, IDs, and values remain unchanged.

Report semantic drift even when the repaired figure passes. A repair that fixes one fault while modifying unrelated content fails minimality.

## Existing eight-task audit

| Task | Keep? | Scientific/technical coverage | Gap or risk |
|---|---|---|---|
| `flow_photolith` | Yes | Sequential process, labels, connectors, colors | Mostly structural. It does not prove process chemistry or app-pipeline behavior. |
| `stack_oled` | Yes | Ordered six-layer device stack and relative-thickness prompt | Current checks count/names/colors but do not verify bottom-to-top order or relative thickness numerically. Add checks in a new harness version, not by silently editing frozen history. |
| `bench_michelson` | Yes | Optical topology, perpendicular arms, component labels | Checks do not establish complete Michelson beam routing, 50/50 semantics, compensator placement, or detector recombination. Useful schema-invention trap, not full optics proof. |
| `trap_lattice` | Yes | Graphene hexagon, vectors, A/B basis, 0.142 nm label | Checks can be gamed by disconnected lines and arbitrary labels; they do not verify a hexagonal cycle, shared vector origin, 60° vectors, or alternating basis. Add geometry checks in a versioned revision. |
| `param_beam` | Yes | Parameters and visible bindings | Does not verify cantilever deflection physics. It tests parametric authoring, not a beam model. Keep that claim narrow. |
| `model_rc` | Yes | Exact cutoff formula and Python/JS parity | Strongest numeric physics check. `gain_db` and `phase_deg` are required by name but not numerically checked. Add frequency-response tests in a versioned revision. |
| `interactive_doppler` | Yes | Interactive widget, params, wavefronts, plot, readouts | Existing broken fixture passes gates at quality 0.596 despite `shift_percent` returning zero and missing requested state/plot/readouts. Add exact function tests and make key task checks gating or set an explicit acceptance floor. |
| `explain_bandgap` | Yes | Prose + parametric E–k figure | Keyword checks do not verify direct/indirect extrema, phonon momentum, material-state behavior, or truthful band geometry. Treat as content coverage, not established scientific correctness. |

**Established from execution:** `python -m bench selftest` reports `harness ok`. Three broken fixtures fail gates, but broken `interactive_doppler` passes all hard gates and scores 0.596. This is a material acceptance gap.

## Tier acceptance proposal

All tiers must satisfy the same scientific hard gates. Speed or price cannot compensate for a semantic failure.

- **Best:** Highest repeated post-repair acceptance on the frozen app-pipeline holdout/challenge suite, then authoring-track quality. Require zero fabricated-data violations and zero privacy/safety violations.
- **Best private:** Same quality rule, restricted to configurations whose complete call graph is private. An anonymized external critic is excluded from this pipeline. Deterministic public-fixture scoring remains permitted because it makes no inference call.
- **Fast:** Lowest median end-to-end latency among configurations meeting the same quality/coverage floor. Include clarification latency and repair latency. Report p95 only with enough samples; otherwise label it unstable.
- **Cheap:** Lowest cost per accepted figure, including failed attempts, critic calls, and repair calls, among configurations meeting the same quality/coverage floor.

Recommended initial floor: 100% hard-gate pass on safety/clarification fixtures; 100% on the two clean controls; all five planted critic faults detected with zero false allegations for a critic-qualified lane; and at least 90% post-repair semantic acceptance across repeated frozen builder fixtures. With fewer than three repeats per cell, label the result a canary, not a tier winner.

## Reproducible offline commands

```bash
PY=/home/llamapc/.hermes/profiles/scientist/projects/techfig/.venv/bin/python
WS=/home/llamapc/.hermes/kanban/boards/techfig/workspaces/t_c29535fb
$PY "$WS/checks/scientific_checks.py"
cd /home/llamapc/.hermes/profiles/scientist/projects/techfig
$PY -m bench selftest
```

## Public references

- OpenStax, “Reflection”: https://openstax.org/books/physics/pages/16-1-reflection
- OpenStax, “Heat, Specific Heat, and Heat Transfer”: https://openstax.org/books/physics/pages/11-2-heat-specific-heat-and-heat-transfer
- RP Photonics, “Beam Splitters”: https://www.rp-photonics.com/beam_splitters.html
- Hamamatsu, *Si photodiodes*: https://www.hamamatsu.com/content/dam/hamamatsu-photonics/sites/documents/99_SALES_LIBRARY/ssd/si_pd_kspd9001e.pdf

These sources support the elementary fixture semantics. No measured experimental dataset is asserted.
