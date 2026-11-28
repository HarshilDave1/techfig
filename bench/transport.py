"""Metered model transport: reserve, dispatch, settle, audit. Every attempt.

Nothing in the pipeline calls ``litellm`` directly. It calls this, which
refuses to build a request until the ledger has accepted a reservation for the
worst-case cost of that request. Refusal happens *before* the provider is
touched, so a budget stop costs $0.

Reservation is a **hard upper bound**, not a heuristic:

* Input tokens <= UTF-8 bytes of the request. Every tokenizer in use here is
  byte-level, and a byte-level token consumes at least one byte, so a request
  of N bytes cannot become more than N tokens. The serialised messages are
  counted *with* role keys and JSON punctuation, so the structural characters
  that a chat template would add are already paid for.
* Plus a fixed chat-template/tool-wrapper allowance and a per-message
  allowance, so a template that injects more than the raw bytes is still
  covered.
* Output is reserved at the **catalog completion ceiling**, not at the
  ``max_tokens`` the stage asked for. A stage's ``max_tokens`` is a *requested*
  limit, and a provider that quietly ignores it (or bills reasoning tokens
  outside it) must not be able to spend past the reservation: the 2026-10-21
  screen asked for 8192 and was charged for 32768 output tokens. The requested
  limit and the billable upper bound are therefore separate numbers everywhere
  (audit, ledger meta, run.json). A model whose catalog entry has no finite
  completion ceiling is ineligible: there is no safe bound to reserve against.
* With no cache discount anywhere and no assumption that a reasoning model
  stops early.

If the provider still reports more usage than the bound (or a resolved model id
that differs from the requested one) that is a **harness attribution fault**,
not a model-quality failure: the ledger is settled conservatively, the attempt
is written to the audit, and the paid dispatch stops.

Every attempt -- success, error, fallback, retry, critic, repair -- is appended
to the campaign's call audit (``bench.audit``) with the exact returned usage,
the requested model, the SDK model string, the endpoint identity, the resolved
upstream id, the pricing inputs and the reservation/settlement correlation.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from . import audit as audit_mod
from .catalog import Catalog, ModelInfo
from .ledger import SpendLedger
from .route_policy import RoutePolicy

# Chat-template and tool-wrapper overhead, in tokens, added to every estimate.
PROMPT_OVERHEAD_TOKENS = 256
# Per-message structural allowance (role markers, separators, delimiters).
PER_MESSAGE_OVERHEAD_TOKENS = 16
# Relative slack when comparing a settled charge with its reservation. The
# reservation is a bound; this only absorbs 8-decimal rounding, never a real
# undershoot (which is orders of magnitude larger).
SETTLEMENT_SLACK_REL = 1e-6
SETTLEMENT_SLACK_ABS = 1e-9

# Order in which a call carrying several simultaneous attribution faults is
# reported. `resolved_id` first (nothing about the output is attributable),
# then the billable-bound breach (the provider spent past the reserve), then an
# actual settlement above the reservation, then a requested cap the provider
# ignored (always implied by a billable-bound breach, because the billable
# bound is `max(catalog ceiling, requested)`).
FAULT_PRECEDENCE = ("resolved_id", "output_bound", "reservation", "output_cap")


def _litellm_model(model_id: str) -> str:
    return model_id if "/" in model_id else f"openai/{model_id}"


def _ceil_usd(value: float) -> float:
    """Round up to 8 decimals: an upper bound may never round downward."""
    if value <= 0:
        return 0.0
    return math.ceil(value * 1e8) / 1e8


class AlreadyDispatched(RuntimeError):
    """Raised instead of re-sending a dispatch id the ledger has already seen.

    A settled attempt was paid for; an open one may or may not have been. In
    both cases a second provider request would be double spending that the
    ledger cannot record (``settle`` refuses to touch a settled id), so the
    transport stops *before* touching the network and lets the caller mark the
    stage indeterminate.
    """


class HarnessAttributionError(RuntimeError):
    """A paid call whose attribution the harness cannot prove.

    Raised *after* the ledger is settled conservatively and the audit record is
    durable. Never a model failure: the output may be fine, but the harness
    cannot say which model produced it or that its cost was bounded, so the
    result must not enter a comparison.

    ``call`` is the exact :class:`CallResult` for the faulting attempt. The
    exception is the only thing that survives the adapter's stack unwinding, so
    without it the terminal run JSON could not account for a paid call that
    ``calls.jsonl`` and the ledger both hold -- the 2026-10-21 screen's builder
    charge was missing from the row for exactly that reason.
    """

    def __init__(
        self,
        message: str,
        *,
        attempt_id: str = "",
        kind: str = "attribution",
        call: Optional["CallResult"] = None,
    ) -> None:
        super().__init__(message)
        self.attempt_id = attempt_id
        self.kind = kind
        self.call = call


class UpstreamModelMismatch(HarnessAttributionError):
    """The provider resolved the request to a different (or no) model id."""


class ReservationUndershoot(HarnessAttributionError):
    """The settled charge exceeded the reserved hard cap."""


class OutputBoundExceeded(HarnessAttributionError):
    """The provider reported more output than the reserved billable bound."""


class OutputCapNotEnforced(HarnessAttributionError):
    """The provider reported more output than the request's own limit.

    The stage asked for a finite output budget and the provider returned more
    than it. That is not a model-quality fact: the request did not mean what
    the config declares, so the cell is not comparable with the rest of the
    campaign and continuing to pay for more cells would measure an unbounded
    model. Fail closed and keep the evidence.
    """


class RouteQuarantined(ValueError):
    """The route is quarantined for paid evaluation; nothing was dispatched.

    Raised *before* a reservation exists, so it costs $0 and must never be
    reported as a model or budget failure. Config validation refuses such a
    configuration even earlier; this is the transport-level backstop for any
    caller that builds a request directly.
    """


def _message_bytes(messages: List[Dict[str, Any]]) -> int:
    return len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))


def input_token_bound(messages: List[Dict[str, Any]], image_token_reserve: int = 0) -> int:
    """Hard upper bound on input tokens for a text-only chat request."""
    return (
        _message_bytes(messages)
        + PROMPT_OVERHEAD_TOKENS
        + PER_MESSAGE_OVERHEAD_TOKENS * max(0, len(messages))
        + max(0, int(image_token_reserve or 0))
    )


def output_limit_param(model: ModelInfo, effort: Optional[str] = None) -> str:
    """Which wire parameter carries this model's output budget.

    Reasoning tokens are generated and billed as completion tokens, so a
    reasoning model's limit has to bound reasoning *and* text together. On an
    OpenAI-compatible endpoint that is ``max_completion_tokens``; the legacy
    ``max_tokens`` is a separate, narrower field that the 2026-10-21 screen
    showed is not enforced for a reasoning model (8192 requested, 32768
    completion tokens reported). Sending the wrong one is exactly the failure
    this function exists to prevent.
    """
    return "max_completion_tokens" if model.reasoning else "max_tokens"


def output_billable_bound(model: ModelInfo, requested_max_tokens: int) -> int:
    """Conservative output bound for a reservation, in tokens.

    Never the requested limit: a provider that ignores it (or that bills
    reasoning tokens on top of it) would then be able to settle above the
    reservation. The catalog completion ceiling is the provider's own published
    maximum, so it is the finite number we can reserve against. When the
    catalog publishes no ceiling there is no safe bound and the call must not
    be dispatched at all.
    """
    ceiling = model.max_output
    if ceiling is None or int(ceiling) <= 0:
        raise ValueError(
            f"{model.id}: no finite completion ceiling in the catalog; "
            f"refusing to reserve an unbounded output budget"
        )
    return max(int(ceiling), max(0, int(requested_max_tokens)))


def estimate_reservation(
    model: ModelInfo,
    messages: List[Dict[str, Any]],
    output_tokens: int,
    image_token_reserve: int = 0,
) -> float:
    """Worst-case cost of one call, in USD. Raises when the price is unknown.

    ``output_tokens`` is the *billable* output bound -- pass
    :func:`output_billable_bound`, not the limit the stage asked for. See the
    module docstring for why ``bytes`` is a hard input bound rather than the
    old ``bytes // 3`` guess. ``output_tokens <= 0`` is treated as zero output,
    which cannot under-charge a provider that reports actual output: that case
    trips :class:`OutputBoundExceeded` after the fact.
    """
    if not model.price_known:
        raise ValueError(f"{model.id}: price unknown, cannot reserve")
    assert model.input_usd is not None and model.output_usd is not None
    tokens_in = input_token_bound(messages, image_token_reserve)
    tokens_out = max(0, int(output_tokens))
    return _ceil_usd((tokens_in * model.input_usd + tokens_out * model.output_usd) / 1e6)


@dataclass
class CallResult:
    dispatch_id: str
    model: str
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    usd: Optional[float] = 0.0
    reserved_usd: Optional[float] = None
    latency_s: float = 0.0
    error: Optional[str] = None
    finish_reason: str = ""
    upstream_model: str = ""
    usage_based: bool = True
    provenance: str = "measured"
    attempts: int = 1
    effort: Optional[str] = None
    # --- exact-attribution fields (audit detail, also kept in run.json) ------
    attempt_id: str = ""
    role: str = ""
    sdk_model: str = ""
    usage_present: bool = False
    usage_raw: Optional[Dict[str, Any]] = None
    usage_rejected: Optional[str] = None
    resolved_id_status: str = ""
    resolved_alias: Optional[str] = None
    request_sha256: str = ""
    output_sha256: str = ""
    reserved_tokens_in: int = 0
    reserved_tokens_out: int = 0
    # Requested output limit vs the billable bound the reservation used. They
    # are deliberately different numbers: only the catalog ceiling is trusted.
    requested_output_tokens: int = 0
    billable_output_bound: int = 0
    output_limit_param: str = ""
    reasoning_tokens: int = 0
    billable_output_tokens: int = 0
    usage_anomalies: List[str] = field(default_factory=list)
    pricing: Dict[str, Any] = field(default_factory=dict)
    settlement: Dict[str, Any] = field(default_factory=dict)
    over_reservation: bool = False
    output_over_limit: bool = False
    harness_error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.harness_error is None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dispatch_id": self.dispatch_id,
            "attempt_id": self.attempt_id,
            "role": self.role,
            "model": self.model,
            "sdk_model": self.sdk_model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "usage_present": self.usage_present,
            "usage_raw": self.usage_raw,
            "usage_rejected": self.usage_rejected,
            "usd": self.usd,
            "reserved_usd": self.reserved_usd,
            "reserved_tokens_in": self.reserved_tokens_in,
            "reserved_tokens_out": self.reserved_tokens_out,
            "requested_output_tokens": self.requested_output_tokens,
            "billable_output_bound": self.billable_output_bound,
            "output_limit_param": self.output_limit_param,
            "reasoning_tokens": self.reasoning_tokens,
            "billable_output_tokens": self.billable_output_tokens,
            "usage_anomalies": list(self.usage_anomalies),
            "latency_s": round(self.latency_s, 4),
            "error": self.error,
            "harness_error": self.harness_error,
            "finish_reason": self.finish_reason,
            "upstream_model": self.upstream_model,
            "resolved_id_status": self.resolved_id_status,
            "resolved_alias": self.resolved_alias,
            "request_sha256": self.request_sha256,
            "output_sha256": self.output_sha256,
            "pricing": self.pricing,
            "settlement": self.settlement,
            "over_reservation": self.over_reservation,
            "output_over_limit": self.output_over_limit,
            "usage_based": self.usage_based,
            "provenance": self.provenance,
            "attempts": self.attempts,
            "effort": self.effort,
            "ok": self.ok,
        }


def _coerce_tokens(value: Any) -> Optional[int]:
    """A reported token count, or ``None`` when it is not a usable count.

    Rejects booleans, negatives, non-finite floats, fractions and strings. A
    malformed count must never be read as zero: that would under-charge.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0 or value != int(value):
            return None
        return int(value)
    return None


def _extract_usage(response: Any) -> Dict[str, Any]:
    """Exact provider usage, or an explicit "not usable" verdict.

    ``present`` is only True when both prompt and completion counts are usable
    non-negative integers. Anything else is reported with a reason so the audit
    can distinguish "the provider sent nothing" from "the provider sent
    nonsense".
    """
    usage = getattr(response, "usage", None)
    if usage is None:
        return {"present": False, "rejected": "no usage block", "raw": None}
    raw = audit_mod.jsonable(usage)
    if hasattr(usage, "model_dump"):
        try:
            raw = audit_mod.jsonable(usage.model_dump())
            usage = usage.model_dump()
        except Exception:
            pass
    if not isinstance(usage, dict):
        usage = {
            "prompt_tokens": getattr(usage, "prompt_tokens", None),
            "completion_tokens": getattr(usage, "completion_tokens", None),
            "prompt_tokens_details": getattr(usage, "prompt_tokens_details", None),
            "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", None),
            "input_tokens": getattr(usage, "input_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
        }
        raw = audit_mod.jsonable(usage)
    if not isinstance(usage, dict):
        return {"present": False, "rejected": "usage block is not a mapping", "raw": raw}

    prompt = _coerce_tokens(usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _coerce_tokens(usage.get("input_tokens"))
    completion = _coerce_tokens(usage.get("completion_tokens"))
    if completion is None:
        completion = _coerce_tokens(usage.get("output_tokens"))

    reasons: List[str] = []
    if prompt is None:
        reasons.append("input/prompt token count missing or malformed")
    if completion is None:
        reasons.append("output/completion token count missing or malformed")
    if reasons:
        return {"present": False, "rejected": "; ".join(reasons), "raw": raw}
    assert prompt is not None and completion is not None

    details = usage.get("prompt_tokens_details")
    cached_raw = None
    if isinstance(details, dict):
        cached_raw = details.get("cached_tokens")
    if cached_raw is None:
        cached_raw = usage.get("cache_read_input_tokens")
    if cached_raw is None:
        cached_raw = usage.get("cached_tokens")
    cached: Optional[int] = _coerce_tokens(cached_raw)
    cache_note = None
    if cached is None:
        if cached_raw is not None:
            cache_note = "cached token count malformed; charging full input rate"
        cached = 0
    elif cached > prompt:
        cache_note = "cached tokens exceed input tokens; charging full input rate"
        cached = 0

    # Reasoning tokens are billed at the output rate and are generated under
    # the output budget, so the billable output is the larger of the two
    # reported counts. The observed screen reported reasoning_tokens=32771
    # against completion_tokens=32768 (a nested block that cannot be a subset);
    # billing only ``completion_tokens`` there would under-report real spend.
    completion_extras = usage.get("completion_tokens_details")
    reasoning_raw: Any = None
    if isinstance(completion_extras, dict):
        reasoning_raw = completion_extras.get("reasoning_tokens")
    if reasoning_raw is None:
        reasoning_raw = usage.get("reasoning_tokens")
    reasoning = _coerce_tokens(reasoning_raw)
    anomalies: List[str] = []
    if reasoning is None:
        if reasoning_raw is not None:
            anomalies.append("reasoning token count malformed; billing completion only")
        reasoning = 0
    billable_output = max(int(completion), int(reasoning))
    if reasoning > completion:
        anomalies.append(
            f"reasoning_tokens {reasoning} > completion_tokens {completion}; "
            f"billing the larger count"
        )

    return {
        "present": True,
        "input_tokens": int(prompt),
        "output_tokens": int(completion),
        "reasoning_tokens": int(reasoning),
        "billable_output_tokens": int(billable_output),
        "cached_tokens": int(cached),
        "anomalies": anomalies,
        "raw": raw,
        "cache_note": cache_note,
    }


def sdk_completion() -> Callable[..., Any]:
    """The unpatched lower-level SDK callable the metered seam dispatches through.

    Adapters route the *app's* LLM traffic by swapping the app module's
    ``litellm`` reference (``bench.adapters._LitellmShim``); nothing in this
    harness may rebind the real ``litellm`` module. As a second line of defence
    the seam resolves the implementation object ``litellm.main.completion``
    rather than the package attribute ``litellm.completion``. If the package
    attribute were patched (as an earlier adapter did), the harness would call
    its own router, re-enter ``MeteredTransport.complete`` with the same
    dispatch id and fail with ``AlreadyDispatched`` after a budget hit -- a
    harness fault that reads like two model failures.
    """
    import litellm

    candidate = getattr(getattr(litellm, "main", None), "completion", None)
    if callable(candidate):
        return candidate
    completion = getattr(litellm, "completion", None)
    if callable(completion):
        return completion
    raise RuntimeError("litellm exposes no completion callable; refusing to dispatch")


def default_call_fn(
    *,
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int,
    temperature: float,
    effort: Optional[str],
    timeout_s: float,
    output_limit_param: str = "max_tokens",
) -> Any:
    """One real provider call. Kept boring on purpose: no retries, no streaming.

    ``output_limit_param`` is chosen by :func:`output_limit_param` from the
    catalog: reasoning models get ``max_completion_tokens`` so the budget
    covers reasoning tokens. Exactly one of the two fields is ever sent -- a
    request carrying both is ambiguous to the provider and to the audit.
    """
    import warnings

    warnings.filterwarnings("ignore")
    import litellm

    litellm.suppress_debug_info = True
    litellm.telemetry = False

    from scintillate.engines.llm_defaults import completion_kwargs

    if output_limit_param not in ("max_tokens", "max_completion_tokens"):
        raise ValueError(f"refusing unknown output limit parameter {output_limit_param!r}")

    kwargs: Dict[str, Any] = completion_kwargs(temperature=temperature)
    kwargs.update(
        model=_litellm_model(model),
        messages=messages,
        timeout=timeout_s,
        num_retries=0,
        stream=False,
        extra_body={
            "venice_parameters": {
                "include_venice_system_prompt": False,
                "enable_web_search": "off",
            }
        },
    )
    kwargs[output_limit_param] = max(0, int(max_tokens))
    if effort is not None:
        kwargs["reasoning_effort"] = effort
        kwargs["allowed_openai_params"] = ["reasoning_effort"]
        kwargs["extra_body"]["venice_parameters"]["disable_thinking"] = effort == "none"
    return sdk_completion()(**kwargs)


class MeteredTransport:
    """Every dispatch goes through a reservation. No exceptions, no bypass."""

    def __init__(
        self,
        ledger: SpendLedger,
        catalog: Catalog,
        *,
        call_fn: Optional[Callable[..., Any]] = None,
        max_retries: int = 0,
        retry_delay_s: float = 0.0,
        timeout_s: float = 180.0,
        bucket: str = "monthly",
        provenance: str = "measured",
        auditor: Optional[audit_mod.CallAuditor] = None,
        aliases: Optional[Dict[str, Any]] = None,
        policy: Optional[RoutePolicy] = None,
    ) -> None:
        self.ledger = ledger
        self.catalog = catalog
        self.call_fn = call_fn or default_call_fn
        self.max_retries = max(0, int(max_retries))
        self.retry_delay_s = max(0.0, float(retry_delay_s))
        self.timeout_s = float(timeout_s)
        self.bucket = bucket
        self.provenance = provenance
        self.auditor = auditor
        self.aliases = aliases if aliases is not None else audit_mod.load_aliases()
        self.policy = policy
        self.dispatches = 0
        self.spent_usd = 0.0
        self.harness_faults = 0

    # ------------------------------------------------------------------ audit

    def _audit(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        attempt_number: int,
        role: str,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        temperature: float,
        effort: Optional[str],
        reserved_usd: Optional[float],
        reserved_tokens_in: int,
        reserved_tokens_out: int,
        requested_output_tokens: int,
        output_limit_param: str,
        latency_s: float,
        finish_reason: str,
        upstream_model: str,
        resolved: Dict[str, Any],
        usage: Dict[str, Any],
        cost_usd: Optional[float],
        settlement: Optional[Dict[str, Any]],
        text: str,
        error: Optional[str],
        harness_error: Optional[str],
        output_over_limit: bool,
        output_over_requested: bool,
        over_reservation: bool,
    ) -> None:
        if self.auditor is None:
            return
        info = self.catalog.get(model)
        pricing = {
            "model": model,
            "input_usd_per_m": None if info is None else info.input_usd,
            "cache_usd_per_m": None if info is None else info.cache_usd,
            "output_usd_per_m": None if info is None else info.output_usd,
            "catalog_sha256": self.catalog.sha256,
            "catalog_source": self.catalog.source,
        }
        record = {
            "campaign_id": self.auditor.campaign_id,
            "dispatch_id": dispatch_id,
            "attempt_id": attempt_id,
            "attempt_number": int(attempt_number),
            "role": role,
            "provenance": self.provenance,
            "requested": {
                "model": model,
                "sdk_model": _litellm_model(model),
                "provider_prefix": audit_mod.model_prefix(_litellm_model(model)),
                "endpoint": audit_mod.endpoint_identity(),
                "max_tokens": int(max_tokens),
                "temperature": temperature,
                "effort": effort,
                "messages_sha256": audit_mod.canonical_messages_digest(messages),
                "input_bytes": _message_bytes(messages),
                "n_messages": len(messages),
                "reserved_tokens_in": int(reserved_tokens_in),
                "reserved_tokens_out": int(reserved_tokens_out),
            },
            # The requested limit is what the stage asked for; the billable
            # bound is the catalog ceiling the ledger reserved against. They
            # differ on purpose and both are recorded, so a reader can see
            # whether the provider honoured the request.
            "output_limit": {
                "param": output_limit_param,
                "requested_tokens": int(requested_output_tokens),
                "billable_bound_tokens": int(reserved_tokens_out),
                "catalog_ceiling_tokens": None if info is None else info.max_output,
                "over_requested": bool(output_over_requested),
                "over_billable_bound": bool(output_over_limit),
                "billed_output_tokens": usage.get("billable_output_tokens"),
            },
            "resolved": resolved,
            "usage": usage,
            "response": {
                "finish_reason": finish_reason,
                "output_sha256": audit_mod.text_digest(text),
                "output_chars": len(text or ""),
                "empty": not bool(str(text or "").strip()),
            },
            "cost": {
                "pricing": pricing,
                "reserved_usd": reserved_usd,
                "charged_usd": cost_usd,
                "usage_based": bool(usage.get("present")),
                "over_reservation": over_reservation,
                "output_over_max_tokens": output_over_requested,
                "output_over_billable_bound": output_over_limit,
                "settlement": settlement or {},
            },
            "latency_s": round(float(latency_s or 0.0), 6),
            "error": error,
            "harness_error": harness_error,
        }
        try:
            self.auditor.append_attempt(record)
        except Exception as exc:
            # An unreadable audit is the same as no audit: the output must not
            # be accepted as evidence. Close the reservation conservatively and
            # stop the campaign as a harness fault.
            try:
                self.ledger.settle(
                    attempt_id, None, usage_based=False, note=f"audit write failed: {exc}"
                )
            except Exception:
                pass
            self.harness_faults += 1
            raise HarnessAttributionError(
                f"call_audit_write_failed: {type(exc).__name__}: {exc}",
                attempt_id=attempt_id,
                kind="audit_write",
            )

    # --------------------------------------------------------------- dispatch

    def complete(
        self,
        dispatch_id: str,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        temperature: float = 0.2,
        effort: Optional[str] = None,
        image_token_reserve: int = 0,
        allow_e2ee: bool = False,
        require_private: bool = False,
        month: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> CallResult:
        info = self.catalog.get(model)
        ok, reason = self.catalog.eligibility(
            model,
            effort=effort,
            max_tokens=max_tokens,
            allow_e2ee=allow_e2ee,
            require_private=require_private,
        )
        if not ok or info is None:
            raise ValueError(f"ineligible model for dispatch: {reason}")

        # Fail closed before any reservation: a route we have already observed
        # ignoring a finite output budget is not dispatchable, and that refusal
        # must cost nothing. Config validation refuses these earlier; this
        # backstop also covers direct callers and fallback chains.
        if self.policy is not None:
            blocked = self.policy.quarantined(model)
            if blocked is not None:
                raise RouteQuarantined(
                    f"route {model!r} is quarantined for paid evaluation: "
                    f"{blocked.summary()}"
                )

        requested_out = max(0, int(max_tokens))
        # The ledger reserves the catalog ceiling, not the requested limit: a
        # provider that ignores `max_tokens` must not be able to settle above
        # the reservation (2026-10-21: 8192 requested, 32768 billed).
        billable_out = output_billable_bound(info, requested_out)
        limit_param = output_limit_param(info, effort)
        estimate = estimate_reservation(info, messages, billable_out, image_token_reserve)
        tokens_in = input_token_bound(messages, image_token_reserve)
        tokens_out = billable_out
        role = str((meta or {}).get("role") or "")
        request_sha = audit_mod.canonical_messages_digest(messages)
        last_error: Optional[str] = None
        attempts = 0
        for attempt in range(self.max_retries + 1):
            attempts = attempt + 1
            attempt_id = f"{dispatch_id}#a{attempt}"
            # The reservation is the gate *and* the ownership proof. `claim`
            # answers "is this id taken?" and takes it inside one critical
            # section, so exactly one caller can ever be told it owns the id.
            # Reading state first and reserving afterwards let two workers both
            # see "free" and both dispatch; `settle` records only one charge, so
            # the loser's spend vanished from the ledger while the cap still
            # treated the money as unspent. A settled id was already invoiced;
            # an open one may be in flight. Either way a second request is spend
            # we cannot record, so the loser stops before touching the network.
            existing, created = self.ledger.claim(
                attempt_id,
                estimate,
                bucket=self.bucket,
                month=month,
                meta={
                    "model": model,
                    # The requested stage limit and the bound the reservation
                    # actually used are different numbers by design.
                    "requested_output_tokens": requested_out,
                    "reserved_output_bound_tokens": billable_out,
                    "output_limit_param": limit_param,
                    **({"role": role} if role else {}),
                },
            )
            if not created:
                raise AlreadyDispatched(
                    f"{attempt_id} is already {existing.get('status')} in the ledger "
                    f"(charged {existing.get('charged_usd')}, reserved "
                    f"{existing.get('reserved_usd')}); refusing to dispatch it again"
                )
            started = time.perf_counter()
            try:
                response = self.call_fn(
                    model=model,
                    messages=messages,
                    max_tokens=requested_out,
                    temperature=temperature,
                    effort=effort,
                    timeout_s=self.timeout_s,
                    output_limit_param=limit_param,
                )
            except Exception as exc:  # transport, quota, auth, unknown-model
                last_error = f"{type(exc).__name__}: {exc}"[:800]
                latency = time.perf_counter() - started
                state = self.ledger.settle(
                    attempt_id, None, usage_based=False, note="call raised"
                )
                self.spent_usd += estimate
                self.dispatches += 1
                self._audit(
                    attempt_id=attempt_id,
                    dispatch_id=dispatch_id,
                    attempt_number=attempt,
                    role=role,
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    effort=effort,
                    reserved_usd=estimate,
                    reserved_tokens_in=tokens_in,
                    reserved_tokens_out=tokens_out,
                    requested_output_tokens=requested_out,
                    output_limit_param=limit_param,
                    latency_s=latency,
                    finish_reason="",
                    upstream_model="",
                    resolved={"status": "missing", "requested": model, "returned": ""},
                    usage={"present": False, "rejected": "call raised", "raw": None},
                    cost_usd=estimate,
                    settlement=state,
                    text="",
                    error=last_error,
                    harness_error=None,
                    output_over_limit=False,
                    output_over_requested=False,
                    over_reservation=False,
                )
                if attempt < self.max_retries:
                    if self.retry_delay_s:
                        time.sleep(self.retry_delay_s)
                    continue
                return CallResult(
                    dispatch_id=dispatch_id,
                    model=model,
                    latency_s=latency,
                    reserved_usd=estimate,
                    usd=estimate,
                    usage_based=False,
                    error=last_error,
                    provenance=self.provenance,
                    attempts=attempts,
                    effort=effort,
                    attempt_id=attempt_id,
                    role=role,
                    sdk_model=_litellm_model(model),
                    request_sha256=request_sha,
                    reserved_tokens_in=tokens_in,
                    reserved_tokens_out=tokens_out,
                    requested_output_tokens=requested_out,
                    billable_output_bound=tokens_out,
                    output_limit_param=limit_param,
                    settlement=state,
                )

            latency = time.perf_counter() - started
            self.dispatches += 1
            text, finish, upstream = _read_completion(response)
            usage = _extract_usage(response)
            resolved = audit_mod.classify_resolved_id(model, upstream, self.aliases)
            output_over_limit = bool(
                usage["present"] and usage["billable_output_tokens"] > tokens_out
            )
            output_over_requested = bool(
                usage["present"] and usage["billable_output_tokens"] > requested_out
            )

            # Attribution is decided *before* the result is accepted. A call
            # that cannot be attributed to the requested model, or whose usage
            # breaks the reservation contract, is settled conservatively and
            # reported as a harness fault -- never as a model result.
            harness_error: Optional[str] = None
            over_reservation = False
            cost: Optional[float] = None
            usage_based = False
            settlement: Optional[Dict[str, Any]] = None

            if resolved["status"] in ("missing", "mismatch"):
                harness_error = (
                    f"resolved_id_{resolved['status']}: requested {model!r}, "
                    f"provider returned {resolved.get('returned')!r}"
                )
                settlement = self.ledger.settle(
                    attempt_id,
                    None,
                    usage_based=False,
                    note=f"resolved id {resolved['status']}: charged full reservation",
                )
                cost = estimate
                self.spent_usd += cost
            elif not usage["present"]:
                # No usable usage block: charge the reservation, do not pretend
                # it was free, and do not invent token counts.
                settlement = self.ledger.settle(
                    attempt_id, None, usage_based=False, note=f"usage missing: {usage.get('rejected')}"
                )
                cost = estimate
                usage_based = False
                self.spent_usd += cost
            else:
                reported = info.cost_usd(
                    usage["input_tokens"],
                    usage["billable_output_tokens"],
                    usage["cached_tokens"],
                )
                slack = max(SETTLEMENT_SLACK_ABS, estimate * SETTLEMENT_SLACK_REL)
                charge = max(float(reported or 0.0), 0.0)
                if charge > estimate + slack:
                    # The reservation was not the bound it claims to be. Record
                    # the real charge (never under-report spend) and fail closed.
                    over_reservation = True
                    harness_error = (
                        f"settlement_exceeded_reservation: charged {charge:.8f} > reserved "
                        f"{estimate:.8f} for {attempt_id}"
                    )
                    settlement = self.ledger.settle(
                        attempt_id,
                        charge,
                        usage_based=True,
                        note="charged above reservation",
                    )
                    cost = charge
                    self.spent_usd += cost
                else:
                    settlement = self.ledger.settle(
                        attempt_id, charge, usage_based=True, note="usage reported"
                    )
                    cost = charge
                    usage_based = True
                    self.spent_usd += cost

            if output_over_limit and harness_error is None:
                harness_error = (
                    f"output_tokens_exceeded_billable_bound: reported "
                    f"{usage['billable_output_tokens']} > reserved output bound {tokens_out} "
                    f"for {attempt_id}"
                )
            if output_over_requested and harness_error is None:
                harness_error = (
                    f"output_cap_not_enforced: provider reported "
                    f"{usage['billable_output_tokens']} completion/reasoning tokens for a "
                    f"request that capped output at {requested_out} via {limit_param} "
                    f"(attempt {attempt_id})"
                )

            error = None if text.strip() else f"empty response (finish_reason={finish!r})"

            self._audit(
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
                attempt_number=attempt,
                role=role,
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                effort=effort,
                reserved_usd=estimate,
                reserved_tokens_in=tokens_in,
                reserved_tokens_out=tokens_out,
                requested_output_tokens=requested_out,
                output_limit_param=limit_param,
                latency_s=latency,
                finish_reason=finish,
                upstream_model=upstream,
                resolved=resolved,
                usage=usage,
                cost_usd=cost,
                settlement=settlement,
                text=text,
                error=error,
                harness_error=harness_error,
                output_over_limit=output_over_limit,
                output_over_requested=output_over_requested,
                over_reservation=over_reservation,
            )

            result = CallResult(
                dispatch_id=dispatch_id,
                model=model,
                text=text,
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                cached_tokens=usage.get("cached_tokens", 0),
                latency_s=latency,
                finish_reason=finish,
                upstream_model=upstream,
                reserved_usd=estimate,
                usd=cost,
                usage_based=usage_based,
                error=error,
                provenance=self.provenance,
                attempts=attempts,
                effort=effort,
                attempt_id=attempt_id,
                role=role,
                sdk_model=_litellm_model(model),
                usage_present=bool(usage.get("present")),
                usage_raw=usage.get("raw"),
                usage_rejected=usage.get("rejected"),
                resolved_id_status=resolved["status"],
                resolved_alias=resolved.get("alias_used"),
                request_sha256=request_sha,
                output_sha256=audit_mod.text_digest(text),
                reserved_tokens_in=tokens_in,
                reserved_tokens_out=tokens_out,
                requested_output_tokens=requested_out,
                billable_output_bound=tokens_out,
                output_limit_param=limit_param,
                reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
                billable_output_tokens=int(usage.get("billable_output_tokens") or 0),
                usage_anomalies=list(usage.get("anomalies") or []),
                settlement=settlement or {},
                over_reservation=over_reservation,
                output_over_limit=output_over_limit,
                harness_error=harness_error,
            )

            if harness_error is not None:
                self.harness_faults += 1
                # Fault precedence, most severe first. Several faults can be
                # true for one call (the observed screen breached the requested
                # cap *and* the catalog ceiling *and* the reasoning count was
                # inconsistent); the raised class names the tightest bound that
                # was broken, and the audit keeps every flag, so nothing is
                # lost by choosing one. Documented in FAULT_PRECEDENCE.
                if resolved["status"] in ("missing", "mismatch"):
                    raise UpstreamModelMismatch(
                        harness_error, attempt_id=attempt_id, kind="resolved_id", call=result
                    )
                if output_over_limit:
                    # The billable bound covers the requested limit (it is
                    # max(catalog ceiling, requested)), so a breach here is the
                    # stronger statement: the provider spent past what the
                    # ledger could reserve at all.
                    raise OutputBoundExceeded(
                        harness_error, attempt_id=attempt_id, kind="output_bound", call=result
                    )
                if over_reservation:
                    raise ReservationUndershoot(
                        harness_error, attempt_id=attempt_id, kind="reservation", call=result
                    )
                raise OutputCapNotEnforced(
                    harness_error, attempt_id=attempt_id, kind="output_cap", call=result
                )

            if error and attempt < self.max_retries:
                last_error = error
                if self.retry_delay_s:
                    time.sleep(self.retry_delay_s)
                continue
            return result

        raise RuntimeError(f"unreachable retry state for {dispatch_id}: {last_error}")

    def stats(self) -> Dict[str, Any]:
        return {
            "dispatches": self.dispatches,
            "usd": round(self.spent_usd, 8),
            "provenance": self.provenance,
            "harness_faults": self.harness_faults,
        }


def _read_completion(response: Any):
    choices = getattr(response, "choices", None) or []
    if not choices:
        return "", "", str(getattr(response, "model", "") or "")
    choice = choices[0]
    message = getattr(choice, "message", None)
    text = ""
    if message is not None:
        content = getattr(message, "content", None)
        if isinstance(content, str):
            text = content
    return text, str(getattr(choice, "finish_reason", "") or ""), str(getattr(response, "model", "") or "")


class FixtureTransport:
    """Canned responses for offline self-tests. Zero cost, provenance ``mock``.

    Deliberately *outside* the ledger: fixture traffic is not spend, and a mock
    row must never be reconcilable against an invoice. Reports gate on
    ``provenance`` so nothing produced here can be read as a model result.
    """

    def __init__(self, responses: Dict[str, Any], *, provenance: str = "mock") -> None:
        self.responses = responses
        self.provenance = provenance
        self.dispatches = 0
        self.spent_usd = 0.0
        self.seen: List[Dict[str, Any]] = []

    def complete(
        self,
        dispatch_id: str,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        temperature: float = 0.2,
        effort: Optional[str] = None,
        image_token_reserve: int = 0,
        allow_e2ee: bool = False,
        require_private: bool = False,
        month: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> CallResult:
        role = (meta or {}).get("role") or ""
        key = role or dispatch_id
        payload = self.responses.get(key)
        if payload is None:
            payload = self.responses.get(dispatch_id)
        if payload is None:
            # Fixtures are often keyed by role; accept a role appearing anywhere
            # in the dispatch path so callers need not know the exact id shape.
            for part in reversed([p for p in str(dispatch_id).split("/") if p]):
                candidate = part.split("#")[0]
                if candidate in self.responses:
                    payload = self.responses[candidate]
                    break
        self.dispatches += 1
        self.seen.append({"dispatch_id": dispatch_id, "model": model, "role": role})
        if payload is None:
            return CallResult(
                dispatch_id=dispatch_id,
                model=model,
                error=f"no fixture response for {key!r}",
                usd=0.0,
                usage_based=False,
                provenance=self.provenance,
                effort=effort,
                role=role,
            )
        if callable(payload):
            payload = payload(dispatch_id=dispatch_id, messages=messages, model=model)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return CallResult(
            dispatch_id=dispatch_id,
            model=model,
            text=text,
            input_tokens=0,
            output_tokens=0,
            usd=0.0,
            reserved_usd=0.0,
            latency_s=0.0,
            finish_reason="fixture",
            upstream_model=model,
            usage_based=False,
            provenance=self.provenance,
            effort=effort,
            role=role,
            resolved_id_status="match",
        )

    def stats(self) -> Dict[str, Any]:
        return {"dispatches": self.dispatches, "usd": 0.0, "provenance": self.provenance}
