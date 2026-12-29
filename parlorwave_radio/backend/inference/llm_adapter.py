"""The inference seam: the ParlorWave core asks a ROLE for text, not a model for a
completion.

PASS-THROUGH ONLY. This module is dependency inversion and nothing
else. It sends byte-for-byte the prompt it is given, to the same endpoint, with
the same payload fields, the same model resolution and the same timeout the DJ
writer used before it existed, and it propagates failures exactly as
dj_engine.default_llm did. Nothing a listener can hear changes.

Deliberately NOT here yet (each is its own later change, because each can change
what the listener hears):

  * prompt-profile rendering, section ordering, chat-template selection
  * explicit sampling (temperature/top_p/stop) -- today's behaviour is whatever
    the installed model's Modelfile says, and making it explicit is a separate change
  * token counting and context-window enforcement
  * the ok/error result mapping of ModelContractV1 (see below)
  * model packages, staged slots, certification

Failure semantics, verbatim from what it replaces: providers raises on
network/HTTP/JSON failure and those exceptions PROPAGATE; a missing 'response'
field degrades to '' (render_break turns empty text into a safe failed break).
The ModelContractV1 {"ok": false, "error": ...} envelope is deliberately NOT
implemented here -- returning a result object where the old code raised would
change failure semantics, which a pass-through must not do.
"""

from __future__ import annotations

import http.client
import logging
import os
import threading
import time
import urllib.error
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import providers
from inference import model_roles

logger = logging.getLogger("musicbrain")
_T = TypeVar("_T")

# --- model roles --------------------------------------------------------------
# Three distinct JOBS, not three copies of one model knob. Roles are routed,
# certified and updated independently: moving dj_writer to a new package must
# never silently change the other two. The literals live in ONE place
# (inference.model_roles); these names are re-exports for the call sites.
ROLE_DJ_WRITER = model_roles.ROLE_DJ_WRITER
ROLE_STATION_PROGRAMMER = model_roles.ROLE_STATION_PROGRAMMER
ROLE_SONG_CONTEXT_EXTRACTOR = model_roles.ROLE_SONG_CONTEXT_EXTRACTOR
ROLES = model_roles.ROLES

# dj_writer resolution, moved here VERBATIM from dj_engine: same env variables,
# same fallback to the shared station default, same 60s budget. dj_engine keeps
# DJ_LLM_MODEL / DJ_LLM_TIMEOUT_S as aliases of these, so there is exactly one
# source of truth and the long-standing env contract is untouched.
DJ_WRITER_MODEL = os.environ.get("DJ_LLM_MODEL", providers.OLLAMA_MODEL)
DJ_WRITER_TIMEOUT_S = float(os.environ.get("DJ_LLM_TIMEOUT_S", "60"))

# station_programmer and song_context_extractor are NOT resolved here yet.
# They keep their own resolution (settings key and module constant); the roles
# are named here so the registry is honest about what exists, and so a later
# change moves them one at a time rather than inventing a global model knob.


@dataclass(frozen=True)
class TextRequest:
    """A request for free text from a role.

    `prompt` is the FINAL prompt string. The adapter builds no prompt:
    Core still builds the prompt and the adapter forwards its bytes unchanged.
    """

    role: str
    prompt: str


@dataclass(frozen=True)
class TextResult:
    """Text from a role, with the identity that produced it.

    Typed rather than a bare str so ModelContractV1 can add usage, package
    identity and the ok/error envelope later without touching call sites.
    """

    text: str
    role: str
    model: str


class OllamaTextAdapter:
    """Free-text generation over the current Ollama runtime.

    One class per runtime. Core never names this class -- it asks for the
    configured adapter -- so llama.cpp or another compatible engine is a
    sibling, not a rewrite.
    """

    engine = "ollama"

    def model_for(self, role: str) -> str:
        if role == ROLE_DJ_WRITER:
            return DJ_WRITER_MODEL
        raise ValueError(f"role not served by this adapter: {role!r}")

    def timeout_for(self, role: str) -> float:
        if role == ROLE_DJ_WRITER:
            return DJ_WRITER_TIMEOUT_S
        raise ValueError(f"role not served by this adapter: {role!r}")

    def serves(self, role: str) -> bool:
        return role == ROLE_DJ_WRITER

    def endpoint(self) -> tuple[str, str]:
        """(generate url, key) for the writing model, resolved AT CALL TIME.

        Stored settings win over the environment, for the same reason the
        voice engine's do: the address was an environment variable read
        once at import, so changing it meant restarting the add-on, and
        nothing in the product could show what it was.

        The url is the GENERATE ENDPOINT, not the address as typed. This
        used to hand `providers.ollama_generate` the raw settings
        base_url, which POSTs to Ollama's root and is answered 405 -- so
        the first installation to configure its model on the screen
        instead of in the environment would have had every break fail
        over to deterministic copy. `optional_services.effective_writer`
        is the one place that completes the address.

        Resolved AT CALL TIME and cached nowhere, which is what makes a
        changed model take effect at the next break rather than at the
        next add-on restart."""
        try:
            import optional_services
            cfg = optional_services.effective_writer()
            if cfg["usable"]:
                return cfg["endpoint"], cfg["api_key"]
        except Exception:  # noqa: BLE001 - never break the writer
            pass
        return "", ""

    def model_override(self) -> str:
        """The model the owner selected, or '' to use the env contract."""
        try:
            import optional_services
            cfg = optional_services.effective_writer()
            if cfg["usable"] and cfg.get("model"):
                return str(cfg["model"])
        except Exception:  # noqa: BLE001
            pass
        return ""

    def inference(self) -> dict[str, Any]:
        """The configured writer's optional inference options and fallback
        writer (settings services.writer), resolved AT CALL TIME like
        endpoint(). Nothing configured -> all None: the request the writer
        has always sent."""
        try:
            import optional_services
            cfg = optional_services.effective_writer()
            if cfg["usable"]:
                return {k: cfg.get(k) for k in
                        ("num_ctx", "think", "keep_alive", "fallback")}
        except Exception:  # noqa: BLE001 - never break the writer
            pass
        return {"num_ctx": None, "think": None, "keep_alive": None,
                "fallback": None}

    def generate_text(self, request: TextRequest) -> TextResult:
        """The prompt's bytes, to the runtime, and back.

        No `format`, no `raw`, no sampling options: the payload is the three
        fields the DJ writer has always sent plus ONE runtime option, the
        writer's context window (WRITER_NUM_CTX, or the configured
        num_ctx), plus the configured `think` / `keep_alive` when set. One
        transport failure may be retried once on the configured fallback
        writer (call_writer). A missing 'response' degrades to ''; every
        other failure propagates.
        """

        def send(t: WriterTarget, timeout: float) -> dict[str, Any]:
            return providers.ollama_generate(
                request.prompt, t.model, timeout=timeout,
                url=t.url, api_key=t.api_key,
                options=t.options(WRITER_OPTIONS), **t.fields())

        data, used = call_writer(send, timeout=self.timeout_for(request.role),
                                 path=PATH_FREE_TEXT, adapter=self,
                                 role=request.role)
        return TextResult(text=str(data.get("response") or "").strip(),
                          role=request.role, model=used.model)

    def warm(self, role: str) -> bool:
        """Best-effort warm-on-intent. Never raises: a cold model is slower,
        not broken.

        Loads the model the writer will call, where it will call it -- the
        configured endpoint, model and key, with the same context window and
        the configured keep_alive (else "10m", as always). Never the
        fallback: a warm is not a writing request."""
        try:
            primary, _fallback = writer_targets(self, role)
            providers.ollama_warm(
                primary.model, timeout=self.timeout_for(role),
                options=primary.options(WRITER_OPTIONS),
                **({"keep_alive": primary.keep_alive}
                   if primary.keep_alive is not None else {}),
                **({"url": primary.url} if primary.url else {}),
                **({"api_key": primary.api_key} if primary.api_key else {}))
            return True
        except Exception:  # noqa: BLE001 - warming is never load-bearing
            return False


#: The DJ writer's context window, the same on every call that reaches the
#: writer model: the Smart planner and story preparation send
#: smart_dj.PLANNER_NUM_CTX, and a call with any other window -- or none,
#: which Ollama 0.40 loads at the model's full 131072 -- makes the runtime
#: reload the model (seconds of load_duration on a free-text call after
#: planner calls, and the next planner call reloads back). The free-text
#: prompts fit with the planner's own margin (twice the
#: prompt plus the answer; test_llm_adapter.WriterWindowTests).
WRITER_NUM_CTX = 6144
WRITER_OPTIONS = {"num_ctx": WRITER_NUM_CTX}



# --- the writer's targets and its fallback -----------------------------------

@dataclass(frozen=True)
class WriterTarget:
    """One writer a request can be sent to: the configured primary, or the
    configured fallback. `num_ctx` / `think` / `keep_alive` None = not
    configured = the request exactly as it was before they existed."""

    label: str                      # TARGET_PRIMARY / TARGET_FALLBACK
    model: str
    url: str | None = None          # the GENERATE endpoint; None = OLLAMA_URL
    api_key: str | None = None
    num_ctx: int | None = None
    think: bool | None = None
    keep_alive: str | int | None = None

    def options(self, base: dict[str, Any]) -> dict[str, Any]:
        """`base` (the caller's own runtime options) with the configured
        context window in place of the caller's: ONE window for every call
        that reaches this model, so it is never reloaded between them."""
        out = dict(base)
        if self.num_ctx is not None:
            out["num_ctx"] = int(self.num_ctx)
        return out

    def fields(self) -> dict[str, Any]:
        """The top-level request fields this target states, as keyword
        arguments for providers.ollama_generate[_background]; empty when
        none is configured, so the call is exactly the old call."""
        out: dict[str, Any] = {}
        if self.think is not None:
            out["think"] = bool(self.think)
        if self.keep_alive is not None:
            out["keep_alive"] = self.keep_alive
        return out


TARGET_PRIMARY = "primary"
TARGET_FALLBACK = "fallback"

#: Which writer path a request came from (telemetry only).
PATH_FREE_TEXT = "free_text"
PATH_PLANNER = "planner"
PATH_P2 = "p2"
PATH_STORY = "story"

#: Telemetry reasons (bounded vocabulary, never prose).
REASON_FALLBACK_USED = "writer_fallback_used"
REASON_FALLBACK_SKIPPED = "writer_fallback_skipped"

#: THE TIME BUDGET. A writer request has ONE timeout -- the configured
#: writer timeout, already shortened by the caller to what is left before
#: the boundary (smart_dj.call_model / call_model_p2 `timeout_s`, story
#: preparation's max_s). The fallback never extends it: with a fallback
#: configured the primary gets the budget less a reserve, and the fallback
#: gets whatever is then left. A refused connection fails at once and
#: leaves the fallback nearly all of it; a primary that times out leaves it
#: the reserve. No fallback configured: the primary gets the whole budget,
#: as always.
FALLBACK_RESERVE_S = 20.0
FALLBACK_RESERVE_SHARE = 1 / 3
#: Less than this left after the primary failed: the fallback is not tried
#: (a request that cannot finish is not worth starting) and the primary's
#: failure stands.
FALLBACK_MIN_S = 2.0


def writer_targets(adapter: Any = None, role: str = model_roles.ROLE_DJ_WRITER
                   ) -> tuple[WriterTarget, WriterTarget | None]:
    """(primary, fallback-or-None) for one writer request, resolved at call
    time. An adapter without `inference` (a test double) has no options and
    no fallback: exactly the request it always made."""
    adapter = adapter or default_adapter()
    model = adapter.model_override() or adapter.model_for(role)
    url, key = adapter.endpoint()
    inf_fn = getattr(adapter, "inference", None)
    inf = (inf_fn() if callable(inf_fn) else None) or {}
    primary = WriterTarget(TARGET_PRIMARY, model, url or None, key or None,
                           inf.get("num_ctx"), inf.get("think"),
                           inf.get("keep_alive"))
    fb = inf.get("fallback")
    fallback = None
    if isinstance(fb, dict) and fb.get("endpoint") and fb.get("model"):
        fallback = WriterTarget(TARGET_FALLBACK, str(fb["model"]),
                                str(fb["endpoint"]), fb.get("api_key") or None,
                                fb.get("num_ctx"), fb.get("think"),
                                fb.get("keep_alive"))
    return primary, fallback


def transport_failure(exc: BaseException) -> bool:
    """Did the request fail to REACH a working model -- the only failures a
    fallback writer is for? Connection refused / reset / unreachable, DNS,
    a timeout, a 5xx, a 404 (Ollama: model not found), a dropped or garbled
    HTTP exchange. NOT: an answer the station refused (that is not an
    exception here at all), a 4xx other than 404 (a request or credential
    the fallback would not fix), a cancelled background generation (live
    demand, not a failure), or an unconfigured writer."""
    if isinstance(exc, providers.GenerationCancelled):
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 404 or exc.code >= 500
    return isinstance(exc, (urllib.error.URLError, OSError,
                            http.client.HTTPException))


def _error_name(exc: BaseException) -> str:
    name = type(exc).__name__
    if isinstance(exc, urllib.error.HTTPError):
        return f"{name}:{exc.code}"
    return name


# Telemetry. The process-wide record (health) and a per-thread note the
# caller that made the request collects (take_route_notes): the planner
# stage files it on its decision (forensics), render_break on the break's
# writer note. Bounded; no prompt, no model text, no address, no key.
_lock = threading.Lock()
_stats: dict[str, Any] = {"used": 0, "failed": 0, "skipped": 0, "last": None}
_events: deque = deque(maxlen=20)
_local = threading.local()


def _record(rec: dict[str, Any]) -> None:
    from datetime import datetime, timezone
    rec = {**rec, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with _lock:
        if rec["reason"] == REASON_FALLBACK_SKIPPED:
            _stats["skipped"] += 1
        elif rec.get("fallback_ok"):
            _stats["used"] += 1
        else:
            _stats["failed"] += 1
        _stats["last"] = rec
        _events.append(rec)
    notes = getattr(_local, "notes", None)
    if notes is None:
        notes = _local.notes = []
    notes.append(rec)
    del notes[:-4]


def take_route_notes() -> list[dict[str, Any]]:
    """This thread's fallback records since the last take, and clear them."""
    notes = list(getattr(_local, "notes", None) or [])
    _local.notes = []
    return notes


def fallback_state() -> dict[str, Any]:
    """For health: how often the fallback writer has answered for the
    primary since start, and the latest record."""
    with _lock:
        return {"used": _stats["used"], "failed": _stats["failed"],
                "skipped": _stats["skipped"],
                "last": dict(_stats["last"]) if _stats["last"] else None}


def call_writer(send: Callable[[WriterTarget, float], _T], *, timeout: float,
                path: str, adapter: Any = None,
                role: str = model_roles.ROLE_DJ_WRITER,
                clock: Callable[[], float] = time.monotonic
                ) -> tuple[_T, WriterTarget]:
    """ONE writer request, retried ONCE on the fallback writer when the
    primary fails at the transport level (transport_failure). Returns
    (send's answer, the target that gave it).

    No fallback configured: `send(primary, timeout)`, exactly the call it
    always was, failures propagating unchanged. Never a loop, never a health
    checker: each request tries the primary first. The fallback's own
    failure propagates (chained from the primary's), so the caller
    classifies it exactly as before (timeout / provider error). An answer
    the station refuses is the caller's business and never reaches here as
    a failure."""
    primary, fallback = writer_targets(adapter, role)
    if fallback is None:
        return send(primary, timeout), primary
    reserve = min(FALLBACK_RESERVE_S, float(timeout) * FALLBACK_RESERVE_SHARE)
    t0 = clock()
    try:
        return send(primary, max(1.0, float(timeout) - reserve)), primary
    except Exception as exc:
        if not transport_failure(exc):
            raise
        left = float(timeout) - (clock() - t0)
        rec = {"path": path, "primary_error": _error_name(exc),
               "fallback_model": fallback.model}
        if left < FALLBACK_MIN_S:
            _record({**rec, "reason": REASON_FALLBACK_SKIPPED,
                     "why": "no_time"})
            logger.warning("writer primary failed (%s); no time left for the "
                           "fallback writer (%s)", rec["primary_error"], path)
            raise
        try:
            out = send(fallback, left)
        except Exception as exc2:
            _record({**rec, "reason": REASON_FALLBACK_USED, "fallback_ok": False,
                     "fallback_error": _error_name(exc2)})
            logger.warning("writer primary failed (%s); the fallback writer "
                           "failed too (%s) (%s)", rec["primary_error"],
                           _error_name(exc2), path)
            raise exc2 from exc
        _record({**rec, "reason": REASON_FALLBACK_USED, "fallback_ok": True})
        logger.warning("writer primary failed (%s); the fallback writer "
                       "answered (%s)", rec["primary_error"], path)
        return out, fallback


_DEFAULT = OllamaTextAdapter()


def default_adapter() -> OllamaTextAdapter:
    """The configured adapter. A module-level function (not a bare constant)
    so a later change can select per role from a model package without any call
    site changing."""
    return _DEFAULT


def generate_text(role: str, prompt: str) -> str:
    """Convenience for the one thing Core does today: text from a role."""
    return default_adapter().generate_text(
        TextRequest(role=role, prompt=prompt)).text
