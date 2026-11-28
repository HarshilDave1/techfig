"""Benchmark runner: tasks x models x repeats -> one result JSON per run.

Every run records the scintillate git SHA and working-tree cleanliness alongside
the model roster, because this harness measures two axes at once -- model
quality and scintillate code changes -- and a result without a SHA can only
answer the first.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
import traceback
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import HARNESS_VERSION
from .prompt import PROMPT_VERSION, build_messages
from .providers import ModelSpec, call_model, tier_metadata
from .scoring import aggregate, grade
from .tasks import Task

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RESULTS_DIR = REPO_ROOT / "bench_results"


def git_state() -> Dict[str, Any]:
    """The scintillate revision a run measured. Without this, run-over-run deltas
    are uninterpretable."""

    def _git(*args: str) -> str:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            ).stdout.strip()
        except Exception:
            return ""

    status = _git("status", "--porcelain")
    return {
        "sha": _git("rev-parse", "HEAD"),
        "short_sha": _git("rev-parse", "--short", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "subject": _git("log", "-1", "--pretty=%s"),
        "dirty": bool(status),
        "dirty_files": len([ln for ln in status.splitlines() if ln.strip()]),
    }


def make_run_id(label: Optional[str] = None) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}_{label}" if label else stamp


def run_benchmark(
    tasks: List[Task],
    models: List[ModelSpec],
    *,
    repeats: int = 3,
    results_dir: Path = DEFAULT_RESULTS_DIR,
    label: Optional[str] = None,
    temperature: float = 0.2,
    max_tokens: int = 8192,
    timeout_s: float = 300.0,
    run_html_lint: bool = True,
    verify_parity: bool = True,
    keep_artifacts: bool = True,
    seed_base: Optional[int] = None,
    progress: bool = True,
) -> Dict[str, Any]:
    """Execute the full sweep and write ``<results_dir>/<run_id>/run.json``."""
    run_id = make_run_id(label)
    run_dir = results_dir / run_id
    artifacts_dir = run_dir / "artifacts"
    run_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "run_id": run_id,
        "label": label or "",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "harness_version": HARNESS_VERSION,
        "prompt_version": PROMPT_VERSION,
        "git": git_state(),
        "repeats": repeats,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "html_lint": run_html_lint,
        "verify_parity": verify_parity,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "api_base": os.getenv("LLM_API_BASE") or "(default)",
        "tiers": tier_metadata(),
        "tasks": [
            {
                "id": t.id,
                "difficulty": t.difficulty,
                "kind": t.kind,
                "trap": t.trap,
                "notes": t.notes,
                "max_weight": sum(w for _, w, _ in t.checks),
                "checks": t.check_names,
            }
            for t in tasks
        ],
        "models": [asdict(m) for m in models],
    }

    rows: List[Dict[str, Any]] = []
    total = len(tasks) * len(models) * repeats
    done = 0
    started = time.time()

    for model in models:
        for task in tasks:
            messages = build_messages(task)
            for rep in range(repeats):
                done += 1
                if progress:
                    print(
                        f"[{done}/{total}] {model.id} :: {task.id} :: rep {rep + 1}",
                        file=sys.stderr,
                        flush=True,
                    )

                seed = None if seed_base is None else seed_base + rep
                comp = call_model(
                    model,
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout_s=timeout_s,
                    seed=seed,
                    task_id=task.id,
                )

                workdir = artifacts_dir / task.id / _slug(model.id) / f"rep{rep}"
                if comp.ok:
                    try:
                        g = grade(
                            task,
                            comp.text,
                            workdir,
                            run_html_lint=run_html_lint,
                            verify_parity=verify_parity,
                        )
                    except Exception:
                        # Grading must never kill a sweep; a crash is a harness
                        # bug and is recorded as such, not as a model failure.
                        from .scoring import Grade

                        g = Grade(error="harness: " + traceback.format_exc()[-600:])
                        g.gates.append(_crash_gate())
                else:
                    from .scoring import Grade

                    g = Grade(error=comp.error)
                    g.gates.append(_call_gate(comp.error or "call failed"))

                rows.append(
                    {
                        "model": model.id,
                        "display": model.display,
                        "tier": model.tier,
                        "task": task.id,
                        "difficulty": task.difficulty,
                        "kind": task.kind,
                        "trap": task.trap,
                        "rep": rep,
                        "call_error": comp.error,
                        "finish_reason": comp.finish_reason,
                        "cost": {
                            "input_tokens": comp.input_tokens,
                            "output_tokens": comp.output_tokens,
                            "latency_s": round(comp.latency_s, 3),
                            "usd": model.cost_usd(comp.input_tokens, comp.output_tokens),
                        },
                        "grade": g.to_dict(),
                        "artifact_dir": str(workdir.relative_to(run_dir))
                        if keep_artifacts and workdir.exists()
                        else None,
                    }
                )

                # Written after every attempt so an interrupted sweep still
                # leaves usable partial results.
                _write(run_dir, meta, rows, started)

    meta["finished_at"] = datetime.now(timezone.utc).isoformat()
    payload = _write(run_dir, meta, rows, started)
    print(f"\nrun complete: {run_dir / 'run.json'}", file=sys.stderr)
    return payload


def _write(run_dir: Path, meta: Dict[str, Any], rows: List[Dict[str, Any]], started: float) -> Dict[str, Any]:
    payload = {
        "meta": {**meta, "elapsed_s": round(time.time() - started, 2)},
        "rows": rows,
        "summary": aggregate(rows) if rows else {"cells": [], "models": []},
    }
    tmp = run_dir / "run.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(run_dir / "run.json")
    return payload


def _crash_gate():
    from .scoring import Gate

    return Gate("harness_ok", False, "grading raised -- see error field")


def _call_gate(detail: str):
    from .scoring import Gate

    return Gate("model_responded", False, detail[:200])


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in text)


def load_runs(results_dir: Path = DEFAULT_RESULTS_DIR) -> List[Dict[str, Any]]:
    """Every completed run, newest first."""
    runs: List[Dict[str, Any]] = []
    if not results_dir.is_dir():
        return runs
    for path in sorted(results_dir.glob("*/run.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            data["_path"] = str(path)
            runs.append(data)
        except Exception as exc:
            print(f"skipping unreadable run {path}: {exc}", file=sys.stderr)
    runs.sort(key=lambda r: r.get("meta", {}).get("run_id", ""), reverse=True)
    return runs
