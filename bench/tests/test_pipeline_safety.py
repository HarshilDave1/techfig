"""Fail-closed tests: privacy, eligibility, budget, concurrency, metering.

These are the tests Nabu signs off before a single paid call is authorised, so
they assert refusals as hard as they assert successes.
"""

from __future__ import annotations

import json
import threading
import time

import pytest


# ---------------------------------------------------------------------------
# Catalog & eligibility
# ---------------------------------------------------------------------------


def test_catalog_hash_and_lookup(catalog):
    assert catalog.get("private-strong").privacy == "private"
    assert catalog.get("no-such-model") is None
    assert len(catalog.sha256) == 64


def test_cost_uses_cache_rate(catalog):
    m = catalog.get("private-vision")  # 0.3 in / 0.1 cache / 1.2 out per M
    assert m.cost_usd(1_000_000, 0) == pytest.approx(0.3)
    assert m.cost_usd(1_000_000, 0, cached_tokens=1_000_000) == pytest.approx(0.1)
    assert m.cost_usd(0, 1_000_000) == pytest.approx(1.2)


def test_unknown_model_is_ineligible(catalog):
    ok, reason = catalog.eligibility("ghost-model")
    assert not ok and "unknown" in reason.lower()


def test_unknown_privacy_is_ineligible(catalog):
    ok, reason = catalog.eligibility("unknown-privacy")
    assert not ok and "privacy" in reason.lower()


def test_unpriced_model_is_ineligible(catalog):
    ok, reason = catalog.eligibility("unpriced")
    assert not ok and "pric" in reason.lower()


def test_e2ee_is_not_a_private_alias(catalog):
    ok, reason = catalog.eligibility("e2ee-only")
    assert not ok and "e2ee" in reason.lower()
    ok, reason = catalog.eligibility("e2ee-only", allow_e2ee=True)
    assert ok, reason


def test_private_requirement_rejects_anonymized(catalog):
    ok, reason = catalog.eligibility("front-anon", require_private=True)
    assert not ok and "private" in reason.lower()


def test_unsupported_effort_is_ineligible(catalog):
    ok, reason = catalog.eligibility("private-noeffort", effort="high")
    assert not ok and "effort" in reason.lower()
    ok, reason = catalog.eligibility("private-strong", effort="high")
    assert ok, reason


def test_vision_requirement(catalog):
    ok, reason = catalog.eligibility("private-cheap", require_vision=True)
    assert not ok and "vision" in reason.lower()


def test_config_validation_rejects_less_private_fallback(catalog):
    from bench.stages import PipelineConfig, Stage

    cfg = PipelineConfig(
        id="bad-fallback",
        label="bad",
        tier="best-private",
        required_privacy="private",
        stages={
            "front": Stage(role="front", model="private-strong", max_tokens=2048),
            "builder": Stage(
                role="builder",
                model="private-strong",
                max_tokens=4096,
                fallback=(
                    # A private primary must never fall back to an anonymised model.
                    Stage(role="builder", model="front-anon", max_tokens=4096),
                ),
            ),
        },
    )
    issues = cfg.validate(catalog)
    assert any("fallback" in i.lower() and "front-anon" in i for i in issues), issues


def test_config_validation_rejects_missing_stage_and_unknown_role(catalog):
    from bench.stages import PipelineConfig, Stage

    cfg = PipelineConfig(
        id="incomplete",
        label="incomplete",
        tier="fast",
        stages={"front": Stage(role="front", model="front-anon", max_tokens=1024)},
    )
    issues = cfg.validate(catalog)
    assert any("builder" in i for i in issues), issues

    cfg2 = PipelineConfig(
        id="weird-role",
        label="weird",
        tier="fast",
        stages={
            "front": Stage(role="front", model="front-anon", max_tokens=1024),
            "builder": Stage(role="builder", model="builder-anon", max_tokens=2048),
            "judge": Stage(role="judge", model="builder-anon", max_tokens=512),
        },
    )
    assert any("judge" in i for i in cfg2.validate(catalog))


def test_private_config_requires_every_stage_private(catalog):
    from bench.stages import PipelineConfig, Stage

    cfg = PipelineConfig(
        id="leaky",
        label="leaky",
        tier="best-private",
        required_privacy="private",
        stages={
            "front": Stage(role="front", model="private-strong", max_tokens=1024),
            "builder": Stage(role="builder", model="private-strong", max_tokens=2048),
            "vision": Stage(role="vision", model="vision-anon", max_tokens=1024),
        },
    )
    issues = cfg.validate(catalog)
    assert any("vision-anon" in i for i in issues), issues


def test_valid_private_config_passes(catalog):
    from bench.stages import PipelineConfig, Stage

    cfg = PipelineConfig(
        id="good-private",
        label="good private",
        tier="best-private",
        required_privacy="private",
        stages={
            "front": Stage(role="front", model="private-strong", max_tokens=1024,
                           effort="high", privacy="private"),
            "builder": Stage(
                role="builder",
                model="private-strong",
                max_tokens=2048,
                effort="high",
                privacy="private",
                fallback=(Stage(role="builder", model="private-vision", max_tokens=2048,
                               privacy="private"),),
            ),
            "critic": Stage(role="critic", model="private-vision", max_tokens=1024, privacy="private"),
            "vision": Stage(role="vision", model="private-vision", max_tokens=1024, privacy="private"),
        },
    )
    assert cfg.validate(catalog) == []
    assert cfg.privacy_of("builder") == "private"


def test_max_tokens_above_model_ceiling_rejected(catalog):
    from bench.stages import PipelineConfig, Stage

    cfg = PipelineConfig(
        id="too-long",
        label="too long",
        tier="cheap",
        stages={
            "front": Stage(role="front", model="tiny-output", max_tokens=4096),
            "builder": Stage(role="builder", model="tiny-output", max_tokens=4096),
        },
    )
    assert any("max_tokens" in i for i in cfg.validate(catalog))


def test_shipped_pipeline_configs_are_all_eligible():
    """The real config file must not contain an ineligible config.

    Uses the real catalog snapshot captured by the parent when available, so a
    stale or invented model id fails here rather than at dispatch time.
    """
    from bench.stages import load_configs

    catalog_path = _real_catalog_path()
    if catalog_path is None:
        pytest.skip("no captured catalog snapshot available")
    from bench.catalog import Catalog

    cat = Catalog.from_file(catalog_path)
    for cfg in load_configs():
        assert cfg.validate(cat) == [], f"{cfg.id}: {cfg.validate(cat)}"


def test_shipped_configs_private_tiers_are_private_end_to_end():
    from bench.stages import load_configs

    catalog_path = _real_catalog_path()
    if catalog_path is None:
        pytest.skip("no captured catalog snapshot available")
    from bench.catalog import Catalog

    cat = Catalog.from_file(catalog_path)
    private = [c for c in load_configs() if c.required_privacy == "private"]
    assert private, "expected at least one private tier config"
    for cfg in private:
        for chain_stage in cfg.all_stages():
            assert cat.get(chain_stage.model).privacy == "private", (
                f"{cfg.id}/{chain_stage.role} -> {chain_stage.model} is not private"
            )


def _real_catalog_path():
    from bench.catalog import default_catalog_path

    return default_catalog_path()


# ---------------------------------------------------------------------------
# Ledger: reservations, caps, concurrency, resume
# ---------------------------------------------------------------------------


def test_reservation_is_required_before_settlement(ledger):
    ledger.reserve("d1", 1.0)
    assert ledger.committed() == pytest.approx(1.0)
    ledger.settle("d1", 0.4)
    assert ledger.committed() == pytest.approx(0.4)
    assert ledger.state("d1")["status"] == "settled"


def test_initial_bucket_cap(ledger):
    ledger.reserve("d1", 3.0, bucket="initial")
    with pytest.raises(Exception) as exc:
        ledger.reserve("d2", 2.5, bucket="initial")
    assert exc.value.__class__.__name__ == "BudgetExceeded"


def test_monthly_cap(ledger):
    ledger.reserve("d1", 9.5)
    with pytest.raises(Exception) as exc:
        ledger.reserve("d2", 1.0)
    assert exc.value.__class__.__name__ == "BudgetExceeded"


def test_lifetime_ceiling_spans_months(ledger):
    # initial month 2026-10 => ceiling 5 + 10*1 = 15.00
    ledger.reserve("oct", 10.0, month="2026-10")
    ledger.settle("oct", 10.0)
    # Next month adds another 10 of allowance => ceiling 25.00
    ledger.reserve("nov", 10.0, month="2026-11")
    ledger.settle("nov", 10.0)
    with pytest.raises(Exception):
        ledger.reserve("nov2", 6.0, month="2026-11")


def test_month_rollover_resets_monthly_window(ledger):
    ledger.reserve("oct", 10.0, month="2026-10")
    ledger.settle("oct", 10.0)
    assert ledger.committed(month="2026-10") == pytest.approx(10.0)
    assert ledger.committed(month="2026-11") == pytest.approx(0.0)


def test_invalid_month_rejected(ledger):
    with pytest.raises(ValueError):
        ledger.reserve("bad", 1.0, month="October")


def test_reserve_is_idempotent_for_resume(ledger):
    first = ledger.reserve("same", 1.0)
    again = ledger.reserve("same", 1.0)
    assert first["status"] == "reserved"
    assert again["status"] == "reserved"
    assert len(ledger.entries()) == 1, "a resumed dispatch must not reserve twice"
    ledger.settle("same", 0.5)
    settled_again = ledger.reserve("same", 1.0)
    assert settled_again["status"] == "settled"
    assert len(ledger.entries()) == 2


def test_settle_requires_prior_reservation(ledger):
    with pytest.raises(KeyError):
        ledger.settle("never-reserved", 1.0)


def test_actual_over_reservation_charges_actual(ledger):
    ledger.reserve("d1", 0.5)
    ledger.settle("d1", 0.9)
    assert ledger.committed() == pytest.approx(0.9)


def test_missing_usage_charges_full_reservation(ledger):
    ledger.reserve("d1", 0.75)
    ledger.settle("d1", None, usage_based=False)
    state = ledger.state("d1")
    assert state["status"] == "settled"
    assert state["charged_usd"] == pytest.approx(0.75)
    assert state["usage_based"] is False


def test_concurrent_reservations_never_exceed_cap(tmp_path):
    from bench.ledger import BudgetExceeded, SpendLedger

    led = SpendLedger(tmp_path / "l", initial_usd=5.0, monthly_usd=1.0, initial_month="2026-10")
    ok, refused = [], []
    lock = threading.Lock()

    def worker(i):
        try:
            led.reserve(f"c{i}", 0.2)
            with lock:
                ok.append(i)
        except BudgetExceeded:
            with lock:
                refused.append(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(ok) == 5, f"exactly 5 x 0.2 fit in a 1.0 cap, got {len(ok)}"
    assert len(ok) + len(refused) == 12
    assert led.committed() <= 1.0 + 1e-9


def test_ledger_survives_process_restart(tmp_path):
    from bench.ledger import SpendLedger

    a = SpendLedger(tmp_path / "l", initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10")
    a.reserve("d1", 2.0)
    a.settle("d1", 1.5)

    b = SpendLedger(tmp_path / "l", initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10")
    assert b.committed() == pytest.approx(1.5)
    assert b.state("d1")["status"] == "settled"


def test_ledger_tolerates_torn_final_line(tmp_path):
    """A crash mid-append must not make the ledger unreadable — it must
    under-count, never over-count, and say so."""
    from bench.ledger import SpendLedger

    led = SpendLedger(tmp_path / "l", initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10")
    led.reserve("d1", 1.0)
    led.settle("d1", 0.4)
    with open(led.entries_path, "a", encoding="utf-8") as fh:
        fh.write('{"kind": "reserve", "id": "torn"')

    again = SpendLedger(tmp_path / "l", initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10")
    summary = again.summary()
    assert summary["torn_lines"] == 1
    assert again.committed() == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# Transport: metering, retries, conservative charging
# ---------------------------------------------------------------------------


def _messages(text="describe a figure"):
    return [{"role": "user", "content": text}]


def test_reservation_estimate_is_an_upper_bound(catalog):
    from bench.transport import estimate_reservation

    model = catalog.get("private-strong")
    est = estimate_reservation(model, _messages("x" * 4000), output_tokens=1000)
    # 4000 ASCII bytes ~1000 tokens; the estimate must cover input+output.
    assert est >= (1000 * model.input_usd + 1000 * model.output_usd) / 1e6


def test_every_attempt_is_metered_and_retries_are_charged(catalog, ledger):
    from bench.transport import MeteredTransport

    calls = {"n": 0}

    def fake_call(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient upstream 502")
        return _OkResponse("hello", prompt_tokens=100, completion_tokens=50)

    t = MeteredTransport(ledger, catalog, call_fn=fake_call, max_retries=1, retry_delay_s=0.0)
    result = t.complete(
        "camp/1", model="private-strong", messages=_messages(), max_tokens=500
    )
    assert result.ok and result.text == "hello"
    assert result.attempts == 2
    ids = [e["id"] for e in ledger.entries() if e["kind"] == "reserve"]
    assert ids == ["camp/1#a0", "camp/1#a1"]
    assert ledger.committed() > 0


def test_failed_call_is_charged_conservatively(catalog, ledger):
    from bench.transport import MeteredTransport

    def boom(**kwargs):
        raise TimeoutError("upstream timeout")

    t = MeteredTransport(ledger, catalog, call_fn=boom, max_retries=0)
    result = t.complete("camp/fail", model="private-strong", messages=_messages(), max_tokens=500)
    assert not result.ok
    state = ledger.state("camp/fail#a0")
    assert state["status"] == "settled"
    assert state["usage_based"] is False
    assert state["charged_usd"] == pytest.approx(result.reserved_usd)


def test_missing_usage_is_charged_at_reservation(catalog, ledger):
    from bench.transport import MeteredTransport

    def no_usage(**kwargs):
        return _OkResponse("body", prompt_tokens=None, completion_tokens=None)

    t = MeteredTransport(ledger, catalog, call_fn=no_usage, max_retries=0)
    result = t.complete("camp/nousage", model="private-strong", messages=_messages(), max_tokens=500)
    assert result.text == "body"
    assert result.usage_based is False
    assert result.usd == pytest.approx(result.reserved_usd)


def test_budget_exhaustion_stops_before_dispatch(catalog, ledger):
    from bench.transport import MeteredTransport

    calls = {"n": 0}

    def fake_call(**kwargs):
        calls["n"] += 1
        return _OkResponse("x", prompt_tokens=10, completion_tokens=10)

    t = MeteredTransport(ledger, catalog, call_fn=fake_call, max_retries=0)
    ledger.reserve("blocker", 9.99)
    with pytest.raises(Exception) as exc:
        t.complete("camp/blocked", model="private-strong", messages=_messages(), max_tokens=4000)
    assert "budget" in str(exc.value).lower()
    assert calls["n"] == 0, "a refused reservation must not reach the provider"


def test_transport_refuses_e2ee_and_private_downgrade(catalog, ledger):
    from bench.transport import MeteredTransport

    t = MeteredTransport(ledger, catalog, call_fn=lambda **k: _OkResponse("x", 1, 1))
    with pytest.raises(Exception):
        t.complete("c/e", model="e2ee-only", messages=_messages(), max_tokens=100)


def test_fixture_transport_is_zero_cost_and_marked_mock(catalog):
    from bench.transport import FixtureTransport

    t = FixtureTransport({"front": "{\"goal\": \"g\"}"}, provenance="mock")
    res = t.complete("mock/1", model="front-anon", messages=_messages(), max_tokens=100,
                     meta={"role": "front"})
    assert res.ok
    assert res.usd == 0.0
    assert res.provenance == "mock"


class _OkResponse:
    """Minimal duck-type of an OpenAI chat completion.

    ``model`` must echo the id the harness asked for: an unattributable
    resolved id is a harness fault now, so a double that invents one would be
    testing the wrong thing.
    """

    def __init__(self, text, prompt_tokens=100, completion_tokens=50,
                 model="private-strong"):
        self.choices = [_Choice(text)]
        self.usage = _Usage(prompt_tokens, completion_tokens)
        self.model = model


class _Choice:
    def __init__(self, text):
        self.message = _Msg(text)
        self.finish_reason = "stop"


class _Msg:
    def __init__(self, text):
        self.content = text


class _Usage:
    def __init__(self, prompt_tokens, completion_tokens):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.prompt_tokens_details = None


# ---------------------------------------------------------------------------
# Spec safety policy: no code execution, no external references
# ---------------------------------------------------------------------------


def _good_spec():
    return {
        "canvas": {"width": 800, "height": 500},
        "elements": [
            {"type": "box", "id": "a", "x": -100, "y": 0, "w": 120, "h": 60, "text": "Clean"},
            {"type": "box", "id": "b", "x": 100, "y": 0, "w": 120, "h": 60, "text": "Coat"},
            {"type": "arrow", "id": "ab", "x1": -40, "y1": 0, "x2": 40, "y2": 0},
        ],
        "connections": [{"from": "a", "to": "b", "label": "next"}],
    }


def test_spec_policy_accepts_a_clean_static_spec():
    from bench.static_track import spec_policy

    assert spec_policy(_good_spec()) == []


@pytest.mark.parametrize(
    "mutate,needle",
    [
        (lambda s: s.__setitem__("model", {"file": "model.py"}), "model"),
        (lambda s: s.__setitem__("params", [{"name": "L", "min": 0, "max": 1}]), "params"),
        (lambda s: s["elements"].append({"type": "readout", "expr": "f(1)"}), "readout"),
        (lambda s: s["elements"][0].__setitem__("visible_when", "x > 1"), "visible_when"),
        (lambda s: s["elements"][0].__setitem__("src", "https://example.com/x.png"), "src"),
        (lambda s: s["elements"].append({"type": "image", "href": "file:///etc/passwd"}), "image"),
        (lambda s: s["elements"][0].__setitem__("text", "{{ evil() }}"), "binding"),
        (lambda s: s["elements"][0].__setitem__("type", "rectangle"), "rectangle"),
        (lambda s: s["elements"].append({"type": "box", "x": 1e9, "y": 0}), "coordinate"),
        (lambda s: s.__setitem__("elements", [{"type": "box", "x": 0, "y": 0}] * 400), "too many"),
    ],
)
def test_spec_policy_rejects_executable_or_external_content(mutate, needle):
    from bench.static_track import spec_policy

    spec = _good_spec()
    mutate(spec)
    problems = spec_policy(spec)
    assert problems, f"expected a violation mentioning {needle}"
    assert any(needle.lower() in p.lower() for p in problems), problems


def test_spec_policy_rejects_traversal_ids():
    from bench.static_track import spec_policy

    spec = _good_spec()
    spec["elements"][0]["id"] = "../../etc/passwd"
    assert any("id" in p.lower() for p in spec_policy(spec))


# ---------------------------------------------------------------------------
# Reservation is a hard bound, and settlement cannot exceed it silently
# ---------------------------------------------------------------------------


def _bound(model, messages, max_tokens, image_reserve=0):
    import math

    from bench.transport import input_token_bound

    tokens_in = input_token_bound(messages, image_reserve)
    exact = (tokens_in * model.input_usd + max_tokens * model.output_usd) / 1e6
    return tokens_in, math.ceil(exact * 1e8) / 1e8


def test_reservation_uses_a_full_byte_token_bound(catalog):
    """``bytes`` is a hard upper bound on tokens; ``bytes // 3`` was a guess."""
    from bench.transport import estimate_reservation

    model = catalog.get("private-strong")
    messages = _messages("x" * 4000)
    tokens_in, expected = _bound(model, messages, 1000)
    assert tokens_in >= 4000, "the bound must not divide the byte count down"
    assert estimate_reservation(model, messages, 1000) == pytest.approx(expected)
    assert estimate_reservation(model, messages, 1000) > (
        (4000 // 3 + 256) * model.input_usd + 1000 * model.output_usd
    ) / 1e6


def test_reservation_bound_holds_for_unicode_and_rounds_up(catalog):
    import json

    from bench.transport import estimate_reservation

    model = catalog.get("private-cheap")
    messages = [{"role": "user", "content": "🔥" * 2000}]
    payload_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
    assert payload_bytes >= 8000
    estimate = estimate_reservation(model, messages, 4096)
    _, expected = _bound(model, messages, 4096)
    assert estimate >= expected, "an estimator may never round below the bound"
    assert estimate - expected < 1e-8, "only 8-decimal rounding is allowed to move it"
    # Token-heavy text is not discounted for looking repetitive.
    assert estimate_reservation(model, messages, 0) >= (
        payload_bytes * model.input_usd / 1e6
    )


def _weird_usage(**kwargs):
    class _U:
        def __init__(self, **kw):
            self.prompt_tokens = kw.get("prompt_tokens", None)
            self.completion_tokens = kw.get("completion_tokens", None)
            self.prompt_tokens_details = None

    class _R:
        def __init__(self):
            self.choices = [_Choice("body")]
            self.usage = None if kwargs.get("no_block") else _U(**kwargs)
            self.model = "private-strong"

    return _R()


@pytest.mark.parametrize(
    "usage_kwargs,reason",
    [
        ({"no_block": True}, "no usage block"),
        ({"prompt_tokens": None, "completion_tokens": 10}, "missing"),
        ({"prompt_tokens": 100, "completion_tokens": None}, "missing"),
        ({"prompt_tokens": -5, "completion_tokens": 10}, "malformed"),
        ({"prompt_tokens": "100", "completion_tokens": 10}, "malformed"),
        ({"prompt_tokens": 100, "completion_tokens": float("nan")}, "malformed"),
        ({"prompt_tokens": float("inf"), "completion_tokens": 10}, "malformed"),
        ({"prompt_tokens": 100.5, "completion_tokens": 10}, "malformed"),
    ],
)
def test_unusable_usage_never_undercharges(catalog, ledger, tmp_path, usage_kwargs, reason):
    from bench.audit import CallAuditor
    from bench.transport import MeteredTransport

    transport = MeteredTransport(
        ledger, catalog, call_fn=lambda **k: _weird_usage(**usage_kwargs), max_retries=0,
        auditor=CallAuditor(tmp_path / "calls.jsonl", "weird", catalog_sha256=catalog.sha256),
    )
    result = transport.complete(
        "weird/cell", model="private-strong", messages=_messages(), max_tokens=200
    )
    assert result.usage_based is False
    assert result.usd == pytest.approx(result.reserved_usd)
    state = ledger.state("weird/cell#a0")
    assert state["usage_based"] is False
    assert state["charged_usd"] == pytest.approx(state["reserved_usd"])
    record = [r for r in transport.auditor.records() if r["kind"] == "attempt"][0]
    assert record["usage"]["present"] is False
    assert reason in str(record["usage"]["rejected"]).lower()


def test_settlement_above_the_reserved_bound_fails_closed(catalog, ledger, tmp_path):
    """Reported input tokens above the byte-derived bound break the reservation.

    The reservation still bounds *output* at the catalog ceiling, so this
    scenario needs a reported input count that the request's own bytes cannot
    justify: the same class of fault as a provider inventing usage.
    """
    from bench.audit import CallAuditor
    from bench.transport import MeteredTransport, ReservationUndershoot

    def over(**kwargs):
        return _OkResponse("x", prompt_tokens=20000, completion_tokens=1,
                           model=str(kwargs.get("model") or ""))

    auditor = CallAuditor(tmp_path / "calls.jsonl", "over", catalog_sha256=catalog.sha256)
    transport = MeteredTransport(ledger, catalog, call_fn=over, max_retries=0, auditor=auditor)
    with pytest.raises(ReservationUndershoot):
        transport.complete(
            "over/cell", model="private-cheap", messages=_messages("hi"), max_tokens=1
        )
    state = ledger.state("over/cell#a0")
    assert state["over_reservation"] is True
    assert state["charged_usd"] > state["reserved_usd"], "real spend is never under-recorded"
    assert "over/cell#a0" in ledger.summary()["over_reservation"]
    record = [r for r in auditor.records() if r["kind"] == "attempt"][0]
    assert record["cost"]["over_reservation"] is True
    assert record["harness_error"].startswith("settlement_exceeded_reservation")


def test_output_beyond_the_requested_limit_is_a_harness_fault(catalog, ledger, tmp_path):
    """A provider that ignores the requested output cap stops paid dispatch.

    The reservation covers the catalog ceiling, so this is no longer a budget
    undershoot -- it is a request that did not mean what the config declares.
    """
    from bench.audit import CallAuditor
    from bench.transport import MeteredTransport, OutputCapNotEnforced

    def chatty(**kwargs):
        return _OkResponse("x", prompt_tokens=100, completion_tokens=50)

    auditor = CallAuditor(tmp_path / "calls.jsonl", "out", catalog_sha256=catalog.sha256)
    transport = MeteredTransport(ledger, catalog, call_fn=chatty, max_retries=0,
                                 auditor=auditor)
    with pytest.raises(OutputCapNotEnforced):
        transport.complete(
            "out/cell", model="private-strong", messages=_messages("y" * 2000), max_tokens=10
        )
    record = [r for r in auditor.records() if r["kind"] == "attempt"][0]
    assert record["cost"]["output_over_max_tokens"] is True
    assert record["cost"]["output_over_billable_bound"] is False
    assert record["output_limit"] == {
        "param": "max_completion_tokens",
        "requested_tokens": 10,
        "billable_bound_tokens": 8192,
        "catalog_ceiling_tokens": 8192,
        "over_requested": True,
        "over_billable_bound": False,
        "billed_output_tokens": 50,
    }
    assert record["usage"]["output_tokens"] == 50
    # The reservation was not breached, so the charge is the real usage.
    state = ledger.state("out/cell#a0")
    assert state["over_reservation"] is False
    assert state["charged_usd"] == pytest.approx(
        catalog.get("private-strong").cost_usd(100, 50, 0)
    )


def test_concurrent_transport_calls_never_exceed_the_reserved_cap(tmp_path, catalog):
    import threading

    from bench.ledger import BudgetExceeded, SpendLedger
    from bench.transport import MeteredTransport

    led = SpendLedger(tmp_path / "cap", initial_usd=5.0, monthly_usd=0.01,
                      initial_month="2026-10")

    def ok(**kwargs):
        return _OkResponse("x", prompt_tokens=1, completion_tokens=1,
                           model=str(kwargs.get("model") or ""))

    transport = MeteredTransport(led, catalog, call_fn=ok, max_retries=0)
    outcomes = []
    lock = threading.Lock()

    def worker(i):
        try:
            transport.complete(
                f"race/{i}", model="private-cheap", messages=_messages("hi"), max_tokens=1
            )
            with lock:
                outcomes.append("ok")
        except BudgetExceeded:
            with lock:
                outcomes.append("refused")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert len(outcomes) == 20
    assert all(o in ("ok", "refused") for o in outcomes)
    assert led.committed() <= 0.01 + 1e-9, "the reserved hard cap was breached"
    assert outcomes.count("ok") == led.call_count() == transport.dispatches


def test_cli_budget_banner_reads_the_shared_canonical_ledger(tmp_path, monkeypatch, catalog, capsys):
    """A custom --results-dir must not show a fresh bucket next to the real cap.

    The campaign always draws from DEFAULT_LEDGER_DIR; the pre-flight banner has
    to report that same ledger or a controller can be told "$10 remaining" while
    the shared cap is nearly exhausted.
    """
    import argparse

    from bench import __main__ as cli
    from bench.ledger import SpendLedger, utc_month

    canonical = tmp_path / "canonical_ledger"
    led = SpendLedger(canonical, initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10")
    led.reserve("prior/cell#a0", 4.5, month="2026-10")

    monkeypatch.setattr("bench.pipeline_runner.DEFAULT_LEDGER_DIR", canonical)
    monkeypatch.setattr("bench.catalog.load_default_catalog", lambda: catalog)
    monkeypatch.setattr("bench.stages.select_configs", lambda ids: [])

    seen = {}

    def fake_run_campaign(**kwargs):
        seen.update(kwargs)
        return {
            "meta": {"campaign_id": "banner", "provenance": "measured", "dispatches": 0,
                     "spend": {"usd": 0.0},
                     "tiers": {k: {"state": "insufficient"}
                               for k in ("best", "best_private", "fast", "cheap")}},
            "rows": [],
        }

    monkeypatch.setattr("bench.pipeline_runner.run_campaign", fake_run_campaign)

    args = argparse.Namespace(
        mode="measured", yes=True, configs=["tier-cheap-anon"], cases=[],
        repeats=1, results_dir=str(tmp_path / "custom_results"), resume=False,
        max_cells=1, bucket="monthly", phase="canary", report=False, json=False,
    )
    assert cli._cmd_pipeline(args) == 0
    err = capsys.readouterr().err
    summary = SpendLedger(canonical).summary(month=utc_month())
    assert f"${summary['monthly_remaining_usd']:.2f} remaining" in err
    assert f"${summary['initial_remaining_usd']:.2f} remaining" in err
    assert "$5.50 remaining" in err, err
    assert "$10.00 remaining" not in err, "the banner invented an untouched bucket"
    assert seen["configs"] == []
