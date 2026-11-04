"""Scheduled reevaluation: the execution plumbing, proved offline.

Every test here runs against a synthetic catalog, a synthetic reviewed
registry, and a fake provider response one level below the metered seam. No
network, no real ledger, no real registry file, no real discovery state.

The properties under test are the ones that make a weekly schedule truthful:

* an unchanged catalog costs zero calls and leaves the ledger untouched;
* a changed id that a reviewed registry config names actually runs the metered
  pipeline, through the shared monthly bucket;
* an id no reviewed config names stays pending and is reported, never
  dispatched ad hoc and never promoted;
* unknown pricing / unknown privacy / E2EE / retired / quarantined ids are
  refused before a reservation exists;
* two invocations cannot overlap, and the registry is never written.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Synthetic catalog + reviewed registry
# ---------------------------------------------------------------------------

BASE_MODELS = {
    "front-anon": {"input_usd": 1.0, "output_usd": 4.0},
    "builder-anon": {"input_usd": 3.0, "output_usd": 12.0},
    "private-cheap": {"privacy": "private", "input_usd": 0.1, "output_usd": 0.2},
    "price-tbd": {"input_usd": 0.5, "output_usd": 1.0},
    "privacy-tbd": {"input_usd": 0.5, "output_usd": 1.0},
    "e2ee-tbd": {"input_usd": 0.5, "output_usd": 1.0},
}


def _spec(
    model_id: str,
    *,
    privacy: str = "anonymized",
    input_usd: float | None = 1.0,
    cache_usd: float | None = 0.1,
    output_usd: float | None = 4.0,
    e2ee: bool = False,
    offline: bool = False,
    max_output: int = 8192,
) -> dict:
    pricing: dict = {}
    if input_usd is not None:
        pricing["input"] = {"usd": input_usd}
    if output_usd is not None:
        pricing["output"] = {"usd": output_usd}
    if cache_usd is not None:
        pricing["cache_input"] = {"usd": cache_usd}
    return {
        "id": model_id,
        "object": "model",
        "type": "text",
        "owned_by": "venice.ai",
        "model_spec": {
            "name": model_id,
            "privacy": privacy,
            "offline": offline,
            "pricing": pricing,
            "availableContextTokens": 128000,
            "maxCompletionTokens": max_output,
            "capabilities": {
                "supportsVision": False,
                "supportsReasoning": False,
                "supportsE2EE": e2ee,
                "supportsTeeAttestation": e2ee,
            },
        },
        "context_length": 128000,
    }


def payload(*, patch: dict | None = None, extra: list | None = None) -> dict:
    """A catalog payload. ``patch`` overrides (or removes, with None) models."""
    patch = patch or {}
    models = []
    for model_id, base in BASE_MODELS.items():
        change = patch.get(model_id)
        if change is None and model_id in patch:
            continue  # explicitly retired from the catalog
        models.append(_spec(model_id, **{**base, **(change or {})}))
    models.extend(extra or [])
    return {
        "object": "list",
        "type": "text",
        "_fetched_at": "2026-10-21T00:00:00Z",
        "_source": "test-fixture",
        "data": models,
    }


REGISTRY = {
    "version": "test-1.0.0",
    "configs": [
        {
            "id": "sched-a",
            "label": "Scheduled A",
            "tier": "cheap",
            "required_privacy": "any",
            "notes": "references builder-anon",
            "stages": {
                "front": {"model": "front-anon", "privacy": "anonymized", "max_tokens": 1024},
                "builder": {"model": "builder-anon", "privacy": "anonymized", "max_tokens": 2048},
            },
        },
        {
            "id": "sched-other",
            "label": "Unaffected config",
            "tier": "fast",
            "required_privacy": "any",
            "notes": "must never be dispatched by a builder-anon diff",
            "stages": {
                "front": {"model": "private-cheap", "privacy": "private", "max_tokens": 512},
                "builder": {"model": "private-cheap", "privacy": "private", "max_tokens": 512},
            },
        },
        {
            "id": "sched-price-tbd",
            "label": "Config on price-tbd",
            "tier": "cheap",
            "required_privacy": "any",
            "stages": {
                "front": {"model": "front-anon", "privacy": "anonymized", "max_tokens": 512},
                "builder": {"model": "price-tbd", "privacy": "anonymized", "max_tokens": 512},
            },
        },
        {
            "id": "sched-privacy-tbd",
            "label": "Config on privacy-tbd",
            "tier": "cheap",
            "required_privacy": "any",
            "stages": {
                "front": {"model": "front-anon", "privacy": "anonymized", "max_tokens": 512},
                "builder": {"model": "privacy-tbd", "privacy": "anonymized", "max_tokens": 512},
            },
        },
        {
            "id": "sched-e2ee-tbd",
            "label": "Config on e2ee-tbd",
            "tier": "cheap",
            "required_privacy": "any",
            "stages": {
                "front": {"model": "front-anon", "privacy": "anonymized", "max_tokens": 512},
                "builder": {"model": "e2ee-tbd", "privacy": "anonymized", "max_tokens": 512},
            },
        },
    ],
}


# ---------------------------------------------------------------------------
# Fake provider response, one level below the metered seam
# ---------------------------------------------------------------------------


class _Msg:
    def __init__(self, text: str) -> None:
        self.content = text


class _Choice:
    def __init__(self, text: str, finish: str = "stop") -> None:
        self.message = _Msg(text)
        self.finish_reason = finish


class _Usage:
    def __init__(self, prompt: int = 900, completion: int = 300) -> None:
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = prompt + completion
        self.prompt_tokens_details = None


class _Resp:
    def __init__(self, text: str, model: str) -> None:
        self.choices = [_Choice(text)]
        self.usage = _Usage()
        self.model = model


def _fixtures() -> tuple[str, str]:
    root = Path(__file__).resolve().parents[1] / "fixtures" / "static"
    return (
        (root / "photolith.brief.json").read_text(encoding="utf-8"),
        (root / "photolith.good.json").read_text(encoding="utf-8"),
    )


def _fake_factory(counter: dict):
    from bench.transport import MeteredTransport

    brief, spec = _fixtures()

    def _call(**kwargs):
        counter["calls"] += 1
        # front -> brief, builder -> spec, one pair per cell
        text = brief if counter["calls"] % 2 == 1 else spec
        return _Resp(text, str(kwargs.get("model") or ""))

    def factory(ledger, catalog, auditor=None):
        return MeteredTransport(ledger, catalog, call_fn=_call, max_retries=0, auditor=auditor)

    return factory


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from bench import scheduled_eval

    state = tmp_path / "state"
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps(REGISTRY, indent=2), encoding="utf-8")
    monkeypatch.setattr(scheduled_eval, "DEFAULT_LEDGER_DIR", tmp_path / "ledger")
    return {
        "tmp": tmp_path,
        "state": state,
        "results": tmp_path / "results",
        "ledger": tmp_path / "ledger",
        "registry": registry,
        "counter": {"calls": 0},
    }


def _daily(env, catalog_payload):
    from bench.scheduled_eval import run_daily

    return run_daily(state_dir=env["state"], fetch=False, catalog_payload=catalog_payload)


def _weekly(env, catalog_payload, *, authorised=True, **kwargs):
    from bench.scheduled_eval import run_weekly

    options = dict(
        state_dir=env["state"],
        results_dir=env["results"],
        ledger_dir=env["ledger"],
        registry_path=env["registry"],
        authorised=authorised,
        repeats=3,
        max_cases=1,
        max_configs=4,
        catalog_payload=catalog_payload,
        transport_factory=_fake_factory(env["counter"]),
        progress=False,
    )
    options.update(kwargs)
    return run_weekly(**options)


def _ledger_records(env):
    path = env["ledger"] / "ledger.jsonl"
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _state(env):
    path = env["state"] / "scheduled-eval-state.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


# ---------------------------------------------------------------------------
# Daily: free
# ---------------------------------------------------------------------------


def test_daily_fetches_and_never_dispatches(env):
    report = _daily(env, payload())

    assert report["status"] == "baseline"  # first snapshot has nothing to diff against
    assert report["inference_dispatched"] == 0
    assert report["promotion"] == "none"
    assert Path(report["snapshot_path"]).is_file()
    assert env["counter"]["calls"] == 0
    assert _ledger_records(env) == []
    assert not env["ledger"].exists()


def test_daily_identical_snapshot_reports_unchanged(env):
    _daily(env, payload())
    report = _daily(env, payload())

    assert report["status"] == "unchanged"
    assert report["changes"]["identical"] is True
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists()


# ---------------------------------------------------------------------------
# Weekly: empty diff is free
# ---------------------------------------------------------------------------


def test_unchanged_catalog_is_zero_calls_and_untouched_ledger(env):
    _daily(env, payload())
    report = _weekly(env, payload())

    assert report["status"] == "no_changes"
    assert report["inference_dispatched"] is False
    assert report["calls"] == 0
    assert report["affected"] == []
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists(), "a no-op week must not even create a ledger"
    assert not env["results"].exists(), "a no-op week must not create a campaign directory"


def test_unchanged_pending_diff_is_still_reported(env):
    """A pending diff survives a quiet catalog instead of being forgotten."""
    _daily(env, payload())
    changed = payload(patch={"builder-anon": {"output_usd": 13.0}})
    first = _weekly(env, changed, authorised=False)
    assert first["status"] == "planned"

    # Next week: identical catalog. The pending diff must still be reported.
    second = _weekly(env, changed, authorised=False)
    assert second["status"] == "planned"
    assert "builder-anon" in second["affected"]
    assert second["retained_pending"] == ["builder-anon"]
    assert env["counter"]["calls"] == 0


# ---------------------------------------------------------------------------
# Weekly: a changed reviewed id runs the real metered pipeline
# ---------------------------------------------------------------------------


def test_changed_reviewed_id_dispatches_metered_pipeline(env):
    _daily(env, payload())
    report = _weekly(env, payload(patch={"builder-anon": {"output_usd": 13.0}}))

    assert report["status"] == "completed"
    assert report["inference_dispatched"] is True
    assert report["dispatch"]["configs"] == ["sched-a"]
    assert "sched-other" not in report["dispatch"]["configs"]
    assert env["counter"]["calls"] > 0
    assert report["calls"] == env["counter"]["calls"]

    # Only the affected config ran, with >= 3 repeats over a bounded public case.
    rows = json.loads(
        (Path(report["campaign"]["run_dir"]) / "run.json").read_text(encoding="utf-8")
    )["rows"]
    assert {row["config"] for row in rows} == {"sched-a"}
    assert {row["case"] for row in rows} <= {"photolith", "oled_stack", "michelson",
                                             "reflectance_plot", "ambiguous_request"}
    assert {row["rep"] for row in rows} == {0, 1, 2}

    # Every paid attempt went through the shared ledger's monthly bucket.
    records = _ledger_records(env)
    reserves = [r for r in records if r["kind"] == "reserve"]
    assert reserves, "a metered run must reserve before dispatching"
    assert all(r["bucket"] == "monthly" for r in reserves)
    assert all(r["id"].startswith(report["dispatch"]["campaign_id"]) for r in reserves)

    # The entry is completed; nothing was promoted.
    entry = _state(env)["entries"]["builder-anon"]
    assert entry["status"] == "completed"
    assert entry["completed_catalog_sha256"] == report["catalog_sha256"]
    assert entry["campaign_id"] == report["dispatch"]["campaign_id"]
    assert report["promotion"] == "none"


def test_campaign_id_is_deterministic_for_the_same_work(env):
    from bench.scheduled_eval import campaign_id_for

    assert campaign_id_for("abc123def456", ["b", "a"], ["photolith"], 3) == campaign_id_for(
        "abc123def456", ["a", "b"], ["photolith"], 3
    )
    assert campaign_id_for("abc123def456", ["a"], ["photolith"], 3) != campaign_id_for(
        "ffffffffffff", ["a"], ["photolith"], 3
    )


def test_weekly_requires_at_least_three_repeats(env):
    with pytest.raises(ValueError):
        _weekly(env, payload(), repeats=1)


def test_cases_are_a_bounded_public_subset(env):
    from bench.pipeline_runner import phase_cases

    _daily(env, payload())
    report = _weekly(env, payload(patch={"builder-anon": {"output_usd": 13.0}}), max_cases=2)

    assert len(report["dispatch"]["cases"]) == 2
    assert set(report["dispatch"]["cases"]) <= set(phase_cases("compare"))
    assert report["dispatch"]["repeats"] >= 3


# ---------------------------------------------------------------------------
# Weekly: unreviewed candidates stay pending
# ---------------------------------------------------------------------------


def test_unreviewed_candidate_is_reported_not_dispatched(env):
    _daily(env, payload())
    candidate = _spec("brand-new", privacy="private", input_usd=0.5, output_usd=2.0)
    report = _weekly(env, payload(extra=[candidate]))

    assert report["status"] == "pending_review"
    assert report["dispatch"]["configs"] == []
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists()
    assert report["unreviewed"] == ["brand-new"]
    entry = _state(env)["entries"]["brand-new"]
    assert entry["status"] == "unreviewed"
    assert "pipeline_configs.json" in entry["reason"]
    assert report["promotion"] == "none"


def test_unreviewed_candidate_survives_a_quiet_week(env):
    _daily(env, payload())
    candidate = _spec("brand-new", privacy="private", input_usd=0.5, output_usd=2.0)
    with_candidate = payload(extra=[candidate])
    _weekly(env, with_candidate)

    report = _weekly(env, with_candidate)  # identical catalog, no new diff
    assert report["status"] == "pending_review"
    assert report["unreviewed"] == ["brand-new"]
    assert env["counter"]["calls"] == 0
    assert _state(env)["entries"]["brand-new"]["status"] == "unreviewed"


# ---------------------------------------------------------------------------
# Weekly: refusals, all before a reservation exists
# ---------------------------------------------------------------------------


def test_quarantined_route_is_refused(env):
    from bench.route_policy import QuarantineRecord, RoutePolicy

    _daily(env, payload())
    policy = RoutePolicy(RoutePolicy.default_path(env["results"]))
    policy.quarantine(
        QuarantineRecord(
            model="builder-anon",
            kind="output_bound",
            reason="provider billed more than the catalog ceiling",
            campaign_id="evidence-campaign",
            attempt_id="evidence-campaign/x#a0",
            harness_version="test",
            output_limit_param="max_tokens",
            requested_output_tokens=2048,
            billable_output_bound_tokens=8192,
            catalog_ceiling_tokens=8192,
        )
    )

    report = _weekly(env, payload(patch={"builder-anon": {"output_usd": 13.0}}))

    assert report["status"] == "refused"
    assert "builder-anon" in report["refused"]
    assert "quarantined" in report["refused"]["builder-anon"]
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists()


@pytest.mark.parametrize(
    "model_id,change,needle",
    [
        ("price-tbd", {"input_usd": None, "output_usd": None, "cache_usd": None}, "unknown_pricing"),
        ("privacy-tbd", {"privacy": ""}, "unknown_privacy"),
        ("e2ee-tbd", {"e2ee": True}, "e2ee"),
    ],
)
def test_catalog_risks_are_refused(env, model_id, change, needle):
    _daily(env, payload())
    report = _weekly(env, payload(patch={model_id: change}))

    assert report["status"] == "refused"
    assert needle in report["refused"][model_id]
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists()
    assert _state(env)["entries"][model_id]["status"] == "refused"


def test_retired_model_is_refused(env):
    _daily(env, payload())
    report = _weekly(env, payload(patch={"builder-anon": None}))

    assert report["status"] == "refused"
    assert "retired" in report["refused"]["builder-anon"]
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists()


# ---------------------------------------------------------------------------
# Budget: one shared ledger, one $10/month cap
# ---------------------------------------------------------------------------


def test_budget_refusal_costs_nothing_and_retains_the_diff(env):
    from bench.ledger import SpendLedger

    _daily(env, payload())
    ledger = SpendLedger(env["ledger"])
    ledger.claim("already-spent", 9.99, bucket="monthly")
    before = (env["ledger"] / "ledger.jsonl").read_text(encoding="utf-8")

    report = _weekly(env, payload(patch={"builder-anon": {"output_usd": 13.0}}))

    assert report["status"] == "budget_refused"
    assert report["budget"]["fits"] is False
    assert report["budget"]["monthly_cap_usd"] == 10.0
    assert env["counter"]["calls"] == 0
    assert (env["ledger"] / "ledger.jsonl").read_text(encoding="utf-8") == before
    entry = _state(env)["entries"]["builder-anon"]
    assert entry["status"] == "pending", "an unpaid diff must remain pending"


def test_consecutive_runs_share_the_same_canonical_ledger(env):
    from bench import scheduled_eval

    _daily(env, payload())
    first = _weekly(env, payload(patch={"builder-anon": {"output_usd": 13.0}}))
    assert first["status"] == "completed"
    first_committed = first["budget"]["monthly_committed_usd"]

    # A second, different change draws from the same file and the same cap.
    second = _weekly(env, payload(patch={"builder-anon": {"output_usd": 14.0}}))
    assert second["status"] == "completed"

    expected = env["ledger"] / "ledger.jsonl"
    assert Path(first["budget"]["ledger_path"]) == expected
    assert Path(second["budget"]["ledger_path"]) == expected
    assert second["budget"]["monthly_cap_usd"] == 10.0
    assert second["budget"]["monthly_committed_usd"] > first_committed
    assert scheduled_eval.ledger_dir_default() == env["ledger"]

    # Both campaigns are recorded in one ledger and one monthly bucket.
    records = _ledger_records(env)
    campaigns = {
        r["id"].split("/")[0] for r in records if r["kind"] == "reserve"
    }
    assert first["dispatch"]["campaign_id"] in campaigns
    assert second["dispatch"]["campaign_id"] in campaigns


def test_indeterminate_replay_does_not_consume_the_pending_diff(env):
    """A cell already reserved but with no reusable payload is not processed."""
    from bench.catalog import Catalog
    from bench.ledger import SpendLedger
    from bench.scheduled_eval import campaign_id_for

    _daily(env, payload())
    changed = payload(patch={"builder-anon": {"output_usd": 13.0}})
    catalog = Catalog.from_payload(changed, source="test-fixture")
    campaign_id = campaign_id_for(catalog.sha256, ["sched-a"], ["photolith"], 3)

    ledger = SpendLedger(env["ledger"])
    ledger.claim(f"{campaign_id}/sched-a/photolith/r0/front#a0", 0.01, bucket="monthly")
    ledger.settle(f"{campaign_id}/sched-a/photolith/r0/front#a0", None, usage_based=False)

    report = _weekly(env, changed)

    assert report["status"] == "campaign_incomplete"
    assert report["completed"] == []
    assert _state(env)["entries"]["builder-anon"]["status"] == "pending"
    rows = json.loads(
        (Path(report["campaign"]["run_dir"]) / "run.json").read_text(encoding="utf-8")
    )["rows"]
    assert any(row.get("indeterminate") for row in rows)
    assert any(row.get("config") == "sched-a" for row in rows)


# ---------------------------------------------------------------------------
# Locking and immutability
# ---------------------------------------------------------------------------


def test_invocation_lock_prevents_overlap(env):
    import fcntl

    _daily(env, payload())
    lock_path = env["state"] / "scheduled-eval.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    try:
        report = _weekly(env, payload(patch={"builder-anon": {"output_usd": 13.0}}))
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()

    assert report["status"] == "already_running"
    assert report["calls"] == 0
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists()
    assert not (env["state"] / "scheduled-eval-state.json").exists()


def test_run_never_writes_the_registry_or_promotes(env):
    from bench.stages import CONFIG_PATH

    registry_bytes = CONFIG_PATH.read_bytes()
    registry_hash = hashlib.sha256(registry_bytes).hexdigest()
    _daily(env, payload())
    report = _weekly(env, payload(patch={"builder-anon": {"output_usd": 13.0}}))

    assert report["status"] == "completed"
    assert report["promotion"] == "none"
    assert hashlib.sha256(CONFIG_PATH.read_bytes()).hexdigest() == registry_hash
    state = _state(env)
    assert all(entry.get("status") != "promoted" for entry in state["entries"].values())
    assert state["last_run"]["status"] == "completed"


def test_plan_without_authorisation_spends_nothing(env):
    _daily(env, payload())
    report = _weekly(
        env, payload(patch={"builder-anon": {"output_usd": 13.0}}), authorised=False
    )

    assert report["status"] == "planned"
    assert report["inference_dispatched"] is False
    assert report["dispatch"]["authorised"] is False
    assert report["dispatch"]["configs"] == ["sched-a"]
    assert env["counter"]["calls"] == 0
    assert not env["ledger"].exists()
    assert _state(env)["entries"]["builder-anon"]["status"] == "pending"
