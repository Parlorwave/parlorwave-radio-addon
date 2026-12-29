"""Player identity across Music Assistant upgrades (MA 2.11 preparation).

What ParlorWave stores about a speaker is MA's player id (which is also the
queue id): the DJ outputs and the default request output in settings, station
rows, announcement speakers, calendar entries, mix programs, Announce Now
records. None of that should have to be recreated because MA changed how it
names a speaker.

What MA 2.11 actually does (read from the 2.11.0rc3 source,
controllers/config/player_split.py and controllers/players/merging.py):

* The upgrade KEEPS the id of every player that has a queue. A native
  player (Chromecast, a Cast group, a sync group, an HA player) keeps its id;
  a 2.10 "universal player" wrapper (`up...`) becomes an ordinary player
  under the SAME id. Only the 2.10 protocol players (AirPlay / DLNA / Cast
  endpoints that sat under a wrapper or a native player) stop being players:
  they become protocol records of their player. They never had a queue in
  2.10, so no DJ output, station or calendar entry can name one.
* After the upgrade a player id can still move: MA merges two players that
  turn out to be one device (by itself only for a younger, unused duplicate;
  by hand through `players/merge`). The player that goes answers from then on
  as a `legacy_ids` entry of the one that stays. MA resolves those ids in its
  own commands and queue reads, but a ParlorWave comparison such as "is this
  queue a DJ output?" would no longer match.

So this module is a small read-time alias layer at the one door every MA call
goes through (ma_queue._api), never a rewrite of any store:

* It keeps a short ledger of the player ids MA has listed
  (`player_identity.json` in the station's data folder).
* When an id from the ledger is no longer listed, and exactly ONE current
  player names it -- in its `legacy_ids` (MA's own word for "this player
  used to be called that") or as one of its `output_protocols` ids -- the old
  id becomes an alias of that player. Two or more candidates: no guess, a
  health warning. Names are never used.
* Outbound, an aliased id in a command's arguments is sent as the current
  id. Inbound, when the current player is new to ParlorWave (it was never
  listed before) and exactly one old id maps to it, MA's reads show it under
  the old id, so every comparison and every stored record keeps working.
* When the current player was ALREADY known (MA listed it before the merge),
  reads keep its own id. Comparisons of stored ids with MA's ids then go
  through listed_outputs() / listed_id() (PI-1), and health names the merge
  (output_merged) instead of staying silent.
* An alias is only in force while its old id is NOT listed and its player IS:
  rolling MA back to 2.10 (the old ids listed again) switches every alias off
  by itself, and deleting the ledger file forgets them.

On MA 2.10 nothing changes: every listed id is present, no alias forms, and
both directions return what they were given.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("musicbrain")

FILE_NAME = "player_identity.json"
SCHEMA = 1
MAX_SEEN = 500

#: MA reads whose answers carry player / queue ids that ParlorWave compares.
READ_COMMANDS = frozenset({
    "players/all", "players/get", "player_queues/all", "player_queues/get",
    "player_queues/get_active_queue",
})
#: Single-id fields of a player or queue object.
ID_FIELDS = ("player_id", "queue_id", "synced_to", "active_group",
             "active_source")
#: Id-list fields of a player object.
LIST_FIELDS = ("group_childs", "group_members", "static_group_members",
               "can_group_with")
#: Argument names of MA commands that carry one player or queue id.
ARG_FIELDS = ("player_id", "queue_id", "target_player", "source_queue_id",
              "target_queue_id")
#: Argument names of MA commands that carry a list of player ids.
ARG_LIST_FIELDS = ("player_ids", "child_player_ids", "members",
                   "player_ids_to_add", "player_ids_to_remove")

VIA_LEGACY = "legacy_ids"
VIA_PROTOCOL = "output_protocol"

_LOCK = threading.RLock()
_STATE: dict[str, Any] | None = None
#: The ids MA listed in its latest players/all; None until one was read.
_CURRENT: set[str] | None = None


# --- ledger -------------------------------------------------------------------

def _path() -> Path:
    import paths
    return Path(paths.BASE_DIR) / FILE_NAME


def _empty() -> dict[str, Any]:
    return {"schema": SCHEMA, "seen": [], "aliases": {}, "ambiguous": {}}


def _load() -> dict[str, Any]:
    global _STATE
    if _STATE is None:
        state = _empty()
        try:
            raw = json.loads(_path().read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("schema") == SCHEMA:
                state["seen"] = [str(s) for s in raw.get("seen") or []
                                 if isinstance(s, str)]
                state["aliases"] = {
                    str(k): v for k, v in (raw.get("aliases") or {}).items()
                    if isinstance(v, dict) and isinstance(v.get("current"), str)}
                state["ambiguous"] = {
                    str(k): [str(c) for c in v]
                    for k, v in (raw.get("ambiguous") or {}).items()
                    if isinstance(v, list)}
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001 - an unreadable ledger starts empty
            logger.warning("player_identity ledger unreadable; starting empty",
                           exc_info=True)
        _STATE = state
    return _STATE


def _save(state: dict[str, Any]) -> None:
    try:
        path = _path()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - the ledger is a help, never a blocker
        logger.warning("player_identity ledger not saved", exc_info=True)


def reset() -> None:
    """Forget the in-memory state (tests; the file is left alone)."""
    global _STATE, _CURRENT
    with _LOCK:
        _STATE = None
        _CURRENT = None


# --- learning -------------------------------------------------------------------

def _links(players: list[dict[str, Any]]) -> dict[str, set[tuple[str, str]]]:
    """old id -> {(current player id, via)} from MA's own linkage fields."""
    links: dict[str, set[tuple[str, str]]] = {}
    for p in players:
        pid = str(p["player_id"])
        for lid in p.get("legacy_ids") or []:
            if isinstance(lid, str) and lid and lid != pid:
                links.setdefault(lid, set()).add((pid, VIA_LEGACY))
        for out in p.get("output_protocols") or []:
            oid = out.get("output_protocol_id") if isinstance(out, dict) else None
            if isinstance(oid, str) and oid and oid not in ("native", pid):
                links.setdefault(oid, set()).add((pid, VIA_PROTOCOL))
    return links


def observe(players: Any) -> None:
    """Learn from one raw players/all answer. Never raises."""
    global _CURRENT
    try:
        if not isinstance(players, list):
            return
        rows = [p for p in players if isinstance(p, dict) and p.get("player_id")]
        current = {str(p["player_id"]) for p in rows}
        with _LOCK:
            state = _load()
            seen: list[str] = state["seen"]
            seen_set = set(seen)
            aliases: dict[str, dict[str, Any]] = state["aliases"]
            ambiguous: dict[str, list[str]] = state["ambiguous"]
            changed = False
            links = _links(rows)
            gone = [x for x in seen if x not in current]
            # which current players more than one vanished id points at
            fan_in: dict[str, int] = {}
            for x in gone:
                owners = {pid for pid, _ in links.get(x, ())}
                if len(owners) == 1:
                    (owner,) = owners
                    fan_in[owner] = fan_in.get(owner, 0) + 1
            for x in gone:
                owners = sorted({pid for pid, _ in links.get(x, ())})
                if len(owners) == 1:
                    owner = owners[0]
                    via = sorted(v for pid, v in links[x] if pid == owner)[0]
                    reverse = owner not in seen_set and fan_in.get(owner) == 1
                    old = aliases.get(x)
                    if (not old or old.get("current") != owner
                            or old.get("via") != via):
                        aliases[x] = {"current": owner, "via": via,
                                      "reverse": reverse,
                                      "learned_at": int(time.time())}
                        logger.info("player_identity_alias old=%s current=%s "
                                    "via=%s reverse=%s", x, owner, via,
                                    reverse)
                        changed = True
                    if x in ambiguous:
                        del ambiguous[x]
                        changed = True
                elif len(owners) > 1:
                    if ambiguous.get(x) != owners:
                        ambiguous[x] = owners
                        logger.warning("player_identity_ambiguous old=%s "
                                       "candidates=%s", x, ",".join(owners))
                        changed = True
            # two vanished ids showing as one new player cannot both be it
            targets: dict[str, int] = {}
            for x, a in aliases.items():
                if a.get("reverse") and x not in current:
                    targets[a["current"]] = targets.get(a["current"], 0) + 1
            for x, a in aliases.items():
                if a.get("reverse") and targets.get(a["current"], 0) > 1:
                    a["reverse"] = False
                    changed = True
            # a player shown under its old id is not a player of its own
            shown_as_old = {a["current"] for x, a in aliases.items()
                            if a.get("reverse") and x not in current}
            for pid in (str(p["player_id"]) for p in rows):
                if pid not in seen_set and pid not in shown_as_old:
                    seen.append(pid)
                    seen_set.add(pid)
                    changed = True
            if len(seen) > MAX_SEEN:
                # drop the oldest ids that are neither listed nor aliased
                keep = current | set(aliases)
                excess = len(seen) - MAX_SEEN
                trimmed: list[str] = []
                for s in seen:
                    if excess > 0 and s not in keep:
                        excess -= 1
                        continue
                    trimmed.append(s)
                state["seen"] = trimmed
                changed = True
            _CURRENT = current
            if changed:
                _save(state)
    except Exception:  # noqa: BLE001 - learning never breaks an MA read
        logger.warning("player_identity observe failed", exc_info=True)


# --- in force -------------------------------------------------------------------

def _in_force(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The aliases that apply right now: old id unlisted, its player listed."""
    if _CURRENT is None:
        return {}
    return {x: a for x, a in state["aliases"].items()
            if x not in _CURRENT and a.get("current") in _CURRENT}


def current_id(stored_id: str) -> str:
    """The id MA knows a stored player id under now (itself when unchanged)."""
    with _LOCK:
        a = _in_force(_load()).get(stored_id)
    return a["current"] if a else stored_id


def listed_id(stored_id: Any) -> Any:
    """The id ParlorWave's own MA reads show a stored player under now.

    PI-1 (Lab, 2026-12-07): when a stored speaker P is merged into a player A
    that MA listed BEFORE, the alias P -> A forms but MA's reads keep showing
    A as A (no reverse rewrite: A is a player of its own). Every comparison
    of a stored id with an id from MA ("is this queue a DJ output?") must
    then use A. When the alias shows A as P (A was new to ParlorWave), the
    reads already say P, so the stored id stays as it is. Fails open."""
    try:
        if not isinstance(stored_id, str) or not stored_id:
            return stored_id
        with _LOCK:
            a = _in_force(_load()).get(stored_id)
        if a and not a.get("reverse"):
            return a["current"]
        return stored_id
    except Exception:  # noqa: BLE001 - a comparison falls back to the raw id
        return stored_id


def listed_outputs(outputs: Any) -> Any:
    """A COPY of a dj.outputs block whose ids are the ones MA's reads show
    (listed_id), for comparisons only: never write it back to settings.
    Duplicates that a merge creates are dropped, order kept."""
    try:
        if not isinstance(outputs, dict):
            return outputs
        with _LOCK:
            if not any(not a.get("reverse")
                       for a in _in_force(_load()).values()):
                return outputs
        out = dict(outputs)
        enabled = outputs.get("enabled")
        if isinstance(enabled, list):
            mapped: list[Any] = []
            for o in enabled:
                m = listed_id(o)
                if m not in mapped:
                    mapped.append(m)
            out["enabled"] = mapped
        sel = outputs.get("default_request_output")
        if isinstance(sel, str) and sel.strip():
            out["default_request_output"] = listed_id(sel.strip())
        return out
    except Exception:  # noqa: BLE001
        return outputs


def outbound(command: str, args: dict[str, Any] | None) -> dict[str, Any] | None:
    """A command's arguments with every aliased id sent as the current id."""
    try:
        if not args:
            return args
        with _LOCK:
            force = _in_force(_load())
        if not force:
            return args
        fwd = {x: a["current"] for x, a in force.items()}
        out = dict(args)
        for key in ARG_FIELDS:
            v = out.get(key)
            if isinstance(v, str) and v in fwd:
                out[key] = fwd[v]
        for key in ARG_LIST_FIELDS:
            v = out.get(key)
            if isinstance(v, list):
                out[key] = [fwd.get(i, i) if isinstance(i, str) else i for i in v]
        return out
    except Exception:  # noqa: BLE001 - fail open: the call goes as asked
        return args


def _rewrite(obj: dict[str, Any], back: dict[str, str]) -> dict[str, Any]:
    out = dict(obj)
    for key in ID_FIELDS:
        v = out.get(key)
        if isinstance(v, str) and v in back:
            out[key] = back[v]
    for key in LIST_FIELDS:
        v = out.get(key)
        if isinstance(v, list):
            out[key] = [back.get(i, i) if isinstance(i, str) else i for i in v]
    if out.get("player_id") != obj.get("player_id") or \
            out.get("queue_id") != obj.get("queue_id"):
        out["ma_player_id"] = obj.get("player_id") or obj.get("queue_id")
    return out


def inbound(command: str, result: Any) -> Any:
    """An MA read as ParlorWave's stores know it. Learns from players/all."""
    try:
        if command == "players/all":
            observe(result)
        if command not in READ_COMMANDS:
            return result
        with _LOCK:
            force = _in_force(_load())
        back = {a["current"]: x for x, a in force.items() if a.get("reverse")}
        if not back:
            return result
        if isinstance(result, list):
            return [_rewrite(r, back) if isinstance(r, dict) else r
                    for r in result]
        if isinstance(result, dict):
            return _rewrite(result, back)
        return result
    except Exception:  # noqa: BLE001 - fail open: MA's answer as it came
        return result


# --- reporting ------------------------------------------------------------------

def status() -> dict[str, Any]:
    with _LOCK:
        state = _load()
        force = _in_force(state)
        return {"listed": None if _CURRENT is None else len(_CURRENT),
                "seen": len(state["seen"]),
                "aliases_in_force": {x: {"current": a["current"], "via": a["via"],
                                         "shown_as_old": bool(a.get("reverse"))}
                                     for x, a in force.items()},
                "ambiguous": dict(state["ambiguous"])}


def problems(referenced: list[str] | None = None) -> list[dict[str, Any]]:
    """Health findings: an old id MA now links to several players, and a
    stored speaker MA no longer lists under any id. Nothing before MA was
    read once."""
    import config as _config
    out: list[dict[str, Any]] = []
    with _LOCK:
        state = _load()
        if _CURRENT is None:
            return out
        force = _in_force(state)
        for x, owners in sorted(state["ambiguous"].items()):
            if x in _CURRENT or x in force:
                continue
            out.append(_config.problem(
                "player_identity_ambiguous", _config.SEVERITY_WARNING,
                "outputs",
                f"Music Assistant no longer lists speaker {x}, and "
                f"{len(owners)} of its players claim it ({', '.join(owners)}); "
                "ParlorWave will not guess which one it is",
                "check the speaker in Music Assistant (Settings > Players), "
                "then re-select it in ParlorWave if it is still wanted"))
        for ref in sorted({r for r in (referenced or []) if r}):
            a = force.get(ref)
            if a and not a.get("reverse") and a.get("via") == VIA_LEGACY:
                # PI-1: followed, but not silently -- the Owner should
                # re-select the speaker under the name MA uses now.
                out.append(_config.problem(
                    "output_merged", _config.SEVERITY_WARNING, "outputs",
                    f"Music Assistant merged speaker {ref} into {a['current']}; "
                    f"ParlorWave follows {a['current']} in its place",
                    f"re-select {a['current']} in ParlorWave's outputs to make "
                    "this permanent"))
                continue
            if ref in _CURRENT or ref in force or ref in state["ambiguous"]:
                continue
            out.append(_config.problem(
                "output_not_listed", _config.SEVERITY_WARNING, "outputs",
                f"the DJ-enabled output {ref} is not listed by Music Assistant "
                "under that id or any id it links to it",
                "check the speaker in Music Assistant; re-select it in "
                "ParlorWave if it was replaced"))
    return out
