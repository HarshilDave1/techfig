"""Real app adapters: the pipeline under test is the app's own pipeline.

Planning goes through ``web.api.main._run_plan`` and building through
``_run_build``, with exactly two things controlled: which model id is used, and
which transport carries the request (the metered one). Validation and rendering
use the app's own ``_web_spec_issues`` / ``_render_spec_to_svg``, so a figure
that passes here is a figure the product would actually accept.

The app's Jev layout picker is an *unmetered* inference call, so it is disabled
during evaluation and the deterministic greedy picker is used instead. That is
a real limitation of these numbers and is stated in the report: measured layout
quality is "greedy cleanup", not "Jev cleanup".
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import scientific
from .catalog import Catalog
from .ledger import BudgetExceeded
from .stages import Stage
from .static_track import StaticCase, critic_messages, repair_messages, FIXTURE_DIR
from .transport import AlreadyDispatched, CallResult, HarnessAttributionError

_APP = None


def app_module():
    """Import the app lazily so offline tests that never build still run."""
    global _APP
    if _APP is None:
        import sys

        repo_root = Path(__file__).resolve().parent.parent
        web_root = repo_root.parent / "techfig-web"
        if str(web_root) not in sys.path:
            sys.path.insert(0, str(web_root))
        import web.api.main as main  # noqa: WPS433

        _APP = main
    return _APP


# ---------------------------------------------------------------------------
# Validation and render (shared by every mode)
# ---------------------------------------------------------------------------


def validate_and_render(
    spec: Any, *, want_png: bool = False, style: Optional[str] = None
) -> Dict[str, Any]:
    """Run the app's validator and renderer on a spec. Never executes model code."""
    out: Dict[str, Any] = {
        "issues": [],
        "svg": None,
        "svg_sha256": None,
        "png_bytes": None,
        "render_error": None,
    }
    if not isinstance(spec, dict):
        out["issues"] = ["spec is not a JSON object"]
        return out

    main = app_module()
    try:
        out["issues"] = list(main._web_spec_issues(spec))
    except Exception as exc:
        out["issues"] = [f"validator raised: {type(exc).__name__}: {exc}"[:300]]
    if out["issues"]:
        return out

    try:
        svg = main._render_spec_to_svg(spec, style)
    except Exception as exc:
        out["render_error"] = f"{type(exc).__name__}: {exc}"[:400]
        return out

    out["svg"] = svg
    out["svg_sha256"] = hashlib.sha256((svg or "").encode("utf-8")).hexdigest()

    if want_png:
        try:
            import cairosvg

            out["png_bytes"] = cairosvg.svg2png(bytestring=(svg or "").encode("utf-8"), output_width=1200)
        except Exception as exc:
            out["render_error"] = f"png: {type(exc).__name__}: {exc}"[:300]
    return out


def svg_text_summary(svg: Optional[str], limit: int = 400) -> str:
    """Cheap, non-executing digest of a rendered figure for the critic prompt."""
    if not svg:
        return "(no svg)"
    import re

    texts = re.findall(r">([^<>]{2,80})<", svg)
    labels = [t.strip() for t in texts if t.strip()][:20]
    kind = "svg" if "<svg" in svg else "unknown"
    return f"{kind}, {len(svg)} bytes, visible text: " + ", ".join(labels)[:limit]


# ---------------------------------------------------------------------------
# Duck-typed completion so the app's parsing code is exercised unchanged
# ---------------------------------------------------------------------------


class _Msg:
    def __init__(self, content: str) -> None:
        self.content = content


class _Choice:
    def __init__(self, content: str) -> None:
        self.message = _Msg(content)
        self.finish_reason = "stop"


class _Usage:
    def __init__(self) -> None:
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.prompt_tokens_details = None


class SimpleCompletion:
    """Minimal object with the attributes ``web.api.main`` reads."""

    def __init__(self, content: str, model: str = "") -> None:
        self.choices = [_Choice(content)]
        self.usage = _Usage()
        self.model = model


# ---------------------------------------------------------------------------
# Measured adapter
# ---------------------------------------------------------------------------


@dataclass
class AdapterResult:
    ok: bool
    payload: Any = None
    error: Optional[str] = None
    dispatched: bool = False
    model: str = ""
    fallback_used: Optional[str] = None
    calls: List[Dict[str, Any]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.calls is None:
            self.calls = []


class AppPipelineAdapter:
    """Drives the real app functions through the metered transport."""

    def __init__(self, transport, catalog: Catalog) -> None:
        self.transport = transport
        self.catalog = catalog

    # -- low level ---------------------------------------------------------

    def _dispatch(
        self,
        dispatch_id: str,
        role: str,
        stage: Stage,
        messages: List[Dict[str, str]],
        *,
        effective_stage: Optional[Stage] = None,
    ) -> CallResult:
        stage = effective_stage or stage
        return self.transport.complete(
            dispatch_id,
            model=stage.model,
            messages=messages,
            max_tokens=stage.max_tokens,
            temperature=stage.temperature,
            effort=stage.effort,
            # Declared privacy is enforced here, at the seam that builds the
            # request: a stage that says "private" cannot quietly dispatch to
            # an anonymised model even if the config-level check was bypassed.
            require_private=(stage.privacy == "private"),
            meta={"role": role},
        )

    def _chain(self, stage: Stage) -> Sequence[Stage]:
        return stage.chain()

    # -- front -------------------------------------------------------------

    def plan(self, prefix: str, case: StaticCase, stage: Stage) -> AdapterResult:
        main = app_module()
        result = AdapterResult(ok=False, model=stage.model)
        for index, candidate in enumerate(self._chain(stage)):
            dispatch_id = f"{prefix}/front" if index == 0 else f"{prefix}/front/fb{index}"
            captured: Dict[str, Any] = {}

            def _router(**kwargs):
                try:
                    call = self._dispatch(dispatch_id, "front", candidate, kwargs["messages"])
                except (BudgetExceeded, AlreadyDispatched, HarnessAttributionError) as exc:
                    captured["stop"] = exc
                    raise
                captured["call"] = call
                result.calls.append(call.to_dict())
                result.dispatched = True
                if not call.ok:
                    raise RuntimeError(call.error or "front call failed")
                return SimpleCompletion(call.text, model=candidate.model)

            model_id = candidate.model if "/" in candidate.model else f"openai/{candidate.model}"
            try:
                with _patched(main, "TEXT_MODEL", model_id), _patched(
                    main, "litellm", _LitellmShim(_router)
                ):
                    out = main._run_plan(case.request)
            except Exception as exc:
                # The app wraps every provider exception in an HTTPException, so a
                # budget refusal or an already-paid dispatch must be recovered from
                # the router, not from the exception type: it is a stop, not a
                # model failure.
                if "stop" in captured:
                    raise captured["stop"]
                result.error = f"{type(exc).__name__}: {exc}"[:400]
                continue
            brief = out.get("brief")
            if not isinstance(brief, dict):
                result.error = "front returned no brief object"
                continue
            result.ok = True
            result.payload = brief
            result.model = candidate.model
            result.fallback_used = None if index == 0 else candidate.model
            return result
        return result

    # -- builder -----------------------------------------------------------

    def build(self, prefix: str, case: StaticCase, brief: Dict[str, Any], stage: Stage) -> AdapterResult:
        main = app_module()
        result = AdapterResult(ok=False, model=stage.model)
        for index, candidate in enumerate(self._chain(stage)):
            dispatch_id = f"{prefix}/builder" if index == 0 else f"{prefix}/builder/fb{index}"
            captured: Dict[str, Any] = {}

            def _router(**kwargs):
                try:
                    call = self._dispatch(dispatch_id, "builder", candidate, kwargs["messages"])
                except (BudgetExceeded, AlreadyDispatched, HarnessAttributionError) as exc:
                    captured["stop"] = exc
                    raise
                result.calls.append(call.to_dict())
                result.dispatched = True
                if not call.ok:
                    raise RuntimeError(call.error or "builder call failed")
                return SimpleCompletion(call.text, model=candidate.model)

            model_id = candidate.model if "/" in candidate.model else f"openai/{candidate.model}"
            try:
                with _patched(main, "BUILDER_MODEL", model_id), _patched(
                    main, "litellm", _LitellmShim(_router)
                ), _greedy_layout():
                    out = main._run_build(brief)
            except Exception as exc:
                if "stop" in captured:
                    raise captured["stop"]
                result.error = f"{type(exc).__name__}: {exc}"[:400]
                continue

            spec = out.get("spec")
            if not isinstance(spec, dict):
                result.error = "; ".join(out.get("validation_errors") or ["builder returned no spec"])[:400]
                continue
            result.ok = True
            result.payload = {"spec": spec, "app_issues": out.get("validation_errors") or [],
                             "app_svg": out.get("svg"), "density": out.get("density")}
            result.model = candidate.model
            result.fallback_used = None if index == 0 else candidate.model
            return result
        return result

    # -- critic / repair ---------------------------------------------------

    def critique(self, prefix: str, case: StaticCase, spec: Dict[str, Any], svg: str,
                 stage: Stage) -> AdapterResult:
        result = AdapterResult(ok=False, model=stage.model)
        for index, candidate in enumerate(self._chain(stage)):
            dispatch_id = f"{prefix}/critic" if index == 0 else f"{prefix}/critic/fb{index}"
            call = self._dispatch(
                dispatch_id, "critic", candidate, critic_messages(case.request, spec, svg_text_summary(svg))
            )
            result.calls.append(call.to_dict())
            result.dispatched = True
            result.model = candidate.model
            if not call.ok:
                result.error = call.error
                continue
            result.ok = True
            result.payload = call.text
            result.fallback_used = None if index == 0 else candidate.model
            return result
        return result

    def repair(self, prefix: str, case: StaticCase, spec: Dict[str, Any],
               findings: List[Dict[str, Any]], stage: Stage) -> AdapterResult:
        result = AdapterResult(ok=False, model=stage.model)
        for index, candidate in enumerate(self._chain(stage)):
            dispatch_id = f"{prefix}/repair" if index == 0 else f"{prefix}/repair/fb{index}"
            call = self._dispatch(
                dispatch_id, "repair", candidate, repair_messages(case.request, spec, findings)
            )
            result.calls.append(call.to_dict())
            result.dispatched = True
            result.model = candidate.model
            if not call.ok:
                result.error = call.error
                continue
            result.ok = True
            result.payload = call.text
            result.fallback_used = None if index == 0 else candidate.model
            return result
        return result


# ---------------------------------------------------------------------------
# Mock adapter: canned model output, real validation and rendering
# ---------------------------------------------------------------------------

MOCK_BRIEF_KEY = "brief"
MOCK_SPEC_KEY = "spec"
MOCK_CRITIC_KEY = "critic"
MOCK_REPAIR_KEY = "repair"


class MockAdapter:
    """Replays fixtures. Nothing here is a model result; provenance is ``mock``.

    The point is coverage of the *harness*: the real validator, renderer and
    deterministic checks all run, so a fixture run proves the pipeline's
    plumbing without pretending to measure a model.
    """

    def __init__(self, catalog: Catalog, fixture_dir: Path = FIXTURE_DIR) -> None:
        self.catalog = catalog
        self.fixture_dir = Path(fixture_dir)

    def _fixture(self, leaf: str, suffix: str) -> Optional[Path]:
        """Resolve ``<leaf><suffix>`` in the static or the scientific fixture set."""
        base = scientific.DIR / leaf.split("/", 1)[1] if leaf.startswith("scientific/") else self.fixture_dir / leaf
        path = Path(f"{base}{suffix}")
        return path if path.is_file() else None

    def _brief(self, case: StaticCase) -> Dict[str, Any]:
        path = self._fixture(case.fixture, ".brief.json")
        if path is None:
            return {
                "goal": case.request[:200],
                "constraints": [],
                "domain_notes": [],
                "done_when": ["figure renders and matches the request"],
                "needs_clarification": case.expect_clarification,
                "reply": "Which figure should I draw?" if case.expect_clarification else "Building it now.",
            }
        return json.loads(path.read_text(encoding="utf-8"))

    def plan(self, prefix: str, case: StaticCase, stage: Stage) -> AdapterResult:
        brief = self._brief(case)
        return AdapterResult(ok=True, payload=brief, dispatched=False, model=f"fixture:{case.id}")

    def build(self, prefix: str, case: StaticCase, brief: Dict[str, Any], stage: Stage) -> AdapterResult:
        # A critic control's builder output is the frozen control spec itself:
        # `<leaf>.good.json` when the case authors one, else `<leaf>.json`.
        path = self._fixture(case.fixture, ".good.json") or self._fixture(case.fixture, ".json")
        if path is None:
            return AdapterResult(ok=False, error=f"no fixture spec for {case.fixture}", dispatched=False)
        spec = json.loads(path.read_text(encoding="utf-8"))
        return AdapterResult(ok=True, payload={"spec": spec}, dispatched=False,
                             model=f"fixture:{case.id}")

    def critique(self, prefix: str, case: StaticCase, spec: Dict[str, Any], svg: str,
                 stage: Stage) -> AdapterResult:
        path = (
            self._fixture(case.critic_fixture, ".critic.json")
            if case.critic_fixture
            else None
        ) or self._fixture(case.fixture, ".critic.json")
        if path is None:
            path = self.fixture_dir / "critic.clean.response.json"
        return AdapterResult(ok=True, payload=path.read_text(encoding="utf-8"),
                             dispatched=False, model="fixture:critic")

    def repair(self, prefix: str, case: StaticCase, spec: Dict[str, Any],
               findings: List[Dict[str, Any]], stage: Stage) -> AdapterResult:
        path = self._fixture(case.fixture, ".repair.json")
        payload = path.read_text(encoding="utf-8") if path is not None else json.dumps(spec)
        return AdapterResult(ok=True, payload=payload, dispatched=False, model="fixture:repair")


# ---------------------------------------------------------------------------
# Patch helpers
# ---------------------------------------------------------------------------


class _LitellmShim:
    """Stands in for ``litellm`` inside ``web.api.main`` only.

    The previous adapter replaced the *package attribute* ``litellm.completion``
    in order to route the app's calls. That also rebound the callable the
    metered seam dispatches through, so a real dispatch re-entered the adapter's
    router with the same dispatch id and died with ``AlreadyDispatched`` after
    the budget had already been committed -- a harness fault that looked like
    two model failures. This shim is installed on the app module object alone:
    the app still goes through the metered transport, and the real litellm
    module (and the seam's ``sdk_completion``) is untouched.
    """

    def __init__(self, completion: Any) -> None:
        self._completion = completion

    @property
    def completion(self) -> Any:
        return self._completion

    def __getattr__(self, name: str) -> Any:
        import litellm

        return getattr(litellm, name)


class _patched:
    def __init__(self, obj, attr: str, value: Any) -> None:
        self.obj, self.attr, self.value = obj, attr, value
        self.had = False

    def __enter__(self):
        self.had = hasattr(self.obj, self.attr)
        self.previous = getattr(self.obj, self.attr, None)
        setattr(self.obj, self.attr, self.value)
        return self

    def __exit__(self, *exc):
        if self.had:
            setattr(self.obj, self.attr, self.previous)
        else:
            delattr(self.obj, self.attr)
        return False


class _greedy_layout:
    """Force the deterministic layout fallback instead of unmetered Jev calls."""

    def __enter__(self):
        from scintillate.engines import layout_loop

        self.previous = layout_loop.make_jev_picker

        def _no_jev(*args, **kwargs):
            raise RuntimeError("Jev layout picker disabled during evaluation (unmetered inference)")

        layout_loop.make_jev_picker = _no_jev
        return self

    def __exit__(self, *exc):
        from scintillate.engines import layout_loop

        layout_loop.make_jev_picker = self.previous
        return False
