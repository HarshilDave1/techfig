"""Same-id dispatch ownership: exactly one caller may spend.

A reservation is the right to spend money. Two workers that race on the same
attempt id must not both conclude "nothing reserved yet" and both dispatch:
``settle`` only records one charge, so the loser's invoice vanishes from the
ledger while the cap still thinks the money is unspent.

``SpendLedger.claim`` makes *check-and-reserve* one critical section and says
who won, and ``MeteredTransport`` dispatches only for the winner. The tests
below assert the invariant (one provider call, one reservation, loser gets
``AlreadyDispatched``) at three isolation levels: threads sharing a ledger,
threads with separate ledger objects over one file, and two processes.
"""

from __future__ import annotations

import multiprocessing as mp
import threading
import time

import pytest

MESSAGES = [{"role": "user", "content": "describe a figure"}]


class _Msg:
    def __init__(self, text):
        self.content = text


class _Choice:
    def __init__(self, text):
        self.message = _Msg(text)
        self.finish_reason = "stop"


class _Usage:
    def __init__(self):
        self.prompt_tokens = 100
        self.completion_tokens = 50
        self.total_tokens = 150
        self.prompt_tokens_details = None


class _OkResponse:
    """Minimal completion. ``model`` must be the id the harness asked for:
    the transport now rejects an unattributable response as a harness fault."""

    def __init__(self, text="ok", model="private-strong"):
        self.choices = [_Choice(text)]
        self.usage = _Usage()
        self.model = model


def _ledger(tmp_path, name="ledger"):
    from bench.ledger import SpendLedger

    return SpendLedger(
        tmp_path / name, initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10"
    )


# ---------------------------------------------------------------------------
# Ledger: claim is an ownership gate, reserve stays idempotent
# ---------------------------------------------------------------------------


def test_claim_reports_ownership_exactly_once(tmp_path):
    led = _ledger(tmp_path)

    state, created = led.claim("camp/front#a0", 0.25)
    assert created is True
    assert state["status"] == "reserved"

    again, created_again = led.claim("camp/front#a0", 0.25)
    assert created_again is False, "a second claim must not own the reservation"
    assert again["status"] == "reserved"
    assert len(led.entries()) == 1, "claim must not append a second reservation"

    led.settle("camp/front#a0", 0.1)
    settled, created_after_settle = led.claim("camp/front#a0", 0.25)
    assert created_after_settle is False
    assert settled["status"] == "settled"
    assert len(led.entries()) == 2


def test_reserve_remains_idempotent_and_cap_bounded(tmp_path):
    from bench.ledger import BudgetExceeded

    led = _ledger(tmp_path, name="ledger2")
    assert led.reserve("a", 1.0)["status"] == "reserved"
    assert led.reserve("a", 1.0)["status"] == "reserved"
    assert len(led.entries()) == 1
    with pytest.raises(BudgetExceeded):
        led.reserve("b", 99.0)
    assert len(led.entries()) == 1, "a refused claim must not be recorded"


# ---------------------------------------------------------------------------
# Transport: threads sharing one ledger
# ---------------------------------------------------------------------------


def test_transport_concurrent_same_id_dispatches_once(catalog, tmp_path, monkeypatch):
    from bench.transport import AlreadyDispatched, MeteredTransport

    led = _ledger(tmp_path, name="shared")
    calls = []
    calls_lock = threading.Lock()

    def fake_call(**kwargs):
        with calls_lock:
            calls.append(kwargs["messages"])
        return _OkResponse()

    # Widen the window that used to exist between "is this id taken?" and
    # "take it". Any implementation that answers the first question outside
    # the reservation lock sleeps here and lets both threads through.
    real_state = led.state

    def slow_state(dispatch_id):
        state = real_state(dispatch_id)
        if state is None:
            time_barrier.wait(timeout=2.0)
        return state

    import threading as _threading

    time_barrier = _threading.Barrier(2, timeout=2.0)
    monkeypatch.setattr(led, "state", slow_state)

    transport = MeteredTransport(led, catalog, call_fn=fake_call, max_retries=0)
    outcomes = []
    outcomes_lock = threading.Lock()

    def worker():
        try:
            transport.complete(
                "camp/race", model="private-strong", messages=MESSAGES, max_tokens=256
            )
            with outcomes_lock:
                outcomes.append("ok")
        except AlreadyDispatched:
            with outcomes_lock:
                outcomes.append("already")
        except threading.BrokenBarrierError:  # pragma: no cover - diagnostic
            with outcomes_lock:
                outcomes.append("barrier-timeout")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(calls) == 1, f"exactly one provider call, got {len(calls)}"
    reservations = [e for e in led.entries() if e["kind"] == "reserve"]
    assert len(reservations) == 1
    assert sorted(outcomes) == ["already", "ok"], outcomes
    assert led.call_count() == 1


def test_transport_concurrent_same_id_across_ledger_instances(catalog, tmp_path):
    """Separate SpendLedger objects (separate fds) over one ledger file."""
    from bench.transport import AlreadyDispatched, MeteredTransport

    calls = []
    calls_lock = threading.Lock()

    def fake_call(**kwargs):
        with calls_lock:
            calls.append(1)
        return _OkResponse()

    start = threading.Barrier(2)
    ledgers = [_ledger(tmp_path, name="shared"), _ledger(tmp_path, name="shared")]
    transports = [MeteredTransport(l, catalog, call_fn=fake_call, max_retries=0) for l in ledgers]
    outcomes = []
    outcomes_lock = threading.Lock()

    def worker(transport):
        start.wait(timeout=5.0)
        try:
            transport.complete(
                "camp/two-ledgers", model="private-strong", messages=MESSAGES, max_tokens=256
            )
            with outcomes_lock:
                outcomes.append("ok")
        except AlreadyDispatched:
            with outcomes_lock:
                outcomes.append("already")

    threads = [threading.Thread(target=worker, args=(t,)) for t in transports]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(calls) == 1, f"one paid call per attempt id, got {len(calls)}"
    assert len([e for e in ledgers[0].entries() if e["kind"] == "reserve"]) == 1
    assert sorted(outcomes) == ["already", "ok"], outcomes


def test_transport_concurrent_same_id_repeatedly_never_double_dispatches(catalog, tmp_path):
    """No monkeypatching: many threads, many ids, natural interleavings."""
    from bench.transport import AlreadyDispatched, MeteredTransport

    led = _ledger(tmp_path, name="stress")
    calls = []
    calls_lock = threading.Lock()

    def fake_call(**kwargs):
        with calls_lock:
            calls.append(1)
        return _OkResponse()

    transport = MeteredTransport(led, catalog, call_fn=fake_call, max_retries=0)
    rounds = 20
    for r in range(rounds):
        start = threading.Barrier(4)

        def worker(i, r=r, start=start):
            start.wait(timeout=5.0)
            try:
                transport.complete(
                    f"camp/stress-{r}", model="private-strong", messages=MESSAGES, max_tokens=128
                )
            except AlreadyDispatched:
                pass

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

    assert len(calls) == rounds, f"one call per id across {rounds} ids, got {len(calls)}"
    assert led.call_count() == rounds


# ---------------------------------------------------------------------------
# Transport: two processes
# ---------------------------------------------------------------------------


def _process_worker(dirname, dispatch_id, start, counter, results):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

    from bench.catalog import Catalog
    from bench.ledger import SpendLedger
    from bench.transport import AlreadyDispatched, MeteredTransport

    payload = results["catalog"]
    catalog = Catalog.from_payload(payload, source="process-test")
    led = SpendLedger(
        Path(dirname) / "ledger", initial_usd=5.0, monthly_usd=10.0, initial_month="2026-10"
    )

    def fake_call(**kwargs):
        with counter.get_lock():
            counter.value += 1
        return _OkResponse()

    transport = MeteredTransport(led, catalog, call_fn=fake_call, max_retries=0)
    start.wait(timeout=10.0)
    try:
        transport.complete(dispatch_id, model="private-strong", messages=MESSAGES, max_tokens=256)
        results["outcomes"].append("ok")
    except AlreadyDispatched:
        results["outcomes"].append("already")


def test_transport_same_id_two_processes_dispatch_once(catalog_payload, tmp_path):
    """flock is per open file description, so this is the real cross-process case."""
    ctx = mp.get_context("fork")
    start = ctx.Barrier(2)
    counter = ctx.Value("i", 0)
    manager = ctx.Manager()
    results = manager.dict()
    results["catalog"] = catalog_payload
    results["outcomes"] = manager.list()

    procs = [
        ctx.Process(
            target=_process_worker,
            args=(str(tmp_path), "camp/proc-race", start, counter, results),
        )
        for _ in range(2)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30.0)

    assert all(p.exitcode == 0 for p in procs), [p.exitcode for p in procs]
    assert counter.value == 1, f"exactly one provider call across processes, got {counter.value}"
    assert sorted(results["outcomes"]) == ["already", "ok"], list(results["outcomes"])

    led = _ledger(tmp_path, name="ledger")
    assert len([e for e in led.entries() if e["kind"] == "reserve"]) == 1
    assert led.call_count() == 1


# ---------------------------------------------------------------------------
# SDK boundary: the production seam, not a canned call_fn
# ---------------------------------------------------------------------------


def test_sdk_boundary_same_id_race_dispatches_once(catalog, tmp_path, monkeypatch):
    """Same-id race through ``default_call_fn``, stubbed only at the SDK.

    The canned-``call_fn`` races above never exercise the seam that failed in
    production. Here the production ``call_fn`` runs and only
    ``litellm.main.completion`` is replaced, so a double dispatch is a real
    second request. The pre-fix check-then-reserve window is widened by making
    the *state probe* rendezvous: an implementation that answers "is this id
    taken?" outside the reservation lock lets both threads through, and both
    reach the SDK stub. Atomic ``claim`` never probes state at all, so the
    barrier is never waited on.
    """
    from bench.transport import AlreadyDispatched, MeteredTransport

    calls = []
    calls_lock = threading.Lock()

    def stub(**kwargs):
        with calls_lock:
            calls.append(kwargs)
            return _OkResponse(model=str(kwargs.get("model") or "private-strong"))

    import litellm

    # Both SDK entry points are replaced: the network is the only thing this
    # test is allowed to control, and a seam that regresses to the package
    # attribute must still land in the counter instead of dialling a provider.
    monkeypatch.setattr(litellm.main, "completion", stub)
    monkeypatch.setattr(litellm, "completion", stub)

    led = _ledger(tmp_path, name="sdk-race")
    window = threading.Barrier(2, timeout=2.0)
    real_state = led.state

    def racy_state(dispatch_id):
        state = real_state(dispatch_id)
        if state is None:
            window.wait(timeout=2.0)  # both pre-fix callers now think it is free
        return state

    monkeypatch.setattr(led, "state", racy_state)

    transport = MeteredTransport(led, catalog, max_retries=0)  # production call_fn
    outcomes = []
    outcomes_lock = threading.Lock()

    def worker():
        try:
            transport.complete(
                "camp/sdk-race", model="private-strong", messages=MESSAGES, max_tokens=256
            )
            with outcomes_lock:
                outcomes.append("ok")
        except AlreadyDispatched:
            with outcomes_lock:
                outcomes.append("already")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(calls) == 1, f"exactly one SDK call, got {len(calls)}"
    reservations = [e for e in led.entries() if e["kind"] == "reserve"]
    settlements = [e for e in led.entries() if e["kind"] == "settle"]
    assert len(reservations) == 1, [e["id"] for e in reservations]
    assert len(settlements) == 1
    assert sorted(outcomes) == ["already", "ok"], outcomes
    assert led.call_count() == 1


def test_sdk_boundary_repeated_same_ids_never_double_dispatch(catalog, tmp_path, monkeypatch):
    """Natural interleavings, production seam, slow provider: one call per id."""
    from bench.transport import AlreadyDispatched, MeteredTransport

    calls = []
    calls_lock = threading.Lock()

    def stub(**kwargs):
        with calls_lock:
            calls.append(1)
        time.sleep(0.002)  # keep the in-flight window open for the racers
        return _OkResponse(model=str(kwargs.get("model") or "private-strong"))

    import litellm

    # See the race test above: both entry points, so no path reaches a provider.
    monkeypatch.setattr(litellm.main, "completion", stub)
    monkeypatch.setattr(litellm, "completion", stub)

    led = _ledger(tmp_path, name="sdk-stress")
    transport = MeteredTransport(led, catalog, max_retries=0)  # production call_fn

    rounds = 10
    for r in range(rounds):
        start = threading.Barrier(4, timeout=5.0)

        def worker(r=r, start=start):
            start.wait(timeout=5.0)
            try:
                transport.complete(
                    f"camp/sdk-stress-{r}",
                    model="private-strong",
                    messages=MESSAGES,
                    max_tokens=128,
                )
            except AlreadyDispatched:
                pass

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

    assert len(calls) == rounds, f"one SDK call per id across {rounds} ids, got {len(calls)}"
    assert led.call_count() == rounds
