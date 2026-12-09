#! /usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Combat dispatch for the ikabot empire loop, split out of espionage_manager:
- manual attack queue (shared_queue "attack" in SQLite, fed by the Flask UI)
- player pillage (sendArmyPlunderSea), naval attack (sendFleetOnBlockade) and
  own-city stationing (deployArmy/deployFleet)
- shared targeting helpers (origin picking, travel estimate, fleet classification)
  used by farm_manager
Spy missions, recalls and report parsing live in espionage_manager.
"""

import json
import math
import os
import random
import time
import unicodedata

from empire_utils import LOGS_DIR, lm, lm_int, logger, save_capture
from empire_utils import atomic_write_json

OWN_CITIES_PATH = os.path.join(LOGS_DIR, "own_cities.json")

ATTACK_QUEUE = "attack"

# _dispatch_attack outcome when the attack can't go out yet (no free ships) — not a
# failure, so the queue reschedules it instead of counting a retry.
_DEFER = "defer"


def _attack_queue_items():
    try:
        from db_manager import queue_items
        return queue_items(ATTACK_QUEUE)
    except Exception:
        logger.error(lm("attack_queue_read_failed"), exc_info=True)
        return []


def has_pending_attacks():
    return bool(_attack_queue_items())


def _wave_state(item, queued_ids):
    """How an army wave stands with the blockade it depends on (P13.2):
      None      — not part of a blockade wave, or its fleet has already been sent
      "waiting" — the fleet item is still in the queue (not sent yet / being retried)
      "orphan"  — the fleet item is gone without ever being sent (failed and dropped)."""
    fleet_id = item.get("waitsForFleet")
    if not fleet_id:
        return None
    return "waiting" if fleet_id in queued_ids else "orphan"


def has_due_attacks():
    """True only if at least one pending attack has something to do now: its dispatchAfter
    has come and it is not held back by its blockade (an orphaned wave IS due — it has to be
    cancelled). smart_sleep must use this (not has_pending_attacks) — otherwise an item that
    cannot be handled yet makes the wait loop spin without sleeping."""
    try:
        now = int(time.time())
        items = _attack_queue_items()
        ids = {it.get("id") for it in items}
        for it in items:
            state = _wave_state(it, ids)
            if state == "orphan":
                return True
            if state is None and int(it.get("dispatchAfter", 0)) <= now:
                return True
        return False
    except Exception:
        return False




def _parse_journey_times(form_raw):
    """Parse real travel times out of a blockade/plunder form response (F4.b).

    The form's JS exposes `new missionController(freeTrans, capacity, transportJourneyTime, …)`
    and, per unit, `…sliders["slider_<id>"] … s.unitJourneyTime = <secs>`. All values are
    one-way seconds. Returns (transport_journey_secs|None, {unit_id: journey_secs}).
    Robust to the AJAX escaping (\\" and \\n) since it keys off digits, not quotes."""
    import re
    transport = None
    # The CALL — `new missionController(266, 620, 6692, …)` — not the definition that precedes
    # it on the page, `function missionController(freeTrans, transporterCapacity, …)`: the old
    # pattern matched the definition and took unrelated digits from further down the script
    # (seen on the real form: 0, so the callers fell back to the unit times by luck).
    ws = r'(?:\\n|\\r|\\t|\s)*'
    m = re.search(r'missionController\(' + ws + r'\d+' + ws + ',' + ws + r'\d+' + ws + ','
                  + ws + r'(\d+)', form_raw)
    if m:
        transport = int(m.group(1))
    units = {}
    for blk in re.split(r'create_slider', form_raw)[1:]:
        sid = re.search(r'slider_(\d+)', blk)
        jt  = re.search(r'unitJourneyTime\s*=\s*(\d+)', blk)
        if sid and jt:
            units[sid.group(1)] = int(jt.group(1))
    return transport, units


def _fetch_form_raw(session, ikabot_config, view, origin_id, target_id):
    """POST a mission form (plunder/blockade) and return the raw response, or '' on error."""
    try:
        raw = session.post(params={
            "view":              view,
            "isMission":         "1",
            "destinationCityId": str(target_id),
            "backgroundView":    "city",
            "currentCityId":     str(origin_id),
            "actionRequest":     ikabot_config.actionRequest,
            "ajax":              1,
        })
        time.sleep(random.randint(2, 5))
        return raw or ""
    except Exception as e:
        logger.warning(lm("attack_form_fetch_failed", view=view, error=e))
        return ""


def fetch_fleet_journey(session, ikabot_config, origin_id, target_id, fleet_unit_ids=None):
    """Real one-way travel time (secs) of a blockade fleet from origin to target, read from
    the blockade form. With fleet_unit_ids, returns the max journey among those ships (the
    slowest one sets the pace); else the max over all ships. None if it can't be read."""
    _t, units = _parse_journey_times(_fetch_form_raw(session, ikabot_config, "blockade", origin_id, target_id))
    if not units:
        return None
    ids = [str(u[1:] if str(u).startswith("s") else u) for u in (fleet_unit_ids or [])]
    relevant = [units[i] for i in ids if i in units] or list(units.values())
    return max(relevant) if relevant else None


def fetch_troop_journey(session, ikabot_config, origin_id, target_id):
    """Real one-way travel time (secs) of a sea pillage (troops on trade ships) from origin
    to target, read from the plunder form's transportJourneyTime. None if unreadable."""
    transport, units = _parse_journey_times(_fetch_form_raw(session, ikabot_config, "plunder", origin_id, target_id))
    # The slowest thing on board sets the pace: never shorter than the slowest unit.
    times = ([transport] if transport else []) + list(units.values())
    return max(times) if times else None


def _fetch_plunder_form(session, ikabot_config, origin_id, target_id):
    """Fetch the plunder (pillage) form for a player city.

    Returns (upkeep, function):
      upkeep   — {unit_id: upkeep_str} using the IDs the game expects ('303', not 's303')
      function — the real POST function name the game's own form carries. This is
                 self-discovered (same approach as the blockade form) because it is NOT
                 constant: a target on a DIFFERENT island → 'sendArmyPlunderSea' (troops
                 cross the water on transport ships), a target on the SAME island →
                 'sendArmyPlunderLand' (troops march overland). Sending the sea function
                 to a same-island target is accepted by the game but the army just makes a
                 pointless round trip and pillages nothing — so we must send whatever the
                 form declares. None if the form can't be read (caller falls back)."""
    import re
    try:
        raw = session.post(params={
            "view":              "plunder",
            "isMission":         "1",
            "destinationCityId": str(target_id),
            "backgroundView":    "city",
            "currentCityId":     str(origin_id),
            "actionRequest":     ikabot_config.actionRequest,
            "ajax":              1,
        })
        time.sleep(random.randint(2, 5))
        save_capture("plunder_form.json", raw)
        upkeep = {}
        for m in re.finditer(r'name=\\"cargo_army_([^\\]+)_upkeep\\"[^>]*value=\\"([^\\"]*)\\"', raw):
            upkeep[m.group(1)] = m.group(2)
        fn_m = re.search(r'name=\\"function\\"[^>]*value=\\"(\w+)\\"', raw)
        function = fn_m.group(1) if fn_m else None
        logger.info(lm("attack_plunder_form", n=len(upkeep), function=function))
        return upkeep, function
    except Exception as e:
        logger.warning(lm("attack_plunder_form_failed", error=e))
        return {}, None


def _fetch_deployment_upkeep(session, ikabot_config, origin_id, target_id, deployment, cargo_prefix):
    """Fetch the deployment form to get unit upkeep values required by the game.
    Returns dict of {unit_id: upkeep_str} for all unit types present in the form."""
    import re
    try:
        raw = session.post(params={
            "view":             "deployment",
            "deploymentType":   deployment,
            "destinationCityId": str(target_id),
            "backgroundView":   "city",
            "currentCityId":    str(origin_id),
            "actionRequest":    ikabot_config.actionRequest,
            "ajax":             1,
        })
        time.sleep(random.randint(2, 5))
        # The response is a raw JSON string; HTML quotes are escaped as \"
        upkeep = {}
        for m in re.finditer(
            r'name=\\"' + re.escape(cargo_prefix) + r'_([^\\]+)_upkeep\\"[^>]*value=\\"([^\\"]*)\\"',
            raw
        ):
            upkeep[m.group(1)] = m.group(2)
        logger.info(lm("attack_deployment_form", n=len(upkeep)))
        return upkeep
    except Exception:
        logger.warning(lm("attack_deployment_form_failed"), exc_info=True)
        return {}


def _change_to_origin_city(session, ikabot_config, origin_id):
    """Switch session context to the origin city before any dispatch — without this
    the game responds with activeTab:"" and the dispatch fails."""
    try:
        session.post(params={
            "action":         "header",
            "function":       "changeCurrentCity",
            "actionRequest":  ikabot_config.actionRequest,
            "oldView":        "city",
            "cityId":         str(origin_id),
            "backgroundView": "city",
            "currentCityId":  str(origin_id),
            "ajax":           "1",
        })
        time.sleep(random.randint(3, 7))
    except Exception:
        pass


# Last rejection text from the game — read by _log_attack_attempt right after a dispatch
_last_feedback_text = ""

# Transport ships actually put in the last dispatch's POST (after capping to the free ships),
# or None when the sender didn't set it — read by _log_attack_attempt so the history records
# what was sent, not what the item asked for (a raid sized for 386 ships that left with 308
# was logged as 386).
_last_sent_transporters = None


def _parse_attack_feedback(resp, function, ikabot_config):
    """Parse an attack POST response: refresh CSRF token, return True on type=10.
    Logs the game's feedback text on rejection for diagnosability."""
    global _last_feedback_text
    resp_data = json.loads(resp, strict=False)

    for entry in resp_data:
        if isinstance(entry, list) and entry[0] == "provideFeedback":
            fb_list = entry[1] if isinstance(entry[1], list) else [entry[1]]
            types = [fb.get("type") if isinstance(fb, dict) else fb for fb in fb_list]
            if 10 in types:
                _last_feedback_text = ""
                return True
            texts = [fb.get("text", "") for fb in fb_list if isinstance(fb, dict)]
            _last_feedback_text = " | ".join(t for t in texts if t) or f"types={types}"
            logger.warning(lm("attack_refused", function=function, types=types,
                              feedback=_last_feedback_text))
            save_capture("attack_rejected.json", resp)
            return False
    _last_feedback_text = "sem provideFeedback na resposta"
    logger.warning(lm("attack_no_feedback", function=function, raw=str(resp)[:400]))
    return False


def _log_attack_attempt(item, ok, source=None):
    """Persist one dispatch attempt in the attack_log table (F1 — attack history)."""
    if source is None:
        # The item says who queued it ("farm" / "manual"). Items queued before that field
        # existed fall back to the wine-reserve flag, which only the farm sets (P11.10).
        source = item.get("source")
        if source not in ("farm", "manual"):
            source = "farm" if item.get("respectWineReserve") else "manual"
    try:
        from db_manager import log_attack
        log_attack({
            "originCity":   item.get("originCityName") or str(item.get("originCityId", "")),
            "targetCity":   item.get("targetCityName", ""),
            "targetCityId": str(item.get("targetCityId", "") or ""),
            "targetPlayer": item.get("targetPlayerName", ""),
            "islandX":      item.get("islandX"),
            "islandY":      item.get("islandY"),
            "missionType":  item.get("missionType", "army"),
            "targetType":   item.get("targetType", "enemy"),
            "source":       source,
            "units":        item.get("units"),
            "transporters": (_last_sent_transporters if _last_sent_transporters is not None
                             else item.get("transporters", 0)),
            "success":      ok,
            "error":        None if ok else (_last_feedback_text or "dispatch falhou"),
        })
    except Exception:
        logger.warning(lm("attack_log_write_failed"), exc_info=True)


def _available_trade_ships(session=None):
    """Free trade ships: a LIVE count from the game when there is a session (statusSummary.json
    can be up to an empire cycle (~1h) stale, and ships busy at scheduling time may be back),
    else the last status summary. None when neither can be read."""
    if session is not None:
        try:
            from ikabot.helpers.naval import getAvailableShips
            available = int(getAvailableShips(session))
            time.sleep(random.randint(2, 5))
            return available
        except Exception:
            pass
    try:
        with open(os.path.join(LOGS_DIR, "statusSummary.json")) as _f:
            return int(json.load(_f)["ships"]["available"])
    except Exception:
        return None


def wave_ship_reserve(exclude_id=None):
    """Trade ships promised to army waves whose blockade has already left (#32). Between the
    blockade leaving and its troops leaving, no other farm raid may take those ships: if it did,
    the troops would be deferred until dropped, and the warships would have sailed for nothing.
    Wine logistics and manual attacks are not held back by this reserve."""
    total = 0
    for it in _attack_queue_items():
        if (it.get("missionType") != "army" or it.get("waitsForFleet")
                or not it.get("fleetSentAt") or it.get("id") == exclude_id):
            continue
        total += max(0, int(it.get("transporters", 0) or 0))
    return total


def _cap_to_available_ships(requested, session=None, reserve=0):
    """transporter > available ships → server rejects with type=11. Cap it.
    `reserve` trade ships are held back from the usable pool so a farm raid can't take the
    ships an urgent wine delivery (P11.10) or a released blockade wave (#32) needs."""
    requested = int(requested)
    available = _available_trade_ships(session)
    if available is None:
        available = requested
    usable = max(0, available - int(reserve)) if reserve else available
    capped = min(requested, usable)
    if capped < requested:
        if reserve:
            logger.info(lm("attack_transporters_capped_reserve", capped=int(capped),
                           requested=int(requested), free=int(available), reserved=int(reserve)))
        else:
            logger.info(lm("attack_transporters_capped", capped=int(capped),
                           requested=int(requested), free=int(available)))
    return capped


def _send_army_plunder(session, origin_id, target_id, island_id, units, transporters,
                       wine_reserve=0, min_transporters=0):
    """Player pillage. The POST function is taken from the game's own form:
    'sendArmyPlunderSea' for a target on another island (troops ride transport ships),
    'sendArmyPlunderLand' for one on the SAME island (troops march overland). Hardcoding
    the sea function sent same-island raids on a pointless round trip that pillaged nothing
    — the game accepts it but the army just leaves and returns. deployArmy does NOT work
    here either — it only stations troops in own/allied cities. Accepts unit IDs with or
    without the CSS 's' prefix (military.json stores 's303', the game API expects '303').
    Returns True on success, False on rejection, or _DEFER when there are no free ships
    (the previous raid's transporters haven't returned yet)."""
    import ikabot.config as ikabot_config

    origin_id = str(origin_id)

    # Transporters carry the loot (500 per ship) for both land and sea raids; with none
    # free the POST is doomed (type=11). Bail out before the form fetch so it can be
    # retried once the ships are back.
    capped = _cap_to_available_ships(transporters, session, reserve=wine_reserve)
    if int(transporters) > 0 and capped <= 0:
        if wine_reserve:
            logger.info(lm("attack_plunder_deferred_reserved"))
        else:
            logger.info(lm("attack_plunder_deferred_no_ships"))
        return _DEFER
    if int(min_transporters or 0) > 0 and capped < int(min_transporters):
        # P13.8: not worth an army round trip for a fraction of the ships the wave was sized for
        logger.info(lm("attack_plunder_deferred_min", free=int(capped), min=int(min_transporters),
                       requested=int(transporters)))
        return _DEFER

    global _last_sent_transporters
    _last_sent_transporters = capped

    _change_to_origin_city(session, ikabot_config, origin_id)

    # Upkeep values are mandatory — the server rejects the POST without them. The same
    # form also declares the right function (land vs sea); fall back to the sea function
    # only if the form can't be read.
    upkeep_map, form_fn = _fetch_plunder_form(session, ikabot_config, origin_id, target_id)
    function = form_fn or "sendArmyPlunderSea"

    units_api = {(uid[1:] if uid.startswith("s") else uid): int(cnt)
                 for uid, cnt in units.items()}

    params = {
        "action":            "transportOperations",
        "function":          function,
        "actionRequest":     ikabot_config.actionRequest,
        "islandId":          str(island_id),
        "destinationCityId": str(target_id),
        "backgroundView":    "city",
        "currentCityId":     origin_id,
        "templateView":      "plunder",
        "transporter":       capped,
        "ajax":              1,
    }
    # All unit types from form with upkeep (0 for units not being sent)
    for uid, upkeep in upkeep_map.items():
        params[f"cargo_army_{uid}_upkeep"] = upkeep
        params[f"cargo_army_{uid}"] = units_api.get(uid, 0)
    # Override with user selections (handles units not in form)
    for uid, cnt in units_api.items():
        params[f"cargo_army_{uid}"] = cnt

    logger.info(lm("attack_army_sending", function=function, origin=origin_id, target=target_id,
                   units=int(sum(units_api.values())), transporters=int(capped)))
    try:
        resp = session.post(params=params)
        return _parse_attack_feedback(resp, function, ikabot_config)
    except Exception as e:
        logger.error(lm("attack_exception", function=function, error=e), exc_info=True)
        return False


def _fetch_blockade_form(session, ikabot_config, origin_id, target_id):
    """Fetch the naval-attack (port blockade) form for a player city.
    Tries candidate view names and extracts upkeep values plus the real function name
    from the form itself — same self-discovery approach that found sendArmyPlunderSea.
    Returns (upkeep_dict, function_name_or_None, view_used)."""
    import re
    for view in ("blockade", "blockadeHarbour"):
        try:
            raw = session.post(params={
                "view":              view,
                "isMission":         "1",
                "destinationCityId": str(target_id),
                "backgroundView":    "city",
                "currentCityId":     str(origin_id),
                "actionRequest":     ikabot_config.actionRequest,
                "ajax":              1,
            })
            time.sleep(random.randint(2, 5))
        except Exception as e:
            logger.warning(lm("attack_blockade_form_failed", view=view, error=e))
            continue

        save_capture("blockade_form.json", raw)
        upkeep = {}
        for m in re.finditer(r'name=\\"cargo_fleet_([^\\]+)_upkeep\\"[^>]*value=\\"([^\\"]*)\\"', raw):
            upkeep[m.group(1)] = m.group(2)
        fn_m = re.search(r'name=\\"function\\"[^>]*value=\\"(\w+)\\"', raw)
        fn = fn_m.group(1) if fn_m else None

        if upkeep or fn:
            logger.info(lm("attack_blockade_form", view=view, n=len(upkeep), function=fn,
                           ids=sorted(upkeep.keys())))
            return upkeep, fn, view

        # Diagnostic: log the form's input names so the real API can be identified
        inputs = re.findall(r'name=\\"([^\\"]+)\\"', raw)[:40]
        logger.info(lm("attack_blockade_form_unexpected", view=view, inputs=inputs))
    return {}, None, "blockade"


def _send_fleet_blockade(session, origin_id, target_id, island_id, units):
    """Naval attack (port blockade) against a player city. deployFleet does NOT work
    here — it only stations ships in own/allied cities. The function name is taken
    from the form when present (sendFleetOnBlockade, confirmed from the live form).
    Returns True on success (provideFeedback type=10)."""
    import ikabot.config as ikabot_config

    origin_id = str(origin_id)
    _change_to_origin_city(session, ikabot_config, origin_id)

    upkeep_map, form_fn, view = _fetch_blockade_form(session, ikabot_config, origin_id, target_id)
    function = form_fn or "sendFleetOnBlockade"

    units_api = {(uid[1:] if uid.startswith("s") else uid): int(cnt)
                 for uid, cnt in units.items()}

    params = {
        "action":            "transportOperations",
        "function":          function,
        "actionRequest":     ikabot_config.actionRequest,
        "islandId":          str(island_id),
        "destinationCityId": str(target_id),
        "backgroundView":    "city",
        "currentCityId":     origin_id,
        "templateView":      view,
        "ajax":              1,
    }
    for uid, upkeep in upkeep_map.items():
        params[f"cargo_fleet_{uid}_upkeep"] = upkeep
        params[f"cargo_fleet_{uid}"] = units_api.get(uid, 0)
    for uid, cnt in units_api.items():
        params[f"cargo_fleet_{uid}"] = cnt

    # Diagnostic (blockade "no warship" rejections): show which ship ids we are sending and
    # whether the form actually offers them. A requested id absent from the form means its
    # mandatory upkeep field is missing and the server ignores those ships → 0 warships.
    requested = {uid: cnt for uid, cnt in units_api.items() if cnt > 0}
    missing = sorted(uid for uid in requested if uid not in upkeep_map)
    logger.info(lm("attack_fleet_sending", function=function, origin=origin_id, target=target_id,
                   units=int(sum(units_api.values())), requested=requested,
                   form=sorted(upkeep_map.keys()), missing=missing or lm("attack_none")))
    if missing:
        logger.warning(lm("attack_blockade_ids_missing", missing=missing))
    try:
        resp = session.post(params=params)
        return _parse_attack_feedback(resp, function, ikabot_config)
    except Exception as e:
        logger.error(lm("attack_exception", function=function, error=e), exc_info=True)
        return False


def _send_deploy(session, origin_id, target_id, island_id, units, transporters, kind):
    """Station troops/ships in an OWN (or allied) city via deployArmy/deployFleet.
    Unlike the plunder/blockade forms, the deployment form uses the CSS-style unit
    IDs (s303), so unit IDs are passed through unchanged.
    Returns True on success (provideFeedback type=10)."""
    import ikabot.config as ikabot_config

    origin_id    = str(origin_id)
    function     = "deployArmy" if kind == "army" else "deployFleet"
    cargo_prefix = "cargo_army" if kind == "army" else "cargo_fleet"

    _change_to_origin_city(session, ikabot_config, origin_id)
    upkeep_map = _fetch_deployment_upkeep(
        session, ikabot_config, origin_id, target_id, kind, cargo_prefix)

    params = {
        "action":            "transportOperations",
        "function":          function,
        "actionRequest":     ikabot_config.actionRequest,
        "islandId":          str(island_id),
        "destinationCityId": str(target_id),
        "deploymentType":    kind,
        "backgroundView":    "city",
        "currentCityId":     origin_id,
        "templateView":      "deployment",
        "ajax":              1,
    }
    if kind == "army":
        global _last_sent_transporters
        params["transporter"] = _last_sent_transporters = _cap_to_available_ships(transporters, session)

    # The deployment form's own unit-id format is the source of truth: upkeep_map keys come
    # straight from the form. The UI may key units with or without the CSS 's' prefix, and the
    # form may use the other format (the game's plunder form uses the bare number; deployment
    # does too — the old "deploy keeps s303" assumption was never validated and broke live on
    # 2026-11-04 with "Não selecionaste nenhuma unidade"). So emit each cargo field under the
    # FORM's id and match the requested count by NORMALISED id (strip a leading 's'), instead of
    # trusting the two to use the same format.
    def _norm(u):
        u = str(u)
        return u[1:] if u.startswith("s") else u
    want = {_norm(u): int(c) for u, c in units.items()}
    placed = 0
    for uid, upkeep in upkeep_map.items():
        cnt = want.get(_norm(uid), 0)
        params[f"{cargo_prefix}_{uid}_upkeep"] = upkeep
        params[f"{cargo_prefix}_{uid}"] = cnt
        placed += cnt

    total_requested = sum(int(c) for c in units.values())
    if total_requested > 0 and placed == 0:
        # None of the requested units matched a form id → the POST would be rejected with
        # "no unit selected". Surface the id formats (like the blockade form probe) instead of
        # a silent failure, and bail so it retries/diagnoses rather than sending an empty army.
        logger.warning(lm("attack_deploy_no_match", form=list(upkeep_map.keys()),
                          requested=list(units.keys())))
        return False

    logger.info(lm("attack_deploy_sending", function=function, origin=origin_id, target=target_id,
                   units=int(placed)))
    try:
        resp = session.post(params=params)
        return _parse_attack_feedback(resp, function, ikabot_config)
    except Exception as e:
        logger.error(lm("attack_exception", function=function, error=e), exc_info=True)
        return False


def _dispatch_attack(session, item):
    """Dispatch a combat movement.
    Enemy city: army → sendArmyPlunderSea, fleet → port blockade.
    Own city:   deployArmy/deployFleet (stationing)."""
    origin_id    = str(item["originCityId"])
    mission_type = item.get("missionType", "army")
    target_type  = item.get("targetType", "enemy")

    if target_type == "own":
        logger.info(lm("attack_stationing", mission=mission_type, city=item.get("targetCityName")))
        return _send_deploy(session, origin_id, item["targetCityId"],
                            item["islandId"], item.get("units", {}),
                            item.get("transporters", 0), mission_type)

    if mission_type == "army":
        logger.info(lm("attack_dispatching_army", city=item.get("targetCityName"),
                       player=item.get("targetPlayerName")))
        # P11.10: farm raids (flagged respectWineReserve) yield trade ships to wine logistics
        # when a city is low on autonomy; manual UI attacks are unflagged and take priority.
        # #32: they also leave alone the ships promised to other waves whose blockade has left.
        wine_reserve = 0
        if item.get("respectWineReserve"):
            wine_reserve = _wine_reserve() + wave_ship_reserve(exclude_id=item.get("id"))
        return _send_army_plunder(session, origin_id, item["targetCityId"],
                                  item["islandId"], item.get("units", {}),
                                  item.get("transporters", 0), wine_reserve=wine_reserve,
                                  min_transporters=item.get("minTransporters", 0))

    logger.info(lm("attack_dispatching_fleet", city=item.get("targetCityName"),
                   player=item.get("targetPlayerName")))
    return _send_fleet_blockade(session, origin_id, item["targetCityId"],
                                item["islandId"], item.get("units", {}))


def _wine_reserve():
    try:
        from transport_manager import wine_ship_reserve
        return max(0, int(wine_ship_reserve()))
    except Exception:
        return 0


def _coupled_army_wave(fleet_item):
    """The army item that waits for this blockade, or None."""
    fid = fleet_item.get("id")
    if not fid or fleet_item.get("missionType") != "fleet":
        return None
    for it in _attack_queue_items():
        if it.get("waitsForFleet") == fid:
            return it
    return None


def _blockade_lacks_trade_ships(session, fleet_item):
    """#32: a blockade must not leave unless the troops coupled to it can follow. Their trade
    ships are checked BEFORE the warships sail — once the blockade is gone the warships are
    spent, and an army wave with no free ships was deferred until dropped, looting nothing.
    The floor is the same one the army sender applies (`minTransporters`), so a held blockade
    leaves as soon as the troops would really be sent. True → hold both waves."""
    army = _coupled_army_wave(fleet_item)
    if not army:
        return False
    needed = int(army.get("minTransporters") or army.get("transporters") or 0)
    if needed <= 0:
        return False
    available = _available_trade_ships(session)
    if available is None:
        logger.warning(lm("attack_blockade_ships_unknown", city=fleet_item.get("targetCityName")))
        return False
    reserved = wave_ship_reserve()
    if army.get("respectWineReserve"):
        reserved += _wine_reserve()
    usable = max(0, available - reserved)
    if usable >= needed:
        return False
    logger.info(lm("attack_blockade_held", city=fleet_item.get("targetCityName"), needed=int(needed),
                   usable=int(usable), free=int(available), reserved=int(reserved)))
    return True


def _notify_wasted_blockade(item, deferrals):
    """The troops of a blockade that already left were dropped: the warships sailed for nothing."""
    logger.warning(lm("attack_blockade_wasted", city=item.get("targetCityName"),
                      player=item.get("targetPlayerName"), n=int(deferrals)))
    try:
        from telegram_notifier import notify_blockade_wasted
        notify_blockade_wasted(item.get("targetCityName", "?"), item.get("targetPlayerName", "?"),
                               deferrals)
    except Exception:
        pass


def _last_failure_is_vacation():
    """True when the last dispatch rejection was the game's 'player is on vacation'
    feedback — a permanent condition (for hours/days), so retrying is pointless."""
    txt = unicodedata.normalize("NFKD", _last_feedback_text or "").encode("ascii", "ignore").decode().lower()
    return "ferias" in txt or "vacation" in txt or "urlaub" in txt


def _cancel_orphan_wave(item, queue_remove):
    """The blockade this army wave was waiting for was never sent (failed and dropped).
    Sending the troops alone into a port that needed a blockade is a guaranteed bounce, so
    the wave is cancelled and the farm target released to scout again."""
    queue_remove(ATTACK_QUEUE, [item.get("id")])
    logger.warning(lm("attack_orphan_wave_cancelled", player=item.get("targetPlayerName"),
                      city=item.get("targetCityName")))
    try:
        from telegram_notifier import notify_attack_failed
        notify_attack_failed(item.get("targetCityName", "?"), item.get("targetPlayerName", "?"), 0)
    except Exception:
        pass
    try:
        from db_manager import farm_get, farm_update
        t = farm_get(str(item.get("targetCityId", "")))
        if t and t.get("state") == "ATTACKING":
            farm_update(str(item["targetCityId"]), {
                "state": "IDLE", "next_action": "spy", "respy_launched_at": 0,
                "next_run_at": int(time.time()) + random.randint(5, 15) * 60,
                "total_raids": max(0, int(t.get("total_raids", 0) or 0) - 1)})
    except Exception:
        logger.warning(lm("attack_release_farm_target_failed"), exc_info=True)


def _release_wave_after_fleet(fleet_item, queue_add):
    """The blockade has just been sent: re-time and release the army wave that waits for it,
    so the troops land `fleetLead` after the fleet really arrives — counted from NOW, not
    from when the raid was planned (the fleet may have been retried in between)."""
    now = int(time.time())
    for it in _attack_queue_items():
        if it.get("waitsForFleet") != fleet_item.get("id"):
            continue
        fleet_travel = int(it.get("fleetTravel", 0) or 0)
        troop_travel = int(it.get("troopTravel", 0) or 0)
        lead = int(it.get("fleetLead", 0) or 0)
        after = max(now, now + fleet_travel + lead - troop_travel)
        queue_add(ATTACK_QUEUE, dict(it, waitsForFleet="", fleetSentAt=now, dispatchAfter=after))
        logger.info(lm("attack_troops_released", city=it.get("targetCityName"),
                       mins=int(max(0, (after - now) // 60))))
        if fleet_travel > 0 and it.get("source") == "farm":
            _retime_enemy_return(it.get("targetCityId"), now + fleet_travel)


def _retime_enemy_return(target_city_id, landed_at):
    """The farm predicted the driven-off fleet's return from when it PLANNED the blockade; the
    blockade may have left later (retried, waiting for ships). Re-time the prediction to the
    real departure, so the farm's second wave and its flee-time learning use the true landing."""
    try:
        from db_manager import farm_get, farm_update
        t = farm_get(str(target_city_id))
        if not t:
            return
        disperse = max(1, int(t.get("disperse_min", 240) or 240))
        farm_update(str(target_city_id), {"enemy_return_at": int(landed_at) + disperse * 60})
    except Exception:
        logger.warning(lm("attack_retime_failed"), exc_info=True)


def _skip_farm_target_vacation(target_city_id):
    """Push the matching enabled farm target 24h ahead so the farm queue moves on to the
    next due target instead of re-scouting/re-attacking a vacation-protected player."""
    try:
        from db_manager import farm_get, farm_update
        t = farm_get(str(target_city_id))
        if t and int(t.get("enabled", 0) or 0) == 1:
            farm_update(str(target_city_id), {"state": "IDLE",
                        "next_run_at": int(time.time()) + 24 * 3600,
                        "next_action": "spy"})
            logger.warning(lm("attack_farm_target_vacation",
                              city=t.get("target_city_name", target_city_id)))
    except Exception:
        pass


def process_attack_queue(session, in_active_hours=True):
    """Dispatch attacks whose dispatchAfter has been reached.
    Each item is removed from (or rescheduled in) the SQLite queue immediately after
    being handled, so items queued by Flask mid-loop are untouched — no save-back race."""
    if not in_active_hours:
        return
    from empire_utils import is_paused
    if is_paused():
        logger.info(lm("attack_paused"))
        return

    pending = _attack_queue_items()
    if not pending:
        return

    try:
        from db_manager import queue_add, queue_remove
    except Exception:
        logger.error(lm("attack_db_unavailable"), exc_info=True)
        return

    dispatched = 0
    released = set()        # army waves re-timed during this pass (their fleet just left)
    for item in pending:
        # Blockade waves (P13.2): the army item is held until its fleet item has been sent.
        if item.get("waitsForFleet"):
            if item["waitsForFleet"] in released:
                continue                                   # re-timed just now → next pass
            state = _wave_state(item, {it.get("id") for it in _attack_queue_items()})
            if state == "waiting":
                continue
            if state == "orphan":
                _cancel_orphan_wave(item, queue_remove)
                continue
        if int(time.time()) < item.get("dispatchAfter", 0):
            continue

        if dispatched > 0:
            delay = random.randint(30, 90)
            logger.info(lm("attack_wait_before_next", secs=int(delay)))
            time.sleep(delay)

        # Clear the last rejection text first: a dispatch that fails WITHOUT game feedback
        # (network error, exception) must not inherit the previous item's reason — a stale
        # "player on vacation" text made an unrelated failure drop its item and push the farm
        # target 24h ahead.
        global _last_feedback_text, _last_sent_transporters
        _last_feedback_text = ""
        _last_sent_transporters = None
        if item.get("missionType") == "fleet" and _blockade_lacks_trade_ships(session, item):
            ok = _DEFER                    # #32: hold the blockade, its troops could not follow
        else:
            ok = _dispatch_attack(session, item)
        dispatched += 1

        # No free ships yet — not a failure; reschedule (no attack_log, no retry count).
        # Capped so a permanently grounded fleet doesn't keep an item forever.
        if ok is _DEFER:
            deferrals = item.get("deferrals", 0) + 1
            if deferrals > 12:
                queue_remove(ATTACK_QUEUE, [item.get("id")])
                logger.warning(lm("attack_deferred_dropped", player=item.get("targetPlayerName"),
                                  n=int(deferrals)))
                if item.get("missionType") == "army" and item.get("fleetSentAt"):
                    _notify_wasted_blockade(item, deferrals)
                else:
                    try:
                        from telegram_notifier import notify_queue_item_dropped
                        notify_queue_item_dropped("combat", "%s (%s)" % (item.get("targetCityName", "?"), item.get("targetPlayerName", "?")), lm("attack_dropped_reason", n=lm_int(deferrals)))
                    except Exception:
                        pass
            else:
                wait_min = random.randint(5, 15)
                queue_add(ATTACK_QUEUE, dict(item, deferrals=deferrals,
                          dispatchAfter=int(time.time()) + wait_min * 60))
                logger.info(lm("attack_deferred_retry", player=item.get("targetPlayerName"),
                               mins=int(wait_min)))
            continue

        _log_attack_attempt(item, ok)
        if ok:
            queue_remove(ATTACK_QUEUE, [item.get("id")])
            if item.get("missionType") == "fleet":
                released.add(item.get("id"))
                _release_wave_after_fleet(item, queue_add)
            logger.info(lm("attack_dispatched", player=item.get("targetPlayerName"),
                           city=item.get("targetCityName")))
            try:
                from telegram_notifier import notify_attack_dispatched
                notify_attack_dispatched(item.get("originCityName", "?"),
                                         item.get("targetCityName", "?"),
                                         item.get("targetPlayerName", "?"),
                                         item.get("missionType", "army"))
            except Exception:
                pass
        else:
            retries = item.get("retries", 0) + 1
            vacation = _last_failure_is_vacation()
            if vacation or retries >= 3:
                queue_remove(ATTACK_QUEUE, [item.get("id")])
                if vacation:
                    logger.warning(lm("attack_target_vacation", player=item.get("targetPlayerName")))
                    _skip_farm_target_vacation(item.get("targetCityId", ""))
                else:
                    logger.warning(lm("attack_dispatch_dropped", n=int(retries),
                                      player=item.get("targetPlayerName")))
                try:
                    from telegram_notifier import notify_attack_failed
                    notify_attack_failed(item.get("targetCityName", "?"),
                                         item.get("targetPlayerName", "?"), retries)
                except Exception:
                    pass
            else:
                retry_mins = random.randint(5, 15)
                queue_add(ATTACK_QUEUE, dict(item, retries=retries,
                          dispatchAfter=int(time.time()) + retry_mins * 60))
                logger.warning(lm("attack_dispatch_retry", player=item.get("targetPlayerName"),
                                  n=int(retries), mins=int(retry_mins)))


# ── Shared targeting helpers (used by farm_manager) ──────────────────────────

MILITARY_JSON_PATH        = os.path.join(LOGS_DIR, "military.json")

# Naval (fleet) unit name keywords, accent-stripped lowercase. A garrison spy report
# returns ARMY and FLEET units in one flat dict, and several names collide between the
# two arms (land Aríete vs naval Aríete a vapor; land Catapulta/Morteiro vs naval Barco
# Catapulta/Morteiro; land Gigante a Vapor vs naval Aríete a vapor; land Balão-bombardeiro
# vs naval Porta-balões). Each keyword below is chosen to match ONLY its naval unit and
# never a land unit — e.g. "ariete a vapor" (not "ariete"), "barco catapulta" (not
# "catapulta"), "porta-bal" (not "balao"). Matching is substring over the accent-stripped
# name (see _strip_accents), so these stay robust to accent/encoding differences.
_NAVAL_UNIT_NAMES = {
    "chamas",          # Lança-Chamas
    "ariete a vapor",  # Aríete a vapor   (NOT "ariete" → land Aríete)
    "trirreme",        # Trirreme
    "balista",         # Barco Balista
    "barco catapulta", # Barco Catapulta  (NOT "catapulta" → land Catapulta)
    "barco morteiro",  # Barco Morteiro   (NOT "morteiro" → land Morteiro)
    "foguetes",        # Lança-foguetes
    "submergivel",     # Submergível
    "lancha",          # Lancha rápida    (flees — non-combat front line)
    "porta-bal",       # Porta-balões     (NOT "balao" → land Balão-bombardeiro)
    "reparador",       # Reparador        (flees — support)
}


def _strip_accents(s):
    """Lowercase and drop diacritics so naval-name matching is accent/encoding robust."""
    return ''.join(c for c in unicodedata.normalize('NFD', s.lower())
                   if unicodedata.category(c) != 'Mn')




def _enemy_fleet_count(garrison_troops):
    """Count naval units in an enemy garrison dict {unit_name: count}. The dict mixes army
    and fleet; only true naval units (collision-safe keywords) are counted."""
    if not garrison_troops:
        return 0
    total = 0
    for name, count in garrison_troops.items():
        norm = _strip_accents(name)
        if any(nav in norm for nav in _NAVAL_UNIT_NAMES):
            total += count
    return total


# Naval units that do NOT fight a blockade — they flee and disperse (then return hours
# later). A small combat fleet drives them off; everything else naval actually fights.
_FLEE_SHIP_NAMES = {"lancha", "reparador"}


def _classify_enemy_fleet(garrison_troops, fleet_units=None):
    """Split an enemy garrison's NAVAL units into (combat_ships, flee_ships) counts.
    When the report's own fleet section is available (`fleet_units`, a dict — reports parsed
    since P13.7), EVERY unit in it is a ship, whatever its name: only the flee/fight split
    still goes by name. Without it (older stored reports) ships are recognised by name.
    flee_ships = lancha rápida / reparador (run from a blockade); combat_ships = every other
    warship (fights). Land units are ignored. Drives the F4.b decision:
      combat_ships > 0  → too dangerous, skip + alert
      else flee_ships>0 → blockade (drive them off) then pillage
      else              → troops only."""
    combat = flee = 0
    if isinstance(fleet_units, dict):
        for name, count in fleet_units.items():
            if any(f in _strip_accents(name) for f in _FLEE_SHIP_NAMES):
                flee += int(count or 0)
            else:
                combat += int(count or 0)
        return combat, flee
    for name, count in (garrison_troops or {}).items():
        norm = _strip_accents(name)
        if not any(nav in norm for nav in _NAVAL_UNIT_NAMES):
            continue  # land unit
        if any(f in norm for f in _FLEE_SHIP_NAMES):
            flee += count
        else:
            combat += count
    return combat, flee



# P6.7: the fixed model below ignores speed bonuses (Poseidon, etc.). Every farm raid
# fetches the REAL journey time from the game form; the observed real/estimated ratio is
# kept here (EWMA) so the UI's ETA preview can correct the same model it mirrors.
TRAVEL_CALIBRATION_PATH = os.path.join(LOGS_DIR, "travel_calibration.json")


def record_travel_calibration(kind, estimated_secs, real_secs):
    """Fold one observed journey into the running real/estimated ratio for `kind`
    ("troop"/"fleet"). Wild samples (routes the model can't represent) are discarded."""
    if not estimated_secs or not real_secs:
        return
    ratio = real_secs / estimated_secs
    if not 0.2 <= ratio <= 5:
        return
    try:
        with open(TRAVEL_CALIBRATION_PATH) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    cur  = data.get(kind, {})
    n    = int(cur.get("samples", 0))
    prev = float(cur.get("ratio", 1.0))
    new  = ratio if n == 0 else prev + 0.2 * (ratio - prev)
    data[kind] = {"ratio": round(new, 3), "samples": n + 1, "updatedAt": int(time.time())}
    try:
        atomic_write_json(TRAVEL_CALIBRATION_PATH, data, indent=2)
    except Exception:
        pass


def _calc_travel_secs(origin_x, origin_y, target_x, target_y):
    if origin_x == target_x and origin_y == target_y:
        return 600
    return math.ceil(1200 * math.sqrt((origin_x - target_x) ** 2 + (origin_y - target_y) ** 2))


def _get_best_origin_city(target_x, target_y, military_data, needs_fleet=False,
                          required_units=None):
    """Closest own city with troops (and fleet if needs_fleet). Returns (name, id, x, y) or None.
    If required_units (a set of unit ids) is given, the city should have at least one of
    those specific units in stock — so a fixed farm loadout isn't launched from a city that
    can't field it.

    required_units is matched against military_data, which is the 8h military cache. That
    cache LAGS the loadout units cycling through raids: when a raid's troops are out, the
    cache can show the origin without them for hours, and a strict gate would then refuse to
    raid even after they are long home (seen with Polis: live s303=113 while the cache, last
    written before the troops returned, had none). So the match is a PREFERENCE, not a hard
    filter: if no city has the required units in the (stale) cache, fall back to the nearest
    city with any troops and let the caller's live per-city refresh discover the real counts."""
    try:
        with open(OWN_CITIES_PATH) as f:
            own_cities = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None

    by_city = (military_data or {}).get("byCityName", {})
    preferred = None; preferred_dist = float("inf")   # has the required loadout units (cache)
    fallback  = None; fallback_dist  = float("inf")   # has any troops (cache) — stale-safe net

    for city in own_cities:
        name = city.get("name", "")
        cid  = str(city.get("cityId", ""))
        cx   = city.get("x", 0)
        cy   = city.get("y", 0)

        mil    = by_city.get(name, {})
        troops = mil.get("troops", {})
        fleet  = mil.get("fleet", {})

        if not any(v.get("amount", 0) > 0 for v in troops.values()):
            continue
        if needs_fleet and not any(v.get("amount", 0) > 0 for v in fleet.values()):
            continue

        dist = _calc_travel_secs(cx, cy, target_x, target_y)
        if dist < fallback_dist:
            fallback_dist = dist
            fallback = (name, cid, cx, cy)
        if required_units and any(troops.get(uid, {}).get("amount", 0) > 0 for uid in required_units):
            if dist < preferred_dist:
                preferred_dist = dist
                preferred = (name, cid, cx, cy)

    if not required_units:
        return fallback
    return preferred or fallback


def _build_fleet_units(city_name, military_data):
    fleet = (military_data or {}).get("byCityName", {}).get(city_name, {}).get("fleet", {})
    return {uid: v["amount"] for uid, v in fleet.items() if v.get("amount", 0) > 0}


def _build_troop_units(city_name, military_data):
    troops = (military_data or {}).get("byCityName", {}).get(city_name, {}).get("troops", {})
    return {uid: v["amount"] for uid, v in troops.items() if v.get("amount", 0) > 0}

