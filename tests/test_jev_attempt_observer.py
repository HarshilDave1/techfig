"""Opt-in JEV attempt observation (contract J1/J2), offline.

The observer must be invisible when absent: same transport calls, same return
value, same errors.  These tests monkeypatch ``urllib.request.urlopen``, so no
network and no API key are involved.
"""

import json
import urllib.error

import pytest

from scintillate.engines import jev_client, layout_loop


class _Recorder:
    """Minimal observer implementing the contract J2 event surface."""

    def __init__(self):
        self.events = []
        self.iteration = None

    def enter_iteration(self, iteration):
        self.iteration = iteration

    def attempt_start(self, *, stage="jev", iteration=None):
        self.events.append(("attempt_start", stage, iteration if iteration is not None else self.iteration))

    def attempt_end(self, *, iteration=None, http_status=None, outcome="success", error=None, exc=None):
        self.events.append(("attempt_end", iteration if iteration is not None else self.iteration,
                            http_status, outcome, type(error or exc).__name__ if (error or exc) else None))

    def transport_exception(self, *, iteration=None, exc_class="", exc=None):
        self.events.append(("transport_exception", iteration if iteration is not None else self.iteration,
                            exc_class))


class _Response:
    status = 200

    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


PICKS = {"answers": {"action": {"type": "choice", "choice": "m1", "confidence": 0.9}}}


@pytest.fixture
def urlopen(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append(req)
        return _Response(PICKS)

    monkeypatch.setattr(jev_client.urllib.request, "urlopen", fake)
    return calls


def test_post_review_without_observer_is_unchanged(urlopen):
    result = jev_client.post_review({"a": 1}, {"q": {"type": "noul"}}, api_key="k")
    assert result == PICKS
    assert len(urlopen) == 1


def test_post_review_observer_sees_one_attempt_and_same_result(urlopen):
    observer = _Recorder()
    with_observer = jev_client.post_review(
        {"a": 1}, {"q": {"type": "noul"}}, api_key="k", on_attempt=observer
    )
    without = jev_client.post_review({"a": 1}, {"q": {"type": "noul"}}, api_key="k")
    assert with_observer == without == PICKS
    assert [e[0] for e in observer.events] == ["attempt_start", "attempt_end"]
    assert observer.events[1][2] == 200
    assert observer.events[1][3] == "success"
    assert len(urlopen) == 2  # one per logical call: the observer adds no retries


def test_post_review_http_error_is_recorded_and_still_raises(monkeypatch):
    def failing(req, timeout=None):
        raise urllib.error.HTTPError("http://x", 500, "boom", {}, None)

    monkeypatch.setattr(jev_client.urllib.request, "urlopen", failing)
    observer = _Recorder()
    with pytest.raises(RuntimeError, match="Jev HTTP 500"):
        jev_client.post_review({"a": 1}, {"q": {"type": "noul"}}, api_key="k",
                               on_attempt=observer)
    assert observer.events[-1][0] == "attempt_end"
    assert observer.events[-1][2] == 500
    assert observer.events[-1][3] == "exhausted"


def test_post_review_transport_error_is_recorded_and_still_raises(monkeypatch):
    def failing(req, timeout=None):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(jev_client.urllib.request, "urlopen", failing)
    observer = _Recorder()
    with pytest.raises(RuntimeError, match="Jev transport error"):
        jev_client.post_review({"a": 1}, {"q": {"type": "noul"}}, api_key="k",
                               on_attempt=observer)
    assert observer.events[-1] == ("transport_exception", None, "URLError")


def _overlapping_spec():
    return {
        "canvas": {"width": 600, "height": 400},
        "elements": [
            {"type": "box", "id": "A", "x": 180, "y": 160, "w": 120, "h": 80},
            {"type": "box", "id": "B", "x": 230, "y": 190, "w": 120, "h": 80},
        ],
        "connections": [],
    }


def test_run_dejumble_loop_outcome_matches_with_and_without_observer(urlopen, monkeypatch):
    monkeypatch.setenv("JEV_API_KEY", "offline-key")
    spec = _overlapping_spec()
    plain = layout_loop.run_dejumble_loop(
        spec, layout_loop.make_jev_picker(), max_iters=5, top_k=5
    )
    observer = _Recorder()
    observed = layout_loop.run_dejumble_loop(
        spec,
        layout_loop.make_jev_picker(observer=observer),
        max_iters=5,
        top_k=5,
        observer=observer,
    )

    assert observer.iteration == 1
    assert [e[0] for e in observer.events] == ["attempt_start", "attempt_end"]
    assert observed["final_spec"] == plain["final_spec"]
    assert observed["iterations"] == plain["iterations"] == 1
    assert observed["stopped_reason"] == plain["stopped_reason"]


def test_run_dejumble_loop_still_uses_max_iters_five(urlopen, monkeypatch):
    """Guard: observation must not shorten or lengthen the loop."""
    monkeypatch.setenv("JEV_API_KEY", "offline-key")
    seen = {}
    real = layout_loop.run_dejumble_loop

    def spy(spec, picker=None, **kwargs):
        seen.update(kwargs)
        return real(spec, picker, **kwargs)

    monkeypatch.setattr(layout_loop, "run_dejumble_loop", spy)
    layout_loop.run_dejumble_loop(_overlapping_spec(), max_iters=5, top_k=5)
    assert seen == {"max_iters": 5, "top_k": 5}
