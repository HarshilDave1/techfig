"""scintillate benchmark harness.

Measures how well an LLM can author scintillate specs, and how scintillate code
changes move those numbers. Grading is fully deterministic — no LLM judge.

Entry point: ``python -m bench --help``
"""

__all__ = ["HARNESS_VERSION"]

# Bump when anything that changes scores changes: prompt assembly, gates,
# task definitions, or check weights. Results carry this so incomparable
# runs are visibly incomparable.
# 1.2.0: paid calls now require a per-attempt call audit and a resolved model
# id that matches the requested catalog id, and reservations are hard bounds.
# 1.2.1: reasoning output is requested with max_completion_tokens; the output
# term of every reservation is the catalog completion ceiling (never the
# requested max_tokens); any harness attribution fault ends the campaign with a
# durable run.json. Runs under 1.2.0 reserved too little for reasoning models
# and are not comparable on cost.
# 1.2.2: no prompt, gate or weight changed -- scores remain comparable with
# 1.2.1. Terminal run.json now carries the exact faulting call (usage, charge,
# latency) that previously existed only in calls.jsonl, and a route observed
# ignoring a finite output budget is quarantined for paid evaluation (refused
# before dispatch, including fallback uses) instead of being retried or having
# its ceiling raised.
HARNESS_VERSION = "1.2.2"
