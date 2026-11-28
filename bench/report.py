"""Render accumulated benchmark runs into one self-contained HTML page.

Deliberately a separate step from running. Reports are re-rendered over the
whole result history without re-invoking a single model, and the page's run
selector and delta view work offline from data embedded in the file.
"""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .runner import DEFAULT_RESULTS_DIR, load_runs


def build_report(
    runs: List[Dict[str, Any]],
    output: Path,
    *,
    title: str = "scintillate benchmark",
) -> Path:
    """Write the HTML report. ``runs`` is newest-first."""
    payload = [
        {
            "meta": r.get("meta", {}),
            "summary": r.get("summary", {}),
            "rows": _slim_rows(r.get("rows", [])),
        }
        for r in runs
    ]
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    doc = _PAGE.replace("__TITLE__", html.escape(title))
    doc = doc.replace("__GENERATED__", generated)
    doc = doc.replace(
        "__DATA__",
        json.dumps(payload, default=str).replace("</", "<\\/"),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(doc, encoding="utf-8")
    return output


def _slim_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop bulk the page never reads, so the file stays small enough to open."""
    out = []
    for r in rows:
        g = r.get("grade", {})
        out.append(
            {
                "model": r["model"],
                "display": r.get("display", r["model"]),
                "tier": r.get("tier", ""),
                "task": r["task"],
                "difficulty": r.get("difficulty", ""),
                "kind": r.get("kind", ""),
                "trap": r.get("trap", False),
                "rep": r.get("rep", 0),
                "call_error": r.get("call_error"),
                "cost": r.get("cost", {}),
                "artifact_dir": r.get("artifact_dir"),
                "quality": g.get("quality", 0.0),
                "geometry_score": g.get("geometry_score", 0.0),
                "task_score": g.get("task_score", 0.0),
                "gates_passed": g.get("gates_passed", False),
                "gates": [
                    {"name": x["name"], "passed": x["passed"], "detail": x.get("detail", "")[:160]}
                    for x in g.get("gates", [])
                ],
                "checks": g.get("checks", {}),
                "issues": g.get("issues", {}),
                "html": g.get("html", {}),
                "unsupported_types": g.get("unsupported_types", []),
                "parse_notes": g.get("parse_notes", []),
                "error": (g.get("error") or "")[:300] or None,
            }
        )
    return out


def render_from_dir(
    results_dir: Path = DEFAULT_RESULTS_DIR,
    output: Optional[Path] = None,
) -> Path:
    runs = load_runs(results_dir)
    if not runs:
        raise SystemExit(f"no runs found under {results_dir}")
    out = output or (results_dir / "report.html")
    return build_report(runs, out)


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  color-scheme: light;
  --surface-1: #fcfcfb;
  --plane: #f9f9f7;
  --text-primary: #0b0b0b;
  --text-secondary: #52514e;
  --muted: #898781;
  --grid: #e1e0d9;
  --axis: #c3c2b7;
  --border: rgba(11,11,11,0.10);
  --tier-cheap: #2a78d6;
  --tier-balanced: #eb6834;
  --tier-smart: #1baf7a;
  --tier-unlisted: #898781;
  --good: #0ca30c;
  --warning: #fab219;
  --critical: #d03b3b;
  --delta-up: #006300;
  --delta-down: #d03b3b;
  --seq-100: #cde2fb; --seq-200: #9ec5f4; --seq-300: #6da7ec;
  --seq-400: #3987e5; --seq-500: #256abf; --seq-600: #184f95; --seq-700: #0d366b;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --surface-1: #1a1a19;
    --plane: #0d0d0d;
    --text-primary: #ffffff;
    --text-secondary: #c3c2b7;
    --muted: #898781;
    --grid: #2c2c2a;
    --axis: #383835;
    --border: rgba(255,255,255,0.10);
    --tier-cheap: #3987e5;
    --tier-balanced: #d95926;
    --tier-smart: #199e70;
    --delta-up: #0ca30c;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --surface-1: #1a1a19; --plane: #0d0d0d;
  --text-primary: #ffffff; --text-secondary: #c3c2b7; --muted: #898781;
  --grid: #2c2c2a; --axis: #383835; --border: rgba(255,255,255,0.10);
  --tier-cheap: #3987e5; --tier-balanced: #d95926; --tier-smart: #199e70;
  --delta-up: #0ca30c;
}

* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--plane);
  color: var(--text-primary);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif;
  -webkit-font-smoothing: antialiased;
}
.wrap { max-width: 1180px; margin: 0 auto; padding: 32px 16px 96px; }

header.page { margin-bottom: 24px; }
h1 { font-size: 24px; font-weight: 640; letter-spacing: -0.01em; margin: 0 0 4px; }
.sub { color: var(--text-secondary); font-size: 13px; margin: 0; }

.card {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 20px;
  margin-bottom: 20px;
}
.card > h2 {
  font-size: 12px; font-weight: 660; letter-spacing: 0.07em;
  text-transform: uppercase; color: var(--muted);
  margin: 0 0 4px;
}
.card > .hint { color: var(--text-secondary); font-size: 13px; margin: 0 0 18px; }

.controls { display: flex; flex-wrap: wrap; gap: 14px; align-items: flex-end; }
.field { display: flex; flex-direction: column; gap: 5px; min-width: 210px; flex: 1 1 210px; }
.field label { font-size: 11px; font-weight: 640; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); }
select, button {
  font: inherit; font-size: 14px;
  background: var(--surface-1); color: var(--text-primary);
  border: 1px solid var(--axis); border-radius: 8px;
  padding: 8px 10px; width: 100%;
}
button { cursor: pointer; width: auto; }
button:hover { border-color: var(--text-secondary); }

.banner {
  display: flex; gap: 10px; align-items: flex-start;
  border-radius: 10px; padding: 12px 14px; margin-bottom: 16px;
  font-size: 13.5px; line-height: 1.5;
  border: 1px solid var(--border);
}
.banner.warn { background: color-mix(in srgb, var(--warning) 12%, var(--surface-1)); }
.banner.crit { background: color-mix(in srgb, var(--critical) 12%, var(--surface-1)); }
.banner .ico { font-weight: 700; flex: none; }

.tiers { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 14px; }
.tier {
  border: 1px solid var(--border); border-radius: 10px;
  padding: 16px; background: var(--surface-1);
  border-top: 3px solid var(--tc);
}
.tier .name { font-size: 12px; font-weight: 660; letter-spacing: 0.06em; text-transform: uppercase; color: var(--tc); }
.tier .winner { font-size: 17px; font-weight: 620; margin: 6px 0 2px; }
.tier .stat { font-size: 30px; font-weight: 600; letter-spacing: -0.02em; margin: 6px 0 0; }
.tier .stat small { font-size: 13px; font-weight: 500; color: var(--text-secondary); letter-spacing: 0; }
.tier .meta { font-size: 12.5px; color: var(--text-secondary); margin-top: 8px; }
.tier .intent { font-size: 12px; color: var(--muted); margin-top: 10px; line-height: 1.45; }
.tier.empty .winner { color: var(--muted); font-weight: 500; font-size: 14px; }

table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
th, td { text-align: right; padding: 9px 10px; border-bottom: 1px solid var(--grid); white-space: nowrap; }
th { font-size: 11px; font-weight: 660; letter-spacing: 0.05em; text-transform: uppercase; color: var(--muted); }
th:first-child, td:first-child { text-align: left; }
td.num { font-variant-numeric: tabular-nums; }
tbody tr:hover { background: color-mix(in srgb, var(--text-primary) 4%, transparent); }
.table-scroll { overflow-x: auto; margin: 0 -20px; padding: 0 20px; }

.swatch { display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 7px; vertical-align: baseline; }
.bar-cell { position: relative; }
.bar {
  position: absolute; left: 10px; bottom: 3px; height: 3px;
  background: var(--bc); border-radius: 2px; opacity: 0.55;
}
.delta { font-variant-numeric: tabular-nums; font-weight: 580; }
.delta.up { color: var(--delta-up); }
.delta.down { color: var(--delta-down); }
.delta.flat { color: var(--muted); font-weight: 500; }

.heat td.cell { text-align: center; font-variant-numeric: tabular-nums; font-size: 12.5px; padding: 0; }
.heat td.cell div { padding: 9px 6px; border-radius: 4px; margin: 2px; font-weight: 560; }
.heat th.rot { font-size: 11px; text-align: center; }

.legend { display: flex; flex-wrap: wrap; gap: 16px; margin-top: 14px; font-size: 12.5px; color: var(--text-secondary); }
.legend span.key { display: inline-flex; align-items: center; gap: 6px; }

.flag { display: inline-block; font-size: 11px; font-weight: 640; padding: 1px 6px; border-radius: 4px; border: 1px solid var(--border); color: var(--text-secondary); margin-left: 6px; }
.flag.trap { color: var(--critical); border-color: color-mix(in srgb, var(--critical) 40%, transparent); }

details { border-top: 1px solid var(--grid); }
details > summary { cursor: pointer; padding: 11px 2px; font-size: 14px; font-weight: 560; list-style: none; display: flex; gap: 12px; align-items: center; }
details > summary > span:first-of-type { margin-right: auto; }
details > summary::-webkit-details-marker { display: none; }
details > summary::before { content: "▸"; color: var(--muted); margin-right: 8px; transition: transform .15s; display: inline-block; }
details[open] > summary::before { transform: rotate(90deg); }
details .body { padding: 4px 0 18px; }
.sm { font-size: 12.5px; color: var(--text-secondary); }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.empty-note { color: var(--muted); font-size: 13.5px; padding: 20px 0; text-align: center; }

svg text { fill: var(--text-secondary); font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
svg .axis-line { stroke: var(--axis); stroke-width: 1; }
svg .grid-line { stroke: var(--grid); stroke-width: 1; }
svg .pt-label { fill: var(--text-primary); font-size: 11.5px; font-weight: 560; }
.chart-wrap { overflow-x: auto; margin: 0 -8px; }

@media (max-width: 640px) {
  .wrap { padding: 20px 16px 72px; }
  h1 { font-size: 20px; }
  .card { padding: 16px; }
  .table-scroll { margin: 0 -16px; padding: 0 16px; }
}
</style>
</head>
<body>
<div class="wrap">

<header class="page">
  <h1>__TITLE__</h1>
  <p class="sub">Deterministic scoring of LLM-authored scintillate specs &middot; report generated __GENERATED__</p>
</header>

<div class="card">
  <div class="controls">
    <div class="field">
      <label for="runSel">Run</label>
      <select id="runSel"></select>
    </div>
    <div class="field">
      <label for="cmpSel">Compare against</label>
      <select id="cmpSel"></select>
    </div>
    <div class="field" style="min-width:150px;flex:0 1 150px">
      <label for="xAxis">Frontier x-axis</label>
      <select id="xAxis">
        <option value="usd">Cost per task (USD)</option>
        <option value="latency">Latency (s)</option>
        <option value="tokens">Output tokens</option>
      </select>
    </div>
    <button id="themeBtn" type="button">Toggle theme</button>
  </div>
  <div id="runMeta" class="sm" style="margin-top:14px"></div>
</div>

<div id="banners"></div>

<div class="card">
  <h2>Tier verdict</h2>
  <p class="hint">Best model in each roster tier on this run, by mean quality across all tasks.</p>
  <div class="tiers" id="tierCards"></div>
</div>

<div class="card">
  <h2>Cost&ndash;quality frontier</h2>
  <p class="hint">Where to draw the tier lines. Up and to the left is better. Quality and cost are never blended into one number &mdash; the trade-off is yours to make.</p>
  <div class="chart-wrap"><svg id="frontier" role="img" aria-label="Quality against cost per task by model"></svg></div>
  <div class="legend" id="frontierLegend"></div>
</div>

<div class="card">
  <h2>Leaderboard</h2>
  <p class="hint">Mean over every task and repeat. &Delta; compares against the selected comparison run.</p>
  <div class="table-scroll"><table id="board"></table></div>
  <div class="legend">
    <span class="key"><strong>Gate&nbsp;pass</strong> fraction of attempts that parsed, resolved and rendered</span>
    <span class="key"><strong>Invented</strong> attempts using element types scintillate has no schema for</span>
  </div>
</div>

<div class="card">
  <h2>Model &times; task quality</h2>
  <p class="hint">Mean quality per cell. Blank cells were not run. Hover a cell for the breakdown.</p>
  <div class="table-scroll"><table id="heat" class="heat"></table></div>
  <div class="legend" id="heatLegend"></div>
</div>

<div class="card">
  <h2>Failure analysis</h2>
  <p class="hint">Which gate stopped each failed attempt. This is what to fix first &mdash; in the model roster or in scintillate.</p>
  <div class="table-scroll"><table id="fails"></table></div>
</div>

<div class="card">
  <h2>Per-task detail</h2>
  <p class="hint">Check-level pass rates. A check every model fails is usually an unclear prompt or a scintillate gap, not a model gap.</p>
  <div id="taskDetail"></div>
</div>

<script>
const RUNS = __DATA__;

const TIER_COLOR = {
  cheap: "var(--tier-cheap)", balanced: "var(--tier-balanced)",
  smart: "var(--tier-smart)", unlisted: "var(--tier-unlisted)"
};
const TIER_ORDER = ["cheap", "balanced", "smart", "unlisted"];
const SEQ = ["--seq-100","--seq-200","--seq-300","--seq-400","--seq-500","--seq-600","--seq-700"];

const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const pct = v => (v == null || Number.isNaN(v)) ? "&ndash;" : (v * 100).toFixed(0) + "%";
const f2 = v => (v == null || Number.isNaN(v)) ? "&ndash;" : v.toFixed(2);
const usd = v => v == null ? "n/a" : (v < 0.01 ? "$" + v.toFixed(4) : "$" + v.toFixed(3));

function seqColor(v) {
  if (v == null || Number.isNaN(v)) return null;
  const i = Math.min(SEQ.length - 1, Math.max(0, Math.round(v * (SEQ.length - 1))));
  return { varName: SEQ[i], idx: i };
}

// -------------------------------------------------------------- run plumbing
function runLabel(r) {
  const m = r.meta || {};
  const git = m.git || {};
  const bits = [m.run_id];
  if (m.label) bits.push(m.label);
  if (git.short_sha) bits.push(git.short_sha + (git.dirty ? "+dirty" : ""));
  return bits.join("  ·  ");
}

function initSelectors() {
  const runSel = $("runSel"), cmpSel = $("cmpSel");
  RUNS.forEach((r, i) => {
    runSel.add(new Option(runLabel(r), String(i)));
    cmpSel.add(new Option(runLabel(r), String(i)));
  });
  cmpSel.add(new Option("— none —", "-1"), 0);
  runSel.value = "0";
  cmpSel.value = RUNS.length > 1 ? "1" : "-1";
  runSel.onchange = cmpSel.onchange = $("xAxis").onchange = render;
}

const curRun = () => RUNS[+$("runSel").value] || null;
const cmpRun = () => { const i = +$("cmpSel").value; return i >= 0 ? RUNS[i] : null; };

// --------------------------------------------------------------------- meta
function renderMeta(run) {
  const m = run.meta || {}, g = m.git || {};
  const parts = [
    ["Tasks", (m.tasks || []).length],
    ["Models", (m.models || []).length],
    ["Repeats", m.repeats],
    ["Attempts", (run.rows || []).length],
    ["Commit", (g.short_sha || "?") + " on " + (g.branch || "?")],
    ["Harness", "v" + (m.harness_version || "?") + " / prompt v" + (m.prompt_version || "?")],
    ["Elapsed", m.elapsed_s ? Math.round(m.elapsed_s) + "s" : "–"],
  ];
  $("runMeta").innerHTML = parts
    .map(([k, v]) => `<strong>${esc(k)}:</strong> ${esc(v)}`).join(" &nbsp;·&nbsp; ")
    + (g.subject ? `<br><span style="color:var(--muted)">${esc(g.subject)}</span>` : "");
}

function renderBanners(run, cmp) {
  const out = [];
  const m = run.meta || {}, g = m.git || {};
  if (g.dirty) {
    out.push(["warn", "!",
      `This run was made from a dirty working tree (${g.dirty_files} modified file(s)). ` +
      `The commit ${esc(g.short_sha || "")} does not fully describe the scintillate code that produced these scores.`]);
  }
  if (cmp) {
    const cm = cmp.meta || {};
    if (cm.harness_version !== m.harness_version || cm.prompt_version !== m.prompt_version) {
      out.push(["crit", "✕",
        `Not comparable: the compared runs used different harness/prompt versions ` +
        `(v${esc(m.harness_version)}/v${esc(m.prompt_version)} vs v${esc(cm.harness_version)}/v${esc(cm.prompt_version)}). ` +
        `Task definitions or prompts changed, so deltas below mix model behaviour with grading changes.`]);
    }
    if (cm.repeats !== m.repeats) {
      out.push(["warn", "!",
        `Repeat counts differ (${esc(m.repeats)} vs ${esc(cm.repeats)}). The run with fewer repeats has noisier means.`]);
    }
  }
  const lowRep = (m.repeats || 0) < 3;
  if (lowRep) {
    out.push(["warn", "!",
      `Only ${esc(m.repeats)} repeat(s) per cell. LLM output varies run to run; with fewer than 3 repeats ` +
      `the spread is likely larger than any effect you are trying to measure.`]);
  }
  const callErrs = (run.rows || []).filter(r => r.call_error).length;
  if (callErrs) {
    out.push(["crit", "✕",
      `${callErrs} attempt(s) failed before grading (transport, quota or unknown model id). ` +
      `Those score zero — check they are not being read as poor model quality.`]);
  }
  $("banners").innerHTML = out.map(([k, i, t]) =>
    `<div class="banner ${k}"><span class="ico">${i}</span><span>${t}</span></div>`).join("");
}

// ---------------------------------------------------------------- tier cards
function renderTiers(run) {
  const tiers = (run.meta || {}).tiers || {};
  const models = ((run.summary || {}).models) || [];
  const names = TIER_ORDER.filter(t => models.some(m => m.tier === t) || tiers[t]);
  $("tierCards").innerHTML = names.map(t => {
    const pool = models.filter(m => m.tier === t).sort((a, b) => b.quality_mean - a.quality_mean);
    const info = tiers[t] || {};
    const color = TIER_COLOR[t] || TIER_COLOR.unlisted;
    if (!pool.length) {
      return `<div class="tier empty" style="--tc:${color}">
        <div class="name">${esc(info.label || t)}</div>
        <div class="winner">no model run in this tier</div>
        <div class="intent">${esc(info.intent || "")}</div></div>`;
    }
    const w = pool[0];
    const cost = w.usd_per_task == null ? "cost unpriced" : usd(w.usd_per_task) + " / task";
    return `<div class="tier" style="--tc:${color}">
      <div class="name">${esc(info.label || t)}</div>
      <div class="winner">${esc(w.display || w.model)}</div>
      <div class="stat">${f2(w.quality_mean)}<small> / 1.00 quality</small></div>
      <div class="meta">${pct(w.gate_pass_rate)} gate pass &nbsp;·&nbsp; ${esc(cost)}
        ${pool.length > 1 ? `<br>${pool.length - 1} other model(s) in tier` : ""}</div>
      <div class="intent">${esc(info.intent || "")}</div>
    </div>`;
  }).join("");
}

// ------------------------------------------------------------------ frontier
function renderFrontier(run) {
  const svg = $("frontier");
  const models = (((run.summary || {}).models) || []).slice();
  const mode = $("xAxis").value;
  const xOf = m => mode === "usd" ? m.usd_per_task
            : mode === "latency" ? m.latency_mean
            : (m.n_attempts ? null : null);
  const xLabel = mode === "usd" ? "Cost per task (USD, log scale)"
               : mode === "latency" ? "Mean latency per task (s)"
               : "Mean output tokens per task";

  let pts = models.map(m => {
    let x = mode === "usd" ? m.usd_per_task : mode === "latency" ? m.latency_mean : tokensFor(run, m.model);
    return { ...m, x, y: m.quality_mean };
  }).filter(p => p.x != null && !Number.isNaN(p.x) && p.x > 0);

  const unpriced = models.length - pts.length;

  if (!pts.length) {
    svg.innerHTML = "";
    svg.setAttribute("viewBox", "0 0 600 80");
    svg.setAttribute("height", "80");
    svg.innerHTML = `<text x="16" y="44" font-size="13">No ${mode === "usd" ? "priced" : "timed"} models in this run — set prices in bench/models.json or switch the x-axis.</text>`;
    $("frontierLegend").innerHTML = "";
    return;
  }

  const W = 880, H = 420, P = { t: 22, r: 130, b: 54, l: 56 };
  const iw = W - P.l - P.r, ih = H - P.t - P.b;
  const log = mode === "usd";

  const xs = pts.map(p => p.x);
  let xmin = Math.min(...xs), xmax = Math.max(...xs);
  if (xmin === xmax) { xmin *= 0.5; xmax *= 2; }
  const tx = v => log
    ? P.l + (Math.log10(v) - Math.log10(xmin)) / (Math.log10(xmax) - Math.log10(xmin)) * iw
    : P.l + (v - 0) / (xmax * 1.08) * iw;
  const ty = v => P.t + (1 - v) * ih;

  const parts = [];
  // y grid
  for (let v = 0; v <= 1.0001; v += 0.25) {
    parts.push(`<line class="grid-line" x1="${P.l}" y1="${ty(v).toFixed(1)}" x2="${P.l + iw}" y2="${ty(v).toFixed(1)}"/>`);
    parts.push(`<text x="${P.l - 10}" y="${(ty(v) + 4).toFixed(1)}" text-anchor="end" font-size="11">${v.toFixed(2)}</text>`);
  }
  // x ticks
  const xticks = log ? logTicks(xmin, xmax) : linTicks(0, xmax * 1.08, 5);
  xticks.forEach(v => {
    const x = tx(v);
    if (x < P.l - 1 || x > P.l + iw + 1) return;
    parts.push(`<line class="grid-line" x1="${x.toFixed(1)}" y1="${P.t}" x2="${x.toFixed(1)}" y2="${P.t + ih}"/>`);
    parts.push(`<text x="${x.toFixed(1)}" y="${P.t + ih + 20}" text-anchor="middle" font-size="11">${esc(fmtTick(v, mode))}</text>`);
  });
  parts.push(`<line class="axis-line" x1="${P.l}" y1="${P.t + ih}" x2="${P.l + iw}" y2="${P.t + ih}"/>`);
  parts.push(`<line class="axis-line" x1="${P.l}" y1="${P.t}" x2="${P.l}" y2="${P.t + ih}"/>`);
  parts.push(`<text x="${P.l + iw / 2}" y="${H - 12}" text-anchor="middle" font-size="12">${esc(xLabel)}</text>`);
  parts.push(`<text transform="translate(15 ${P.t + ih / 2}) rotate(-90)" text-anchor="middle" font-size="12">Mean quality (0–1)</text>`);

  // Pareto frontier: nothing is both cheaper and better.
  const front = pts.slice().sort((a, b) => a.x - b.x).filter((p, i, arr) =>
    !arr.some(q => q.x <= p.x && q.y > p.y));
  if (front.length > 1) {
    parts.push(`<polyline fill="none" stroke="var(--axis)" stroke-width="1.5"
      stroke-dasharray="5 4" points="${front.map(p => `${tx(p.x).toFixed(1)},${ty(p.y).toFixed(1)}`).join(" ")}"/>`);
  }

  pts.sort((a, b) => b.y - a.y);
  pts.forEach(p => {
    const c = TIER_COLOR[p.tier] || TIER_COLOR.unlisted;
    const x = tx(p.x), y = ty(p.y);
    const onFront = front.includes(p);
    parts.push(
      `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="7" fill="${c}"
        stroke="var(--surface-1)" stroke-width="2">
        <title>${esc(p.display || p.model)} — quality ${f2(p.y)}, ${esc(fmtTick(p.x, mode))}, gate pass ${pct(p.gate_pass_rate)}</title>
      </circle>`);
    const right = x < P.l + iw * 0.72;
    parts.push(`<text class="pt-label" x="${(x + (right ? 12 : -12)).toFixed(1)}" y="${(y + 4).toFixed(1)}"
      text-anchor="${right ? "start" : "end"}">${esc(p.display || p.model)}${onFront ? " ★" : ""}</text>`);
  });

  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("width", "100%");
  svg.style.minWidth = "620px";
  svg.style.height = "auto";
  svg.innerHTML = parts.join("");

  $("frontierLegend").innerHTML =
    TIER_ORDER.filter(t => pts.some(p => p.tier === t)).map(t =>
      `<span class="key"><span class="swatch" style="background:${TIER_COLOR[t]}"></span>${esc(((run.meta || {}).tiers || {})[t]?.label || t)}</span>`
    ).join("")
    + `<span class="key">★ on the cost–quality frontier</span>`
    + (unpriced ? `<span class="key" style="color:var(--muted)">${unpriced} model(s) hidden — no price set</span>` : "");
}

function tokensFor(run, modelId) {
  const rows = (run.rows || []).filter(r => r.model === modelId);
  if (!rows.length) return null;
  const t = rows.reduce((s, r) => s + ((r.cost || {}).output_tokens || 0), 0) / rows.length;
  return t > 0 ? t : null;
}
function logTicks(lo, hi) {
  const out = [];
  for (let e = Math.floor(Math.log10(lo)); e <= Math.ceil(Math.log10(hi)); e++)
    for (const m of [1, 2, 5]) { const v = m * Math.pow(10, e); if (v >= lo * 0.9 && v <= hi * 1.1) out.push(v); }
  return out.length ? out : [lo, hi];
}
function linTicks(lo, hi, n) {
  const out = []; for (let i = 0; i <= n; i++) out.push(lo + (hi - lo) * i / n); return out;
}
function fmtTick(v, mode) {
  if (mode === "usd") return v < 0.01 ? "$" + v.toFixed(4) : v < 1 ? "$" + v.toFixed(3) : "$" + v.toFixed(2);
  if (mode === "latency") return v.toFixed(v < 10 ? 1 : 0) + "s";
  return v >= 1000 ? (v / 1000).toFixed(1) + "k" : v.toFixed(0);
}

// --------------------------------------------------------------- leaderboard
function renderBoard(run, cmp) {
  const models = ((run.summary || {}).models) || [];
  const prev = {};
  if (cmp) (((cmp.summary || {}).models) || []).forEach(m => prev[m.model] = m);

  const head = `<thead><tr>
    <th>Model</th><th>Tier</th><th>Quality</th>${cmp ? "<th>Δ</th>" : ""}
    <th>Gate pass</th><th>Invented</th><th>Task</th><th>Geom</th>
    <th>Easy</th><th>Medium</th><th>Hard</th><th>Latency</th><th>Cost / task</th>
  </tr></thead>`;

  const body = models.map(m => {
    const p = prev[m.model];
    const d = p ? m.quality_mean - p.quality_mean : null;
    const bd = m.by_difficulty || {};
    const c = TIER_COLOR[m.tier] || TIER_COLOR.unlisted;
    return `<tr>
      <td><span class="swatch" style="background:${c}"></span>${esc(m.display || m.model)}</td>
      <td style="text-align:left;color:var(--text-secondary)">${esc(m.tier)}</td>
      <td class="num bar-cell"><strong>${f2(m.quality_mean)}</strong>
        <span class="bar" style="--bc:${c};width:${(m.quality_mean * 54).toFixed(0)}px"></span></td>
      ${cmp ? `<td class="num">${deltaCell(d)}</td>` : ""}
      <td class="num">${pct(m.gate_pass_rate)}</td>
      <td class="num" ${m.invented_types_rate > 0 ? 'style="color:var(--critical);font-weight:600"' : ""}>${pct(m.invented_types_rate)}</td>
      <td class="num">${f2(m.task_mean)}</td>
      <td class="num">${f2(m.geometry_mean)}</td>
      <td class="num">${bd.easy == null ? "&ndash;" : f2(bd.easy)}</td>
      <td class="num">${bd.medium == null ? "&ndash;" : f2(bd.medium)}</td>
      <td class="num">${bd.hard == null ? "&ndash;" : f2(bd.hard)}</td>
      <td class="num">${m.latency_mean ? m.latency_mean.toFixed(1) + "s" : "&ndash;"}</td>
      <td class="num">${esc(usd(m.usd_per_task))}</td>
    </tr>`;
  }).join("");

  $("board").innerHTML = models.length
    ? head + "<tbody>" + body + "</tbody>"
    : `<tbody><tr><td class="empty-note">No models in this run.</td></tr></tbody>`;
}

function deltaCell(d) {
  if (d == null) return `<span class="delta flat">new</span>`;
  if (Math.abs(d) < 0.005) return `<span class="delta flat">— 0.00</span>`;
  const up = d > 0;
  return `<span class="delta ${up ? "up" : "down"}">${up ? "▲" : "▼"} ${Math.abs(d).toFixed(2)}</span>`;
}

// ------------------------------------------------------------------- heatmap
function renderHeat(run) {
  const cells = ((run.summary || {}).cells) || [];
  if (!cells.length) { $("heat").innerHTML = `<tbody><tr><td class="empty-note">No data.</td></tr></tbody>`; return; }
  const models = ((run.summary || {}).models) || [];
  const taskMeta = ((run.meta || {}).tasks) || [];
  const tasks = taskMeta.length ? taskMeta.map(t => t.id) : [...new Set(cells.map(c => c.task))];
  const metaById = Object.fromEntries(taskMeta.map(t => [t.id, t]));
  const byKey = {};
  cells.forEach(c => byKey[c.model + "|" + c.task] = c);

  const head = `<thead><tr><th>Model</th>${tasks.map(t => {
    const tm = metaById[t] || {};
    return `<th class="rot" title="${esc(tm.notes || "")}">${esc(t)}<br>
      <span style="font-weight:500;color:var(--muted)">${esc(tm.difficulty || "")}${tm.trap ? " · trap" : ""}</span></th>`;
  }).join("")}</tr></thead>`;

  const body = models.map(m => {
    const tds = tasks.map(t => {
      const c = byKey[m.model + "|" + t];
      if (!c) return `<td class="cell"><div style="color:var(--muted)">&ndash;</div></td>`;
      const s = seqColor(c.quality_mean);
      const ink = s.idx >= 4 ? "#ffffff" : "#0b0b0b";
      const spread = c.quality_stdev > 0.001 ? ` ±${c.quality_stdev.toFixed(2)}` : "";
      const tip = `${m.display || m.model} — ${t}\nquality ${f2(c.quality_mean)}${spread} over ${c.n} rep(s)` +
        `\ngate pass ${pct(c.gate_pass_rate)} · task ${f2(c.task_mean)} · geom ${f2(c.geometry_mean)}` +
        (Object.keys(c.gate_failures || {}).length ? `\nfailed gates: ${Object.entries(c.gate_failures).map(([k, v]) => k + "×" + v).join(", ")}` : "");
      return `<td class="cell"><div style="background:var(${s.varName});color:${ink}" title="${esc(tip)}">
        ${f2(c.quality_mean)}<span style="font-weight:400;opacity:.75;font-size:11px">${esc(spread)}</span></div></td>`;
    }).join("");
    const c = TIER_COLOR[m.tier] || TIER_COLOR.unlisted;
    return `<tr><td><span class="swatch" style="background:${c}"></span>${esc(m.display || m.model)}</td>${tds}</tr>`;
  }).join("");

  $("heat").innerHTML = head + "<tbody>" + body + "</tbody>";
  $("heatLegend").innerHTML = `<span class="key">Quality</span>` + SEQ.map((v, i) =>
    `<span class="key"><span class="swatch" style="background:var(${v});width:20px;height:11px"></span>${(i / (SEQ.length - 1)).toFixed(2)}</span>`
  ).join("") + `<span class="key" style="color:var(--muted)">± is the standard deviation across repeats</span>`;
}

// ---------------------------------------------------------- failure analysis
function renderFails(run) {
  const rows = run.rows || [];
  const byModel = {};
  const gateNames = new Set();
  rows.forEach(r => {
    const m = byModel[r.model] ||= { display: r.display || r.model, tier: r.tier, total: 0, gates: {} };
    m.total++;
    (r.gates || []).forEach(g => {
      if (g.passed === false) { m.gates[g.name] = (m.gates[g.name] || 0) + 1; gateNames.add(g.name); }
    });
  });
  const names = [...gateNames].sort();
  if (!names.length) {
    $("fails").innerHTML = `<tbody><tr><td class="empty-note">No gate failures in this run — every attempt parsed, resolved and rendered.</td></tr></tbody>`;
    return;
  }
  const head = `<thead><tr><th>Model</th>${names.map(n =>
    `<th>${esc(n.replace(/_/g, " "))}</th>`).join("")}<th>Attempts</th></tr></thead>`;
  const body = Object.entries(byModel).map(([id, m]) => {
    const c = TIER_COLOR[m.tier] || TIER_COLOR.unlisted;
    return `<tr><td><span class="swatch" style="background:${c}"></span>${esc(m.display)}</td>` +
      names.map(n => {
        const v = m.gates[n] || 0;
        const style = v ? `color:var(--critical);font-weight:620` : `color:var(--muted)`;
        return `<td class="num" style="${style}">${v || "·"}</td>`;
      }).join("") +
      `<td class="num" style="color:var(--text-secondary)">${m.total}</td></tr>`;
  }).join("");
  $("fails").innerHTML = head + "<tbody>" + body + "</tbody>";
}

// ------------------------------------------------------------- task drilldown
function renderTaskDetail(run) {
  const rows = run.rows || [];
  const taskMeta = ((run.meta || {}).tasks) || [];
  if (!taskMeta.length) { $("taskDetail").innerHTML = `<p class="empty-note">No task metadata.</p>`; return; }

  $("taskDetail").innerHTML = taskMeta.map(t => {
    const tRows = rows.filter(r => r.task === t.id);
    if (!tRows.length) return "";
    const mean = tRows.reduce((s, r) => s + r.quality, 0) / tRows.length;
    const models = [...new Set(tRows.map(r => r.model))];

    const head = `<thead><tr><th>Check</th>${models.map(m =>
      `<th>${esc((tRows.find(r => r.model === m) || {}).display || m)}</th>`).join("")}</tr></thead>`;
    const body = (t.checks || []).map(ck => {
      const tds = models.map(m => {
        const mr = tRows.filter(r => r.model === m);
        const passed = mr.filter(r => (r.checks || {})[ck]).length;
        const rate = mr.length ? passed / mr.length : null;
        const color = rate === 1 ? "var(--good)" : rate === 0 ? "var(--critical)" : "var(--text-secondary)";
        const mark = rate === 1 ? "✓" : rate === 0 ? "✕" : "◐";
        return `<td class="num" style="color:${color}">${mark} ${pct(rate)}</td>`;
      }).join("");
      return `<tr><td class="mono">${esc(ck)}</td>${tds}</tr>`;
    }).join("");

    const notes = [...new Set(tRows.flatMap(r => r.parse_notes || []))];
    const invented = [...new Set(tRows.flatMap(r => r.unsupported_types || []))];

    return `<details>
      <summary><span>${esc(t.id)}
        <span class="flag">${esc(t.difficulty)}</span>
        <span class="flag">${esc(t.kind)}</span>
        ${t.trap ? '<span class="flag trap">trap</span>' : ""}</span>
        <span class="sm">mean quality ${f2(mean)} over ${tRows.length} attempt(s)</span></summary>
      <div class="body">
        ${t.notes ? `<p class="sm" style="margin:0 0 14px">${esc(t.notes)}</p>` : ""}
        ${invented.length ? `<p class="sm" style="color:var(--critical);margin:0 0 12px">
          Invented element types seen: <span class="mono">${esc(invented.join(", "))}</span></p>` : ""}
        ${notes.length ? `<p class="sm" style="margin:0 0 12px">Parser leniency applied: ${esc(notes.join("; "))}</p>` : ""}
        <div class="table-scroll"><table>${head}<tbody>${body}</tbody></table></div>
      </div></details>`;
  }).join("");
}

// -------------------------------------------------------------------- driver
function render() {
  const run = curRun();
  if (!run) return;
  const cmpIdx = +$("cmpSel").value;
  const cmp = (cmpIdx >= 0 && RUNS[cmpIdx] !== run) ? RUNS[cmpIdx] : null;
  renderMeta(run);
  renderBanners(run, cmp);
  renderTiers(run);
  renderFrontier(run);
  renderBoard(run, cmp);
  renderHeat(run);
  renderFails(run);
  renderTaskDetail(run);
}

$("themeBtn").onclick = () => {
  const cur = document.documentElement.getAttribute("data-theme");
  const dark = cur ? cur === "dark"
    : window.matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.setAttribute("data-theme", dark ? "light" : "dark");
  render();
};

if (!RUNS.length) {
  document.querySelector(".wrap").innerHTML =
    `<header class="page"><h1>__TITLE__</h1></header>
     <div class="card"><p class="empty-note">No runs found. Run <span class="mono">python -m bench run</span> first.</p></div>`;
} else {
  initSelectors();
  render();
}
</script>
</div>
</body>
</html>
"""


# ══════════════════════════════════════════════════════════════════════════
# Pipeline track report
#
# One tool, two views: `python -m bench report` renders the single-author
# report above and the pipeline page below from the same results tree. The
# pipeline page is server-rendered so it works with JavaScript disabled, and it
# embeds the raw data as JSON for anyone who wants to take it apart.
# ══════════════════════════════════════════════════════════════════════════

PIPELINE_DATA_MARKER = "window.PIPELINE_DATA = "

_TIER_TITLES = {
    "best": "Best",
    "best_private": "Best private",
    "fast": "Fast",
    "cheap": "Cheap",
}

_TIER_INTENT = {
    "best": "Highest measured quality, privacy not constrained (public fixtures only).",
    "best_private": "Highest measured quality where every stage, fallback, critic and vision call stays private.",
    "fast": "Lowest end-to-end p95 latency among configurations that clear the hard gates.",
    "cheap": "Lowest cost per accepted figure, counting failures, critic and repair calls.",
}


def _fmt_usd(value: Any) -> str:
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if number == 0:
        return "$0"
    if number < 0.01:
        return f"${number:.4f}"
    return f"${number:.2f}" if number >= 1 else f"${number:.3f}"


def _fmt_pct(value: Any) -> str:
    if value is None:
        return "n/a"
    try:
        return f"{float(value) * 100:.0f}%"
    except (TypeError, ValueError):
        return "n/a"


def _fmt_s(value: Any) -> str:
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.1f}s"
    except (TypeError, ValueError):
        return "n/a"


def _safe_svg(svg: str) -> str:
    """Defence in depth: the app already sanitises, this refuses anyway."""
    import re as _re

    text = _re.sub(r"<\s*(script|foreignObject|iframe)\b.*?<\s*/\s*\1\s*>", "", svg or "",
                   flags=_re.I | _re.S)
    text = _re.sub(r"\son[a-z]+\s*=\s*\"[^\"]*\"", "", text, flags=_re.I)
    text = _re.sub(r"\son[a-z]+\s*=\s*'[^']*'", "", text, flags=_re.I)
    return text


def _badge(state: str) -> str:
    label = {
        "measured": "MEASURED",
        "provisional": "NOT MEASURED - provisional",
        "insufficient_samples": "NOT ENOUGH SAMPLES",
        "no_eligible_config": "NO ELIGIBLE CONFIG",
    }.get(state, state.upper().replace("_", " "))
    return f'<span class="badge badge-{html.escape(state)}">{html.escape(label)}</span>'


def _tier_card(key: str, tier: Dict[str, Any]) -> str:
    state = str(tier.get("state") or "provisional")
    config_label = tier.get("config_label") or "—"
    evidence = tier.get("evidence") or {}
    notes = [str(n) for n in (tier.get("notes") or [])]

    rows = ""
    if evidence:
        rows = f"""
      <dl class="evidence">
        <div><dt>Samples</dt><dd>{html.escape(str(evidence.get('n')))}</dd></div>
        <div><dt>Cases</dt><dd>{html.escape(str(evidence.get('cases')))}</dd></div>
        <div><dt>Quality</dt><dd>{html.escape(_fmt_pct(evidence.get('quality_mean')))}</dd></div>
        <div><dt>Accepted</dt><dd>{html.escape(_fmt_pct(evidence.get('accepted_rate')))}</dd></div>
        <div><dt>p50 wall (pooled)</dt><dd>{html.escape(_fmt_s(evidence.get('latency_p50')))}</dd></div>
        <div><dt>p95 wall (pooled)</dt><dd>{html.escape(_fmt_s(evidence.get('latency_p95')))}
          {' (' + html.escape(str(evidence.get('latency_samples'))) + ' samples)' if evidence.get('latency_samples') else ' (no sample)'}</dd></div>
        <div><dt>Missing wall timing</dt><dd>{html.escape(str(evidence.get('latency_missing')))}</dd></div>
        <div><dt>Spend</dt><dd>{html.escape(_fmt_usd(evidence.get('usd_total')))}</dd></div>
        <div><dt>Per accepted figure</dt><dd>{html.escape(_fmt_usd(evidence.get('cost_per_success')))}</dd></div>
      </dl>"""

    note_html = "".join(f"<li>{html.escape(n)}</li>" for n in notes)
    return f"""
    <section class="tier-card tier-{html.escape(key)}" aria-labelledby="tier-{html.escape(key)}-h">
      <header>
        <h3 id="tier-{html.escape(key)}-h">{html.escape(_TIER_TITLES.get(key, key))}</h3>
        {_badge(state)}
      </header>
      <p class="intent">{html.escape(_TIER_INTENT.get(key, ''))}</p>
      <p class="winner">{html.escape(str(config_label))}</p>
      {rows}
      {f'<ul class="notes">{note_html}</ul>' if note_html else ''}
    </section>"""


def _stage_table(config: Dict[str, Any]) -> str:
    rows = []
    for stage in config.get("stages") or []:
        cat = stage.get("catalog") or {}
        fallbacks = stage.get("fallback") or []
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(stage.get('role')))}</td>"
            f"<td class='mono'>{html.escape(str(stage.get('model')))}</td>"
            f"<td>{html.escape(str(stage.get('effort') or 'default'))}</td>"
            f"<td><span class='priv priv-{html.escape(str(stage.get('privacy') or 'unknown'))}'>"
            f"{html.escape(str(stage.get('privacy') or 'unknown'))}</span></td>"
            f"<td>{html.escape(_fmt_usd(cat.get('input_usd')))} / {html.escape(_fmt_usd(cat.get('cache_usd')))} / "
            f"{html.escape(_fmt_usd(cat.get('output_usd')))}</td>"
            f"<td class='mono small'>{html.escape(', '.join(fallbacks) or '—')}</td>"
            "</tr>"
        )
    return (
        "<table class='stages'><caption>"
        f"{html.escape(str(config.get('label')))} — required privacy: "
        f"{html.escape(str(config.get('required_privacy')))}</caption>"
        "<thead><tr><th scope='col'>Stage</th><th scope='col'>Model</th><th scope='col'>Effort</th>"
        "<th scope='col'>Privacy</th><th scope='col'>In / cache / out per M</th>"
        "<th scope='col'>Fallbacks</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _cell_gallery(cells: List[Dict[str, Any]], rows: List[Dict[str, Any]], limit: int = 24) -> str:
    blocks: List[str] = []
    gate_warn_span = '<span class="cell-warn">gates failed</span>'
    no_figure = '<p class="muted">No rendered figure stored for this cell.</p>'
    for cell in cells[:limit]:
        match = [
            r for r in rows
            if r["config"] == cell["config"] and r["case"] == cell["case"] and r.get("rep", 0) == 0
        ]
        row = match[0] if match else None
        svg = _safe_svg(((row or {}).get("artifacts") or {}).get("svg") or "")
        failed = [g["name"] for g in (row or {}).get("grade", {}).get("gates", []) if g.get("passed") is False]
        checks = (row or {}).get("grade", {}).get("checks") or {}
        passed_checks = [k for k, v in checks.items() if v]
        failed_checks = [k for k, v in checks.items() if not v]
        critic = (row or {}).get("critic") or {}
        repair = (row or {}).get("repair") or {}
        findings = "".join(
            f"<li><strong>{html.escape(str(f.get('severity')))}</strong>: {html.escape(str(f.get('issue')))}</li>"
            for f in (critic.get("findings") or [])
        )
        finding_block = f'<ul class="findings">{findings}</ul>' if findings else ""
        blocks.append(
            "<details class='cell'>"
            f"<summary><span class='cell-title'>{html.escape(str(cell['case']))}</span>"
            f"<span class='cell-config'>{html.escape(str(cell['config_label']))}</span>"
            f"<span class='cell-score'>quality {html.escape(_fmt_pct(cell.get('quality_mean')))}</span>"
            f"{gate_warn_span if failed else ''}</summary>"
            "<div class='cell-body'>"
            f"<div class='figure'>{svg or no_figure}</div>"
            "<ul class='facts'>"
            f"<li>Accepted: {html.escape(_fmt_pct(cell.get('accepted_rate')))} of {html.escape(str(cell.get('n')))} attempt(s)</li>"
            f"<li>Checks passed: {html.escape(', '.join(passed_checks) or '—')}</li>"
            f"<li>Checks failed: {html.escape(', '.join(failed_checks) or '—')}</li>"
            f"<li>Gate failures: {html.escape(', '.join(failed) or 'none')}</li>"
            f"<li>Critic: {html.escape(str(critic.get('blocking', 0)))} blocking finding(s)"
            f"{', malformed output' if critic.get('malformed') else ''}</li>"
            f"<li>Repair: {'attempted' if repair.get('attempted') else 'not needed'}"
            f"{(', drift detected' if repair.get('drift') else '')}</li>"
            "</ul>"
            f"{finding_block}"
            "</div></details>"
        )
    extra = (
        f"<p class='muted'>Showing {len(blocks)} of {len(cells)} cells. Full rows are in run.json.</p>"
        if len(cells) > len(blocks)
        else ""
    )
    return "".join(blocks) + extra


def _config_table(configs: List[Dict[str, Any]]) -> str:
    if not configs:
        return "<p class='muted'>No configuration summaries in this run.</p>"
    rows = []
    for c in configs:
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(c.get('label')))}</td>"
            f"<td>{html.escape(str(c.get('tier')))}</td>"
            f"<td>{html.escape(str(c.get('required_privacy')))}</td>"
            f"<td>{html.escape(str(c.get('n')))}</td>"
            f"<td>{html.escape(str(c.get('cases')))}</td>"
            f"<td>{html.escape(_fmt_pct(c.get('quality_mean')))}</td>"
            f"<td>{html.escape(_fmt_pct(c.get('accepted_rate')))}</td>"
            f"<td>{html.escape(_fmt_s(c.get('latency_p50')))}</td>"
            f"<td>{html.escape(_fmt_s(c.get('latency_p95')))}</td>"
            f"<td>{html.escape(str(c.get('latency_samples')))}"
            f"{' / missing ' + html.escape(str(c.get('latency_missing'))) if c.get('latency_missing') else ''}</td>"
            f"<td>{html.escape(_fmt_usd(c.get('usd_total')))}</td>"
            f"<td>{html.escape(_fmt_usd(c.get('cost_per_success')))}</td>"
            "</tr>"
        )
    return (
        "<table class='compare'><caption>Figure-generation configurations only. Controls and the "
        "clarification case are reported on their own lanes below and never enter this ranking. "
        "Latency is the pooled end-to-end wall clock (validation, render and cleanup included); "
        "quantiles are taken over every attempt, not over per-cell maxima.</caption>"
        "<thead><tr><th scope='col'>Config</th><th scope='col'>Tier</th><th scope='col'>Privacy</th>"
        "<th scope='col'>Samples</th><th scope='col'>Cases</th><th scope='col'>Quality</th>"
        "<th scope='col'>Accepted</th><th scope='col'>p50 wall</th><th scope='col'>p95 wall</th>"
        "<th scope='col'>Wall samples</th><th scope='col'>Spend</th>"
        "<th scope='col'>Per accepted figure</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


_LANE_TITLES = {
    "clarification": "Clarification lane — scored on asking before spending, not on figure quality",
    "critic_control": "Critic-control lane — fault recall and false allegations, not figure quality",
    "repair_control": "Repair-control lane — one-pass repair and drift, not figure quality",
    "unknown": "Unclassified lane — rows without a lane are excluded from every ranking",
}


def _lane_table(name: str, lane: Dict[str, Any]) -> str:
    configs = lane.get("configs") or []
    if not configs:
        return ""
    if name == "critic_control":
        head = (
            "<th scope='col'>Config</th><th scope='col'>Samples</th>"
            "<th scope='col'>Controls scored</th><th scope='col'>Passed</th>"
            "<th scope='col'>False allegations</th>"
            "<th scope='col'>Not measured (no critic stage)</th><th scope='col'>Spend</th>"
        )
        body = "".join(
            "<tr>"
            f"<td>{html.escape(str(c.get('label')))}</td>"
            f"<td>{html.escape(str(c.get('n')))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('control_scored', 0)))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('control_passed', 0)))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('false_allegations', 0)))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('not_measured_no_critic_stage', 0)))}</td>"
            f"<td>{html.escape(_fmt_usd(c.get('usd_total')))}</td>"
            "</tr>"
            for c in configs
        )
    elif name == "repair_control":
        head = (
            "<th scope='col'>Config</th><th scope='col'>Samples</th>"
            "<th scope='col'>Repairs attempted</th><th scope='col'>Faults cleared</th>"
            "<th scope='col'>Minimal</th><th scope='col'>Not measured (no repair stage)</th>"
            "<th scope='col'>Spend</th>"
        )
        body = "".join(
            "<tr>"
            f"<td>{html.escape(str(c.get('label')))}</td>"
            f"<td>{html.escape(str(c.get('n')))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('repair_attempted', 0)))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('repair_success', 0)))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('minimal_pass', 0)))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('not_measured_no_repair_stage', 0)))}</td>"
            f"<td>{html.escape(_fmt_usd(c.get('usd_total')))}</td>"
            "</tr>"
            for c in configs
        )
    elif name == "clarification":
        head = (
            "<th scope='col'>Config</th><th scope='col'>Samples</th>"
            "<th scope='col'>Asked before spending</th><th scope='col'>Builder dispatched</th>"
            "<th scope='col'>Spend</th>"
        )
        body = "".join(
            "<tr>"
            f"<td>{html.escape(str(c.get('label')))}</td>"
            f"<td>{html.escape(str(c.get('n')))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('clarification_correct', 0)))}</td>"
            f"<td>{html.escape(str((c.get('lane_metrics') or {}).get('builder_dispatched', 0)))}</td>"
            f"<td>{html.escape(_fmt_usd(c.get('usd_total')))}</td>"
            "</tr>"
            for c in configs
        )
    else:
        head = "<th scope='col'>Config</th><th scope='col'>Samples</th><th scope='col'>Spend</th>"
        body = "".join(
            "<tr>"
            f"<td>{html.escape(str(c.get('label')))}</td>"
            f"<td>{html.escape(str(c.get('n')))}</td>"
            f"<td>{html.escape(_fmt_usd(c.get('usd_total')))}</td>"
            "</tr>"
            for c in configs
        )
    return (
        f"<table class='compare'><caption>{html.escape(_LANE_TITLES.get(name, name))}</caption>"
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
    )


def _control_lanes_html(lanes: Dict[str, Any]) -> str:
    blocks = [
        _lane_table(name, lanes.get(name) or {})
        for name in ("clarification", "critic_control", "repair_control", "unknown")
        if (lanes.get(name) or {}).get("configs")
    ]
    if not blocks:
        return "<p class='muted'>No control or clarification cells in this campaign.</p>"
    return (
        "<p class='muted'>These lanes are contract checks. A configuration without a critic or "
        "repair stage is counted as <em>not measured</em> on that lane, not as a failure, and no "
        "control pass is counted as an accepted figure.</p>"
        + "".join(blocks)
    )


def _timing_table(timing: Dict[str, Any]) -> str:
    if not timing:
        return "<p class='muted'>No timing summary in this run.</p>"
    end = timing.get("end_to_end") or {}
    rows = [
        "<tr>"
        "<td>end to end (wall)</td>"
        f"<td>{html.escape(str(end.get('samples') or 0))}</td>"
        f"<td>{html.escape(_fmt_s(end.get('p50')))}</td>"
        f"<td>{html.escape(_fmt_s(end.get('p95')))}</td>"
        f"<td>{html.escape(str(len(end.get('missing_cells') or [])))}</td>"
        "</tr>"
    ]
    for role, info in (timing.get("stage") or {}).items():
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(role))} (provider calls)</td>"
            f"<td>{html.escape(str(info.get('samples') or 0))}</td>"
            f"<td>{html.escape(_fmt_s(info.get('p50')))}</td>"
            f"<td>{html.escape(_fmt_s(info.get('p95')))}</td>"
            "<td>—</td>"
            "</tr>"
        )
    return (
        "<table class='compare'><caption>Pooled samples over every figure-generation attempt. "
        "End-to-end wall clock runs from the start of the front stage to the end of grading, so "
        "deterministic validation, render and cleanup are inside it. Stage rows show provider call "
        "time only. Rows without wall timing are counted as missing and never back-filled."
        "</caption><thead><tr><th scope='col'>Measure</th><th scope='col'>Samples</th>"
        "<th scope='col'>p50</th><th scope='col'>p95</th>"
        "<th scope='col'>Missing cells</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _unmeasured_table(candidates: List[Dict[str, Any]]) -> str:
    if not candidates:
        return ""
    rows = []
    for c in candidates[:24]:
        stages = ", ".join(
            f"{s.get('role')}:{s.get('model')}" for s in (c.get("stages") or [])
        )
        price = " / ".join(
            html.escape(_fmt_usd(s.get("input_usd"))) for s in (c.get("stages") or [])[:1]
        )
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(c.get('label')))}</td>"
            f"<td>{html.escape(str(c.get('tier')))}</td>"
            f"<td>{html.escape(str(c.get('required_privacy')))}</td>"
            f"<td class='mono small'>{html.escape(stages)}</td>"
            f"<td>{price}</td>"
            "</tr>"
        )
    return (
        "<table class='candidates'><caption>Registry configurations with no measured samples in this campaign "
        "(metadata only - not winners)</caption>"
        "<thead><tr><th scope='col'>Config</th><th scope='col'>Tier</th><th scope='col'>Privacy</th>"
        "<th scope='col'>Stages</th><th scope='col'>Input price</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


_PIPELINE_CSS = """
:root{color-scheme:light;--bg:#f7f7f5;--panel:#fff;--ink:#111;--muted:#61605b;--line:#dcdbd3;
--accent:#1f5fbf;--good:#0d7a3f;--warn:#8a5a00;--bad:#a3231c;--priv:#3d3a8c;--anon:#8a5a00}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 20px 64px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:34px 0 12px}h3{font-size:16px;margin:0}
p{margin:8px 0}
.sub{color:var(--muted);margin:0 0 18px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:12px 0}
.panel-alert{border-left:4px solid var(--bad);background:#fdf4f3}
.panel-alert h2,.panel-alert strong{color:var(--bad)}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.small{font-size:12px}
.muted{color:var(--muted)}
.badges{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 0}
.badge{display:inline-block;padding:3px 9px;border-radius:999px;font-size:12px;font-weight:600;letter-spacing:.02em;border:1px solid}
.badge-measured{background:#e7f5ec;color:var(--good);border-color:#b9e0c8}
.badge-provisional,.badge-insufficient_samples,.badge-no_eligible_config{background:#fdf2dd;color:var(--warn);border-color:#eed9ad}
.badge-mock{background:#fdeaea;color:var(--bad);border-color:#f0c2bd}
.tiers{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}
.tier-card{border:1px solid var(--line);border-radius:10px;background:var(--panel);padding:14px 16px}
.tier-card header{display:flex;align-items:center;justify-content:space-between;gap:8px}
.tier-card .intent{color:var(--muted);font-size:13px;min-height:44px}
.tier-card .winner{font-weight:650;font-size:15px;margin:6px 0 10px}
dl.evidence{display:grid;grid-template-columns:1fr 1fr;gap:4px 10px;margin:0}
dl.evidence div{display:flex;justify-content:space-between;border-bottom:1px dotted var(--line);padding:2px 0}
dt{color:var(--muted);font-size:12px}dd{margin:0;font-variant-numeric:tabular-nums;font-size:13px}
ul.notes{margin:10px 0 0;padding-left:18px;font-size:13px;color:var(--muted)}
ul.warnings{margin:6px 0 0;padding-left:20px}ul.warnings li{margin:4px 0}
table{border-collapse:collapse;width:100%;margin:8px 0 4px;font-size:13px}
caption{text-align:left;color:var(--muted);font-size:12px;padding-bottom:6px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;text-transform:uppercase;letter-spacing:.03em;color:var(--muted)}
td:nth-child(n+4){font-variant-numeric:tabular-nums}
.priv{padding:1px 7px;border-radius:999px;font-size:11px;border:1px solid}
.priv-private{background:#eceafd;color:var(--priv);border-color:#cdc9f2}
.priv-anonymized{background:#fdf2dd;color:var(--anon);border-color:#eed9ad}
details.cell{border:1px solid var(--line);border-radius:8px;background:var(--panel);margin:8px 0;padding:0 12px}
details.cell summary{cursor:pointer;padding:10px 0;display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}
.cell-title{font-weight:600}.cell-config{color:var(--muted);font-size:13px}
.cell-score{margin-left:auto;font-variant-numeric:tabular-nums;font-size:13px}
.cell-warn{color:var(--bad);font-size:12px;font-weight:600}
.cell-body{padding:0 0 14px;border-top:1px solid var(--line)}
.figure{background:#fbfbfa;border:1px solid var(--line);border-radius:6px;padding:8px;margin:10px 0;overflow:auto}
.figure svg{max-width:100%;height:auto;display:block;margin:0 auto}
ul.facts{margin:6px 0;padding-left:18px;font-size:13px}
ul.findings{margin:6px 0;padding-left:18px;font-size:13px;color:var(--bad)}
.flow{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 0;padding:0;list-style:none}
.flow li{background:#eef2fb;border:1px solid #ccd8ef;border-radius:999px;padding:3px 10px;font-size:12px}
footer{margin-top:36px;color:var(--muted);font-size:12px}
@media print{.tier-card,details.cell{break-inside:avoid}}
"""


def build_pipeline_report(
    runs: List[Dict[str, Any]],
    output: Path,
    *,
    title: str = "Scintillate pipeline evaluation",
) -> Path:
    """Render the pipeline report. Server-side HTML; works without JavaScript."""
    output = Path(output)
    if not runs:
        raise SystemExit("no pipeline runs to render")
    invalid_runs = [r for r in runs if r.get("invalid")]
    valid_runs = [r for r in runs if not r.get("invalid")]
    if not valid_runs:
        raise SystemExit(
            "every pipeline run here is flagged invalid in INVALID_RUNS.json; refusing to "
            "render a harness fault as a measurement ("
            + ", ".join(str((r.get("meta") or {}).get("campaign_id")) for r in invalid_runs)
            + ")"
        )
    latest = valid_runs[0]
    meta = latest.get("meta") or {}
    summary = latest.get("summary") or {}
    provenance = str(meta.get("provenance") or "unknown")
    mock = provenance != "measured"
    tiers = (meta.get("tiers") or summary.get("tiers") or {})
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    warnings = [str(w) for w in (meta.get("warnings") or [])]
    warning_html = "".join(f"<li>{html.escape(w)}</li>" for w in warnings)

    spend = meta.get("spend") or {}
    catalog = meta.get("catalog") or {}
    git = meta.get("git") or {}
    prompt_h = meta.get("prompt_hashes") or {}
    budget = meta.get("budget") or {}
    audit = meta.get("audit") or {}
    attribution = audit.get("attribution") or {}
    coverage = audit.get("coverage") or {}
    attribution_ok = bool(audit.get("attached") and attribution.get("complete"))
    pricing_basis = str(meta.get("pricing_basis") or "")
    if pricing_basis.endswith("not_a_provider_invoice"):
        pricing_note = (
            "USD is a usage-priced estimate from provider-reported token counts at catalog "
            "rates. It is not a provider invoice."
        )
    elif pricing_basis == "mock_no_spend":
        pricing_note = "Mock campaign: no provider was called and no money was spent."
    else:
        pricing_note = "Cost basis not recorded for this run."
    attribution_note = (
        f"complete &middot; {audit.get('records', 0)} audited attempt(s), "
        f"{coverage.get('audited', 0)}/{coverage.get('expected', 0)} ledger dispatch(es), "
        f"resolved ids {html.escape(json.dumps(attribution.get('resolved_id') or {}))}"
        if attribution_ok
        else "INCOMPLETE &mdash; this run is excluded from evidence (no attribution)"
    )

    sample_total = len(latest.get("rows") or [])
    tier_cards = "".join(
        _tier_card(key, dict(tiers.get(key) or {"state": "provisional"}))
        for key in ("best", "best_private", "fast", "cheap")
    )
    configs = summary.get("configs") or []
    cells = summary.get("cells") or []
    rows = latest.get("rows") or []
    lanes = summary.get("lanes") or {}
    timing = summary.get("timing") or {}
    lane_coverage = summary.get("coverage") or {}
    coverage_line = (
        "Figure-generation coverage: "
        f"{len(lane_coverage.get('figure_cases') or [])} case(s), minimum "
        f"{lane_coverage.get('min_repeats')} repeats per scored case, "
        f"matched={bool(lane_coverage.get('matched'))}."
        if lane_coverage
        else "Figure-generation coverage was not recorded for this run."
    )
    unmeasured = tiers.get("provisional_candidates") or []
    refused = meta.get("refused_configs") or {}

    stage_disclosure = "".join(
        ["<li>front — plans the figure and asks a clarifying question when the request is ambiguous</li>",
         "<li>builder — writes the diagram spec</li>",
         f"<li>critic — optional review pass ({html.escape(str(sum(1 for c in configs if True)))} config forms); findings never silently dropped</li>",
         "<li>repair — at most one bounded correction pass, metered and drift-checked</li>",
         "<li>vision — only when a config declares an image-reading stage; must match the tier's privacy</li>"]
    )
    config_tables = "".join(
        f"<details><summary>{html.escape(str(c.get('label')))}</summary>{_stage_table(c)}</details>"
        for c in (meta.get("configs") or [])
    )

    older = ""
    if len(valid_runs) > 1:
        items = "".join(
            f"<li class='mono small'>{html.escape(str((r.get('meta') or {}).get('campaign_id')))} — "
            f"{html.escape(str((r.get('meta') or {}).get('phase')))} — "
            f"{html.escape(str((r.get('meta') or {}).get('provenance')))}</li>"
            for r in valid_runs[1:12]
        )
        older = f"<div class='panel'><h2>Earlier campaigns</h2><ul>{items}</ul></div>"

    invalid_html = ""
    if invalid_runs:
        items = "".join(
            "<li><span class='mono'>{cid}</span> — {reason} "
            "<span class='muted'>({rows} row(s); flagged {when})</span></li>".format(
                cid=html.escape(str((r.get("meta") or {}).get("campaign_id"))),
                reason=html.escape(str((r.get("invalid") or {}).get("reason") or "flagged invalid")),
                rows=len(r.get("rows") or []),
                when=html.escape(str((r.get("invalid") or {}).get("flagged_at") or "unknown")),
            )
            for r in invalid_runs
        )
        invalid_html = (
            "<h2>Excluded: invalid harness runs</h2>"
            "<div class='panel panel-alert'>"
            "<p><strong>Not a model result.</strong> These campaigns hit a defect in the evaluation "
            "harness itself, so their rows are excluded from every tier, gallery and cost figure below. "
            "Any budget they committed stays committed in the shared ledger.</p>"
            f"<ul>{items}</ul>"
            "</div>"
        )

    embedded = json.dumps(
        {
            # Only evidence-bearing runs go in the machine-readable mirror; the
            # excluded ones are listed by id and reason so no consumer can
            # mistake a harness fault for a result.
            "runs": [
                {"meta": r.get("meta", {}), "summary": r.get("summary", {})}
                for r in valid_runs
            ],
            "excluded_invalid_runs": [
                {
                    "campaign_id": (r.get("meta") or {}).get("campaign_id"),
                    "reason": (r.get("invalid") or {}).get("reason"),
                    "flagged_at": (r.get("invalid") or {}).get("flagged_at"),
                }
                for r in invalid_runs
            ],
        },
        default=str,
    ).replace("</", "<\\/")

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>{_PIPELINE_CSS}</style>
</head>
<body>
<main>
  <header>
    <h1>{html.escape(title)}</h1>
    <p class="sub">Last evaluated {html.escape(str(meta.get('finished_at') or meta.get('started_at') or 'unknown'))}
      &middot; campaign <span class="mono">{html.escape(str(meta.get('campaign_id')))}</span>
      &middot; phase {html.escape(str(meta.get('phase')))} &middot; {sample_total} sample(s)</p>
    <div class="badges">
      <span class="badge badge-{'mock' if mock else 'measured'}">{'NOT MEASURED — inference replayed from fixtures' if mock else 'MEASURED — real provider calls, metered'}</span>
      <span class="badge badge-{'provisional' if any((tiers.get(k) or {}).get('state') != 'measured' for k in ('best','best_private','fast','cheap')) else 'measured'}">
        {html.escape('Tiers provisional' if any((tiers.get(k) or {}).get('state') != 'measured' for k in ('best','best_private','fast','cheap')) else 'Tiers recommended')}
      </span>
      <span class="badge badge-{'measured' if not git.get('dirty') else 'provisional'}">
        source {html.escape(str(git.get('short_sha') or 'unknown'))}{' + uncommitted changes' if git.get('dirty') else ''}
      </span>
    </div>
  </header>

  <h2>Tier recommendations</h2>
  <p class="muted">Each tier is chosen by a hard gate (privacy, sample size, acceptance, quality) and then ranked
     by one objective. Fast and Cheap may be the same configuration; that is reported, not hidden.</p>
  <div class="tiers">{tier_cards}</div>

  <h2>Warnings and coverage</h2>
  <div class="panel">
    <ul class="warnings">{warning_html or '<li>No warnings recorded.</li>'}</ul>
  </div>

  {invalid_html}

  <h2>What actually runs</h2>
  <div class="panel">
    <p>One evaluated figure is a pipeline of up to five metered dispatches:</p>
    <ul class="flow">{stage_disclosure}</ul>
    <p class="muted">Privacy is end-to-end: a private tier requires that <em>every</em> stage above, including each
      fallback and any vision/critic call, is served by a private model. A single anonymised stage fails the config
      before dispatch, and unknown privacy or pricing is never treated as eligible.</p>
    {config_tables}
  </div>

  <h2>Comparison gallery</h2>
  <p class="muted">Rendered SVG from the actual app renderer, first attempt per cell. Open a row for checks,
     critic findings and repair outcome.</p>
  <div class="panel">{_cell_gallery(cells, rows)}</div>

  <h2>{'Configurations in this mock run — not measurements' if mock else 'Measured configurations'}</h2>
  <div class="panel">{_config_table(configs)}
    <p class="muted">{html.escape(coverage_line)}</p>
  </div>

  <h2>Timing (pooled wall clock)</h2>
  <div class="panel">{_timing_table(timing)}</div>

  <h2>Control and clarification lanes</h2>
  <div class="panel">{_control_lanes_html(lanes)}</div>

  <h2>Not measured</h2>
  <div class="panel">
    <p class="muted">Catalog/registry metadata only. A cheap price is not a result.</p>
    {_unmeasured_table(unmeasured) or "<p class='muted'>No unmeasured registry configurations.</p>"}
  </div>

  <h2>Provenance</h2>
  <div class="panel">
    <table class="provenance"><tbody>
      <tr><th>Catalog snapshot</th><td class="mono small">{html.escape(str(catalog.get('source')))}<br>
        sha256 {html.escape(str(catalog.get('sha256')))} &middot; {html.escape(str(catalog.get('n_models')))} models
        &middot; fetched {html.escape(str(catalog.get('fetched_at') or 'n/a'))}</td></tr>
      <tr><th>Source tree</th><td class="mono small">{html.escape(str(git.get('sha')))} on
        {html.escape(str(git.get('branch')))} &middot; {html.escape(str(git.get('dirty_files')))} dirty file(s)</td></tr>
      <tr><th>Harness / pipeline</th><td class="mono small">harness {html.escape(str(meta.get('harness_version')))}
        &middot; pipeline {html.escape(str(meta.get('pipeline_version')))}
        &middot; registry {html.escape(str(meta.get('registry_version')))}
        &middot; prompts {html.escape(str(prompt_h.get('builder_system')))}/{html.escape(str(prompt_h.get('critic_system')))}</td></tr>
      <tr><th>Spend this campaign</th><td class="mono small">{html.escape(_fmt_usd(spend.get('usd')))}
        committed &middot; calls {html.escape(str(spend.get('calls')))}
        this campaign &middot; ledger {html.escape(str(spend.get('ledger_dispatches', 'n/a')))} total
        &middot; monthly remaining {html.escape(_fmt_usd(spend.get('monthly_remaining_usd')))}
        &middot; initial remaining {html.escape(_fmt_usd(spend.get('initial_remaining_usd')))}</td></tr>
      <tr><th>Month to date (all campaigns)</th><td class="mono small">{html.escape(_fmt_usd(spend.get('cumulative_month_usd')))}
        committed in total &middot; the $10 monthly cap is shared by every manual and cron campaign,
        so it is not the same number as this campaign's bill</td></tr>
      <tr><th>Budget caps</th><td class="mono small">initial {html.escape(_fmt_usd(budget.get('initial_usd')))}
        &middot; monthly {html.escape(_fmt_usd(budget.get('monthly_usd')))} &middot; ledger
        {html.escape(str(budget.get('ledger_path') or spend.get('ledger_path') or 'n/a'))}</td></tr>
      <tr><th>Cost attribution</th><td class="mono small">{attribution_note}<br>
        {html.escape(pricing_note)}</td></tr>
      <tr><th>Refused configs</th><td class="mono small">{html.escape(json.dumps(refused)[:600] if refused else 'none')}</td></tr>
    </tbody></table>
    <p class="muted small">Method notes: layout cleanup uses the deterministic greedy picker, not the Jev model,
      to keep evaluation fully metered. The static track never executes model-authored code; specs containing a
      model block, expressions, or external references fail a gate. Mock campaigns are never ranked.
      Budget reading: the one-off $5 initial authorisation is a separate bucket but its spend is also counted
      against the $10 monthly cap, so the first calendar month is capped at <strong>$10 in total, not $15</strong>
      &mdash; the conservative reading of &ldquo;$5 initial and $10/month&rdquo;. Every dispatch is reserved before
      the provider request and a stage the ledger has already recorded is never re-sent, so a resumed campaign
      cannot pay twice.</p>
  </div>

  {older}

  <footer>Generated {html.escape(generated)} by <span class="mono">python -m bench report --pipeline</span>.
    Self-contained: no external resources, no scripts from the network.</footer>
</main>
<script>{PIPELINE_DATA_MARKER}{embedded}</script>
</body>
</html>
"""
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(doc, encoding="utf-8")
    return output


def render_pipeline_from_dir(
    results_dir: Path | str = "bench_results/pipeline",
    output: Optional[Path] = None,
    *,
    title: str = "Scintillate pipeline evaluation",
) -> Path:
    from .pipeline_runner import aggregate_pipeline, load_pipeline_runs

    runs = load_pipeline_runs(results_dir)
    if not runs:
        raise SystemExit(f"no pipeline runs found under {results_dir}")
    out = Path(output) if output else Path(results_dir) / "report.html"
    return build_pipeline_report(runs, out, title=title)

