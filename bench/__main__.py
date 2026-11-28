"""CLI: ``python -m bench <command>``.

    probe      check which model ids actually answer before spending a sweep
    run        tasks x models x repeats -> bench_results/<run_id>/run.json
    report     bench_results/*/run.json -> one HTML page (+ the pipeline page)
    tasks      list the suite

    selftest   grade the offline fixtures; proves the harness works, costs nothing

    pipeline   run a front->builder->critic->repair campaign (mock by default)
    discover   zero-spend catalog snapshot + diff; nominates candidates
    weekly     bounded, budget-projected candidate plan (dry-run by default)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict

from . import HARNESS_VERSION
from .providers import ModelSpec, probe_model, roster_models
from .report import render_from_dir
from .runner import DEFAULT_RESULTS_DIR, run_benchmark
from .tasks import TASKS, max_check_weight, select_tasks


def _csv(value: str) -> list:
    return [v.strip() for v in value.split(",") if v.strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bench", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"bench {HARNESS_VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # ---- run
    p_run = sub.add_parser("run", help="run the benchmark sweep")
    p_run.add_argument("--models", type=_csv, help="model ids (default: whole roster)")
    p_run.add_argument("--tiers", type=_csv, help="roster tiers: cheap,balanced,smart")
    p_run.add_argument("--tasks", type=_csv, help="task ids (default: all)")
    p_run.add_argument("--difficulty", choices=["easy", "medium", "hard"])
    p_run.add_argument("--repeats", type=int, default=3,
                       help="attempts per cell; below 3 the noise swamps most effects")
    p_run.add_argument("--label", help="short name for this run, shown in the report")
    p_run.add_argument("--temperature", type=float, default=0.2)
    p_run.add_argument("--max-tokens", type=int, default=8192)
    p_run.add_argument("--timeout", type=float, default=300.0)
    p_run.add_argument("--no-html-lint", action="store_true",
                       help="skip Playwright checks (much faster, loses widget runtime signal)")
    p_run.add_argument("--no-parity", action="store_true", help="skip Python/JS model cross-check")
    p_run.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    p_run.add_argument("--seed", type=int, help="base seed, if the endpoint honours one")
    p_run.add_argument("--report", action="store_true", help="re-render the HTML report afterwards")

    # ---- report
    p_rep = sub.add_parser("report", help="render the HTML report over all runs")
    p_rep.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    p_rep.add_argument("-o", "--output", type=Path)
    p_rep.add_argument("--pipeline", action="store_true",
                       help="also render the pipeline track report (stable page for non-CLI use)")
    p_rep.add_argument("--pipeline-results-dir", type=Path,
                       help="pipeline results dir (default: bench_results/pipeline)")
    p_rep.add_argument("--no-authoring", action="store_true",
                       help="skip the single-author report and render only the pipeline page")

    # ---- probe
    p_probe = sub.add_parser("probe", help="check model ids resolve on the configured endpoint")
    p_probe.add_argument("--models", type=_csv)
    p_probe.add_argument("--tiers", type=_csv)
    p_probe.add_argument("--json", action="store_true")

    # ---- tasks
    p_tasks = sub.add_parser("tasks", help="list the task suite")
    p_tasks.add_argument("--show", help="print the full prompt for one task id")

    # ---- selftest
    p_self = sub.add_parser("selftest", help="grade the offline fixtures (no network, no cost)")
    p_self.add_argument("--fixtures", type=_csv, default=["good", "broken"])
    p_self.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    p_self.add_argument("--report", action="store_true")
    p_self.add_argument("--no-html-lint", action="store_true")

    # ---- pipeline
    p_pipe = sub.add_parser("pipeline", help="run a pipeline campaign (mock by default)")
    p_pipe.add_argument("--phase", default="compare",
                        choices=["canary", "screen", "compare", "science"])
    p_pipe.add_argument("--configs", type=_csv, help="registry config ids")
    p_pipe.add_argument("--cases", type=_csv, help="static case ids")
    p_pipe.add_argument("--repeats", type=int, default=3)
    p_pipe.add_argument("--mode", default="mock", choices=["mock", "measured"],
                        help="mock replays fixtures offline; measured spends real money")
    p_pipe.add_argument("--results-dir", type=Path, default=None)
    p_pipe.add_argument("--resume", action="store_true", help="reuse settled dispatches")
    p_pipe.add_argument("--max-cells", type=int)
    p_pipe.add_argument("--bucket", default="monthly", choices=["monthly", "initial"])
    p_pipe.add_argument(
        "--route-policy",
        type=Path,
        help="path to the evaluation-only route quarantine file "
             "(default: <results-dir>/route_policy.json, or $SCINTILLATE_ROUTE_POLICY)",
    )
    p_pipe.add_argument("--yes", action="store_true",
                        help="required for --mode measured: acknowledges spending real budget")
    p_pipe.add_argument("--report", action="store_true")
    p_pipe.add_argument("--json", action="store_true")

    # ---- discover
    p_disc = sub.add_parser("discover", help="zero-spend catalog snapshot and diff")
    p_disc.add_argument("--fetch", action="store_true", help="fetch /models (free) instead of reading a file")
    p_disc.add_argument("--catalog", type=Path, help="read this catalog payload instead")
    p_disc.add_argument("--state-dir", type=Path)
    p_disc.add_argument("--json", action="store_true")

    # ---- weekly
    p_week = sub.add_parser("weekly", help="bounded weekly candidate plan (dry run by default)")
    p_week.add_argument("--state-dir", type=Path)
    p_week.add_argument("--max-candidates", type=int, default=6)
    p_week.add_argument("--repeats", type=int, default=3)
    p_week.add_argument("--dry-run", action="store_true", default=True)
    p_week.add_argument("--yes", action="store_true", help="authorise an actual run (still registry-gated)")
    p_week.add_argument("--json", action="store_true")

    # ---- audit
    p_audit = sub.add_parser(
        "audit",
        help="free: per-attempt call audit summary and the attribution-incomplete registry",
    )
    p_audit.add_argument("--results-dir", type=Path,
                         help="pipeline results dir (default: bench_results/pipeline)")
    p_audit.add_argument("--campaign", help="campaign id to summarise (default: every measured run)")
    p_audit.add_argument("--mark-legacy", action="store_true",
                         help="write ATTRIBUTION_INCOMPLETE.json for measured runs without a complete audit")
    p_audit.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "run":
        return _cmd_run(args)
    if args.cmd == "report":
        return _cmd_report(args)
    if args.cmd == "probe":
        return _cmd_probe(args)
    if args.cmd == "tasks":
        return _cmd_tasks(args)
    if args.cmd == "selftest":
        return _cmd_selftest(args)
    if args.cmd == "pipeline":
        return _cmd_pipeline(args)
    if args.cmd == "discover":
        return _cmd_discover(args)
    if args.cmd == "weekly":
        return _cmd_weekly(args)
    if args.cmd == "audit":
        return _cmd_audit(args)
    return 1


def _cmd_report(args) -> int:
    wrote = False
    if not args.no_authoring and (args.results_dir / "report.html").parent.is_dir() and any(
        args.results_dir.glob("*/run.json")
    ):
        out = render_from_dir(args.results_dir, args.output if not args.pipeline else None)
        print(f"report written: {out}")
        wrote = True
    if args.pipeline:
        from .pipeline_runner import DEFAULT_RESULTS_DIR as PIPE_DIR
        from .report import render_pipeline_from_dir

        pipe_dir = args.pipeline_results_dir or PIPE_DIR
        try:
            out = render_pipeline_from_dir(pipe_dir, args.output if args.no_authoring else None)
            print(f"pipeline report written: {out}")
            wrote = True
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
    return 0 if wrote else 2


def _cmd_run(args) -> int:
    tasks = select_tasks(args.tasks, args.difficulty)
    models = roster_models(tiers=args.tiers, ids=args.models)
    if not models:
        print("no models selected — check --models/--tiers against bench/models.json", file=sys.stderr)
        return 2
    if not tasks:
        print("no tasks selected", file=sys.stderr)
        return 2

    unpriced = [m.id for m in models if m.usd_per_m_input is None]
    if unpriced:
        print(f"note: no pricing for {', '.join(unpriced)} — cost columns will read n/a",
              file=sys.stderr)

    print(
        f"{len(tasks)} task(s) x {len(models)} model(s) x {args.repeats} repeat(s) "
        f"= {len(tasks) * len(models) * args.repeats} attempts",
        file=sys.stderr,
    )

    run_benchmark(
        tasks,
        models,
        repeats=args.repeats,
        results_dir=args.results_dir,
        label=args.label,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        timeout_s=args.timeout,
        run_html_lint=not args.no_html_lint,
        verify_parity=not args.no_parity,
        seed_base=args.seed,
    )
    if args.report:
        out = render_from_dir(args.results_dir)
        print(f"report written: {out}")
    return 0


def _cmd_probe(args) -> int:
    models = roster_models(tiers=args.tiers, ids=args.models)
    if not models:
        print("no models selected", file=sys.stderr)
        return 2
    results = []
    for m in models:
        r = probe_model(m)
        results.append(r)
        if not args.json:
            mark = "ok  " if r["reachable"] else "FAIL"
            price = "" if r["priced"] else "  (unpriced)"
            extra = f"  {r['latency_s']}s  {r['reply']!r}" if r["reachable"] else f"  {r['error']}"
            print(f"  [{mark}] {m.tier:9} {m.id}{price}{extra}")
    if args.json:
        print(json.dumps(results, indent=2))
    bad = [r for r in results if not r["reachable"]]
    if bad and not args.json:
        print(f"\n{len(bad)} model id(s) did not answer. Fix these before running — "
              f"an unreachable id scores zero and reads as a bad model.", file=sys.stderr)
    return 1 if bad else 0


def _cmd_tasks(args) -> int:
    if args.show:
        from .prompt import build_messages
        from .tasks import TASKS_BY_ID

        task = TASKS_BY_ID.get(args.show)
        if not task:
            print(f"unknown task: {args.show}", file=sys.stderr)
            return 2
        for msg in build_messages(task):
            print(f"===== {msg['role']} =====\n{msg['content']}\n")
        return 0

    print(f"{'id':22} {'diff':7} {'kind':12} {'trap':5} {'files':24} checks")
    print("-" * 92)
    for t in TASKS:
        print(
            f"{t.id:22} {t.difficulty:7} {t.kind:12} {str(t.trap):5} "
            f"{','.join(t.required_files):24} {len(t.checks)} (w={max_check_weight(t):.1f})"
        )
    return 0


def _cmd_selftest(args) -> int:
    """Grade the checked-in fixtures.

    Proves the gates, checks, aggregation and report all work, and acts as the
    regression test for scintillate itself: the known-good fixture should keep
    scoring high across scintillate changes, and a drop is a real signal.
    """
    from .providers import FIXTURE_DIR

    names = [n for n in args.fixtures if (FIXTURE_DIR / n).is_dir()]
    missing = [n for n in args.fixtures if n not in names]
    for n in missing:
        print(f"no fixture set at {FIXTURE_DIR / n}", file=sys.stderr)
    if not names:
        return 2

    models = [ModelSpec(id=f"fixture:{n}", tier="unlisted", display=f"fixture/{n}") for n in names]
    covered = {p.stem for n in names for p in (FIXTURE_DIR / n).glob("*.txt")}
    tasks = [t for t in TASKS if t.id in covered]
    if not tasks:
        print("fixtures cover no known task", file=sys.stderr)
        return 2

    payload = run_benchmark(
        tasks,
        models,
        repeats=1,
        results_dir=args.results_dir,
        label="selftest",
        run_html_lint=not args.no_html_lint,
        progress=False,
    )

    print(f"\n{'fixture':20} {'task':22} {'quality':>8} {'gates':>7}  failed gates")
    print("-" * 88)
    exit_code = 0
    for row in payload["rows"]:
        g = row["grade"]
        failed = [x["name"] for x in g["gates"] if x["passed"] is False]
        print(
            f"{row['display']:20} {row['task']:22} {g['quality']:>8.3f} "
            f"{'pass' if g['gates_passed'] else 'FAIL':>7}  {', '.join(failed) or '-'}"
        )
        # The good fixture is hand-verified: if it stops passing its gates,
        # scintillate regressed.
        if "good" in row["display"] and not g["gates_passed"]:
            exit_code = 1

    if exit_code:
        print("\nFAIL: the known-good fixture no longer clears its gates — "
              "this is a scintillate regression, not a model result.", file=sys.stderr)
    else:
        print("\nharness ok")

    if args.report:
        out = render_from_dir(args.results_dir)
        print(f"report written: {out}")
    return exit_code


def _cmd_pipeline(args) -> int:
    """Run a pipeline campaign. Mock is the default; measured needs --yes."""
    from .pipeline_runner import (
        DEFAULT_LEDGER_DIR,
        DEFAULT_RESULTS_DIR as PIPE_DIR,
        candidate_config_ids,
        phase_cases,
        run_campaign,
    )
    from .catalog import load_default_catalog
    from .stages import select_configs

    catalog = load_default_catalog()
    if catalog is None:
        print(
            "no catalog snapshot found. Run `python -m bench discover --fetch` first; "
            "budgets and eligibility come from the snapshot, never from memory.",
            file=sys.stderr,
        )
        return 2

    if args.mode == "measured" and not args.yes:
        print(
            "refusing --mode measured without --yes: this spends real budget. "
            "Run the mock campaign and review the safety tests first.",
            file=sys.stderr,
        )
        return 2

    config_ids = args.configs or candidate_config_ids(args.phase)
    configs = select_configs(ids=config_ids)
    results_dir = args.results_dir or PIPE_DIR

    if args.mode == "measured":
        from .ledger import SpendLedger

        # The cap is the canonical shared ledger, not the campaign's results
        # directory: manual and scheduled campaigns must draw from one bucket,
        # and the banner must report the bucket that will actually refuse.
        ledger = SpendLedger(DEFAULT_LEDGER_DIR)
        summary = ledger.summary()
        print(
            f"budget: monthly ${summary['monthly_remaining_usd']:.2f} remaining, "
            f"initial ${summary['initial_remaining_usd']:.2f} remaining, "
            f"{summary['dispatches']} prior dispatch(es)",
            file=sys.stderr,
        )

    try:
        route_policy = None
        if args.mode == "measured":
            from .route_policy import RoutePolicy

            route_policy = RoutePolicy.load(
                getattr(args, "route_policy", None) or RoutePolicy.default_path(results_dir)
            )
        payload = run_campaign(
            configs=configs,
            cases=args.cases or phase_cases(args.phase),
            repeats=args.repeats,
            mode=args.mode,
            catalog=catalog,
            results_dir=results_dir,
            phase=args.phase,
            resume=args.resume,
            max_cells=args.max_cells,
            bucket=args.bucket,
            route_policy=route_policy,
        )
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2

    meta = payload["meta"]
    for config_id, issues in (meta.get("refused_configs") or {}).items():
        # A refusal is not a silent drop: say which route and why, before the
        # numbers are read as a screen of the whole registry.
        print(f"refused {config_id}: {'; '.join(issues)}", file=sys.stderr)
    for quarantined in (meta.get("route_policy") or {}).get("quarantined") or []:
        print(
            f"quarantined route {quarantined['model']} "
            f"({quarantined['campaign_id']}/{quarantined['attempt_id']}); "
            f"clear it only with verified honoured-cap evidence",
            file=sys.stderr,
        )
    print(
        f"\n{meta['campaign_id']}: {len(payload['rows'])} row(s), "
        f"{meta['dispatches']} stage dispatch(es), "
        f"provenance={meta['provenance']}, spend=${meta.get('spend', {}).get('usd', 0):.4f}",
        file=sys.stderr,
    )
    for key in ("best", "best_private", "fast", "cheap"):
        tier = (meta.get("tiers") or {}).get(key) or {}
        print(f"  {key:13} {tier.get('state'):22} {tier.get('config_label') or '-'}")

    if args.report:
        from .report import render_pipeline_from_dir

        out = render_pipeline_from_dir(results_dir)
        print(f"pipeline report written: {out}")
    if args.json:
        print(json.dumps(payload, indent=2, default=str)[:20000])
    return 0


def _cmd_discover(args) -> int:
    from .discovery import run_discovery
    from .catalog import DEFAULT_DISCOVERY_DIR

    state_dir = args.state_dir or DEFAULT_DISCOVERY_DIR
    payload = None
    if args.catalog:
        payload = json.loads(args.catalog.read_text(encoding="utf-8"))
    result = run_discovery(payload=payload, fetch=args.fetch, state_dir=state_dir)
    changes = result["changes"]
    if changes.get("identical"):
        print(f"catalog unchanged ({result['n_models']} models, sha {result['snapshot_sha256'][:12]}); "
              f"no inference dispatched")
    else:
        print(f"catalog changed: +{len(changes['added'])} -{len(changes['removed'])} "
              f"~{len(changes['changed'])} (sha {result['snapshot_sha256'][:12]}); "
              f"{len(result['candidates'])} candidate(s) nominated, no inference dispatched")
        for cand in result["candidates"]:
            print(f"  {cand['model']:34} {cand['privacy']:11} {cand['reason']}")
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    return 0


def _cmd_weekly(args) -> int:
    from .discovery import run_weekly
    from .catalog import DEFAULT_DISCOVERY_DIR

    state_dir = args.state_dir or DEFAULT_DISCOVERY_DIR
    plan = run_weekly(
        state_dir=state_dir,
        max_candidates=args.max_candidates,
        repeats=args.repeats,
        dry_run=not args.yes,
        authorised=bool(args.yes),
    )
    if plan.get("skipped_reason"):
        print(f"no weekly run: {plan['skipped_reason']} (nothing dispatched)")
    else:
        print(f"{len(plan.get('candidates') or [])} candidate(s), "
              f"{plan.get('cells')} projected cell(s), "
              f"projected ${plan.get('projected_usd', 0):.2f} — dry_run={plan['dry_run']}, "
              f"promotion={plan['promotion']}")
        for cand in plan.get("candidates") or []:
            print(f"  {cand['config']:44} ${cand['projected_usd_per_cell']:.4f}/cell")
    if args.json:
        print(json.dumps(plan, indent=2, default=str))
    return 0


def _cmd_audit(args) -> int:
    """Free, read-only audit view. Never dispatches and never edits a run.json."""
    from .audit import (
        LEGACY_REGISTRY,
        legacy_measured_campaigns,
        write_legacy_registry,
    )
    from .pipeline_runner import DEFAULT_RESULTS_DIR

    results_dir = args.results_dir or DEFAULT_RESULTS_DIR
    payload: Dict[str, Any] = {"results_dir": str(results_dir), "campaigns": []}

    for run_json in sorted(Path(results_dir).glob("*/run.json")):
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except Exception:
            continue
        meta = data.get("meta") or {}
        if meta.get("track") != "pipeline":
            continue
        campaign_id = str(meta.get("campaign_id") or run_json.parent.name)
        if args.campaign and campaign_id != args.campaign:
            continue
        audit = meta.get("audit") or {}
        payload["campaigns"].append(
            {
                "campaign_id": campaign_id,
                "mode": meta.get("mode"),
                "pricing_basis": meta.get("pricing_basis"),
                "valid_as_evidence": meta.get("valid_as_evidence"),
                "harness_faults": meta.get("harness_faults"),
                "audit": audit,
            }
        )

    if args.mark_legacy:
        path, registry = write_legacy_registry(results_dir)
        payload["legacy_registry"] = {
            "path": str(path),
            "file": LEGACY_REGISTRY,
            "runs": sorted(registry.get("runs") or {}),
        }
        print(f"attribution-incomplete registry: {path} "
              f"({len(registry.get('runs') or {})} measured run(s))")
        for entry in (registry.get("runs") or {}).values():
            print(f"  {entry['campaign_id']}: {'; '.join(entry['reasons'])}")

    if not args.campaign:
        pending_legacy = legacy_measured_campaigns(results_dir)
        payload["attribution_incomplete"] = [
            {"campaign_id": e["campaign_id"], "reasons": e["reasons"]} for e in pending_legacy
        ]

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        for entry in payload["campaigns"]:
            audit = entry.get("audit") or {}
            attribution = audit.get("attribution") or {}
            coverage = audit.get("coverage") or {}
            print(
                f"{entry['campaign_id']}: mode={entry['mode']} "
                f"records={audit.get('records', 0)} "
                f"resolved={attribution.get('resolved_id')} "
                f"attribution_complete={attribution.get('complete')} "
                f"coverage={coverage.get('audited')}/{coverage.get('expected')} "
                f"harness_faults={entry.get('harness_faults')}"
            )
        if payload.get("attribution_incomplete"):
            print(f"\nattribution-incomplete measured runs: "
                  f"{len(payload['attribution_incomplete'])} (run with --mark-legacy to record them)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
