#! /usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import math
import os
import random
import time
import uuid

import settings_registry
from empire_utils import LOGS_DIR, lm, lm_int, logger, active_elapsed, save_capture, atomic_write_json
from espionage_parsers import (
    _parse_safehouse_page, _parse_active_spy_missions, _parse_arrival_countdown,
    _parse_spy_session_id, _parse_reports_from_html, _parse_garrison_troops,
    _parse_movement_datetime, parse_fleet_movements, enemy_fleet_clean_window_secs,
    _alt_to_resource_key, _RESOURCE_ALT_MAP, split_report_chunks,
)
# Spy-count persistence layer lives in spy_counts.py (P11.4 extraction).
# Re-exported here so existing callers' imports keep resolving unchanged.
from spy_counts import (
    SPY_COUNTS_PATH, _load_spy_counts, _save_spy_counts,
    _fetch_city_spy_counts, get_spy_counts,
)

SPY_MISSIONS_PATH          = os.path.join(LOGS_DIR, "spy_missions.json")
OWN_CITIES_PATH            = os.path.join(LOGS_DIR, "own_cities.json")
ESPIONAGE_SETTINGS_PATH    = os.path.join(LOGS_DIR, "espionage_settings.json")

MISSION_WAREHOUSE = 5
MISSION_GARRISON  = 6
MISSION_MOVEMENTS = 7   # spy on troop/fleet movements (F4.b — enemy fleet return ETA)

# Declared once in settings_registry (shared with the dashboard) — P13.30.
_ESPIONAGE_DEFAULTS = settings_registry.defaults("espionage")
_DEFAULT_GARRISON_THRESHOLD_TOTAL = _ESPIONAGE_DEFAULTS["garrisonThresholdTotal"]

# Terminal missions (FAILED/DONE/RECALLED) older than this are history — pruned on every
# save so spy_missions.json never grows unbounded (it had reached 1261 entries / 1.1 MB,
# re-parsed on every cycle). In-flight missions are kept regardless of age. Override via
# espionage_settings.json `missionRetentionDays`.
_DEFAULT_MISSION_RETENTION_DAYS = _ESPIONAGE_DEFAULTS["missionRetentionDays"]
_TERMINAL_STATES = ("FAILED", "DONE", "RECALLED")


def _load_espionage_settings():
    return settings_registry.load("espionage", ESPIONAGE_SETTINGS_PATH)


def _check_garrison_threshold(resources, settings):
    """Sum of all resources must reach garrisonThresholdTotal."""
    if not resources:
        return False
    total = sum(resources.values())
    return total >= settings.get("garrisonThresholdTotal", _DEFAULT_GARRISON_THRESHOLD_TOTAL)


_DEFAULT_MIN_LOOT_TOTAL = _ESPIONAGE_DEFAULTS["minLootTotal"]
_DEFAULT_IGNORE_EXPIRY_DAYS = _ESPIONAGE_DEFAULTS["ignoreExpiryDays"]   # a temporary ignore lifts after this long for re-evaluation
_DEFAULT_IGNORE_PERMANENT_AFTER = _ESPIONAGE_DEFAULTS["ignorePermanentAfter"]  # strikes before an ignore becomes permanent


def _min_loot_total(settings):
    """The 'interesting target' bar: below it a spied city is noise — the report is closed
    and the target auto-hidden from the inactives list. Lived in the auto-attack settings
    until that system was retired; now an espionage setting (also drives the UI ranking)."""
    return int(settings.get("minLootTotal", _DEFAULT_MIN_LOOT_TOTAL))


def _ignore_expiry_days(settings):
    return int(settings.get("ignoreExpiryDays", _DEFAULT_IGNORE_EXPIRY_DAYS))


def _ignore_permanent_after(settings):
    return int(settings.get("ignorePermanentAfter", _DEFAULT_IGNORE_PERMANENT_AFTER))


def _is_farm_target(city_id):
    """Farm targets are never auto-hidden by the espionage pipeline: the farm runs its own
    per-target min_loot (drain) logic, and its stationed spies must not be recalled."""
    try:
        from db_manager import farm_list
        return any(str(f.get("target_city_id")) == str(city_id) for f in farm_list())
    except Exception:
        return False


WORLD_SCAN_JSON_PATH   = os.path.join(LOGS_DIR, "world_scan.json")


def _auto_mark_ignored(city_id, player_name, island_x, island_y, note):
    """Mark a city as 'ignorar' (database). Keyed per city: one poor city says nothing about
    the owner's other cities on the same island. Looks up playerId from world_scan.json using city_id."""
    try:
        player_id = None
        try:
            with open(WORLD_SCAN_JSON_PATH) as f:
                scan = json.load(f)
            for p in scan.get("players", []):
                if str(p.get("cityId")) == str(city_id):
                    player_id = str(p["playerId"])
                    break
        except Exception:
            pass
        if not player_id:
            return

        mark_key = f"{player_id}_{city_id}"
        settings = _load_espionage_settings()
        expiry_days = _ignore_expiry_days(settings)
        permanent_after = _ignore_permanent_after(settings)
        try:
            from db_manager import escalate_ignore
            res = escalate_ignore(mark_key, player_id, str(island_x), str(island_y),
                                  note, expiry_days, permanent_after)
            logger.info(lm("espionage_auto_ignore",
                           player=player_name, city_id=city_id, note=note,
                           strike=lm_int(res["count"]), max=lm_int(permanent_after),
                           mode=lm("espionage_ignore_permanent") if res["permanent"] else lm("espionage_ignore_reassess", days=expiry_days)))
            return
        except Exception:
            # The database is the only store for marks (the JSON fallback wrote to a file the
            # bot never read back, so the two drifted apart).
            logger.error(lm("espionage_auto_ignore_not_saved",
                            player=player_name, city_id=city_id), exc_info=True)
    except Exception:
        logger.warning(lm("espionage_auto_mark_failed"), exc_info=True)


# ── Persistence helpers ───────────────────────────────────────────────────────

def _load_missions():
    """{"missions": [...]} from SQLite (db_manager.missions_load), plus the "_base" snapshot
    that lets _save_missions write only what changed. If the read fails the result is an
    empty list WITH an empty snapshot, so a later save cannot delete anything."""
    try:
        from db_manager import missions_load
        return missions_load()
    except Exception:
        logger.error(lm("espionage_missions_read_failed"), exc_info=True)
        return {"missions": [], "_base": {}}


def _mission_retention_secs():
    try:
        days = int(_load_espionage_settings().get("missionRetentionDays",
                                                  _DEFAULT_MISSION_RETENTION_DAYS))
    except Exception:
        days = _DEFAULT_MISSION_RETENTION_DAYS
    return max(1, days) * 86400


def _prune_missions(missions):
    """Drop terminal missions older than the retention window; keep every in-flight one
    regardless of age. Timestamp = the mission's most recent activity."""
    now = time.time()
    retention = _mission_retention_secs()
    kept = []
    for m in missions:
        if m.get("state") not in _TERMINAL_STATES:
            kept.append(m)
            continue
        ts = int(m.get("executedAt") or m.get("arrivedAt") or m.get("dispatchedAt") or 0)
        # No timestamp → can't date it, so keep it rather than guess it's ancient.
        if ts == 0 or now - ts <= retention:
            kept.append(m)
    return kept


def _mission_key(m):
    return (str(m.get("originCityId")), str(m.get("targetCityId")), m.get("dispatchedAt"))


def _notify_new_failures(before, after):
    """Alert on every mission that turned FAILED in this save (diffed against the file on disk,
    so all ~10 FAILED transitions are covered without touching each one)."""
    was_failed = {_mission_key(m) for m in before if m.get("state") == "FAILED"}
    for m in after:
        if m.get("state") != "FAILED" or _mission_key(m) in was_failed:
            continue
        try:
            from telegram_notifier import notify_spy_failed
            notify_spy_failed(m.get("targetCityName", "?"), m.get("targetPlayerName", "?"),
                              str(m.get("error") or lm("espionage_err_no_detail"))[:200],
                              _spy_pool_gone(m.get("error")))
        except Exception:
            pass


def _save_missions(data):
    os.makedirs(LOGS_DIR, exist_ok=True)
    data["missions"] = _prune_missions(data.get("missions", []))
    try:
        _notify_new_failures(_load_missions().get("missions", []), data["missions"])
    except Exception:
        pass
    from db_manager import missions_save
    missions_save(data)


SPY_DISPATCH_QUEUE = "spy_dispatch"
RECALL_QUEUE       = "spy_recall"

# UI-triggered mass recall of unused stationed spies (flag written by Flask)
FORCE_RECALL_UNUSED_FLAG   = os.path.join(LOGS_DIR, ".force_recall_unused")
_RECALL_SWEEP_BATCH        = 20        # recalls sent per spacing window — no bursts
_RECALL_SWEEP_SPACING_SECS = 5 * 60


def _dispatch_queue_items():
    try:
        from db_manager import queue_items
        return queue_items(SPY_DISPATCH_QUEUE)
    except Exception:
        logger.error(lm("espionage_dispatch_queue_read_failed"), exc_info=True)
        return []


def _recall_queue_items():
    try:
        from db_manager import queue_items
        return queue_items(RECALL_QUEUE)
    except Exception:
        logger.error(lm("espionage_recall_queue_read_failed"), exc_info=True)
        return []


def _queue_recall(item):
    """Enqueue a recall request in the shared SQLite queue. Returns True on success."""
    try:
        from db_manager import queue_add
        queue_add(RECALL_QUEUE, item)
        return True
    except Exception:
        logger.error(lm("espionage_recall_enqueue_failed"), exc_info=True)
        return False


# ── Safehouse HTML parsing ────────────────────────────────────────────────────





def _sync_active_spy_missions(active_entries, origin_city_id):
    """
    Reconcile active spy deployments (from safehouse HTML) with spy_missions.json.
    - TRAVELING missions that appear as WAITING_AT_CITY → transition state.
    - Deployed spies unknown to the bot → create synthetic mission.
    """
    if not active_entries:
        return

    data     = _load_missions()
    missions = data.get("missions", [])
    changed  = False
    now      = int(time.time())

    # Any live (non-recalled) record for the same target+origin means the spy is already
    # known — matching only TRAVELING/WAITING missed spies whose mission had progressed to
    # EXECUTING/DONE, so every counts refresh created a DUPLICATE synthetic entry (and each
    # duplicate fired another warehouse mission — seen live 2026-07-18).
    # Every live state counts (the movements leg was missing: a sync during it duplicated
    # the spy), plus DONE (parked after a clean run).
    _KNOWN_STATES = _LIVE_MISSION_STATES + ("DONE",)

    def _still_parked_after_failure(m):
        """FAILED, but the game said the agents are still there (mission failed without
        losses, executeMission refused, report never arrived). These spies ARE known: seeing
        them in the safehouse must not register a "new manual spy" — that created a fresh
        synthetic mission on every hourly sync, and each one ran a warehouse inspection on
        its own, outside the farm's control and on top of its backoff (target A, 15/11)."""
        return m.get("state") == "FAILED" and not _spy_pool_gone(m.get("error"))

    # Targets with agents still on the way from this origin. A WAITING entry for the same
    # target is then an OLDER pool, not our TRAVELING mission arriving: flipping it early made
    # the bot ask for 4 agents with 1 there, which the game flags as cheating (25/11).
    en_route = set()
    for entry in active_entries:
        if entry.get("state") == "TRAVELING":
            if entry.get("cityId"):
                en_route.add(("id", str(entry.get("cityId"))))
            if entry.get("x") is not None and entry.get("y") is not None:
                en_route.add(("xy", entry.get("x"), entry.get("y")))

    def _has_agents_en_route(m):
        return (("id", str(m.get("targetCityId", ""))) in en_route
                or ("xy", m.get("islandX"), m.get("islandY")) in en_route)

    for entry in active_entries:
        ex     = entry.get("x")
        ey     = entry.get("y")
        ecid   = entry.get("cityId")
        estate = entry.get("state")

        match_idx = None
        known = False
        for idx, m in enumerate(missions):
            if m.get("recalledAt") or m.get("state") == "RECALLED":
                continue
            if m.get("state") not in _KNOWN_STATES and not _still_parked_after_failure(m):
                continue
            if str(m.get("originCityId", "")) != str(origin_city_id):
                continue
            same = (ecid and str(m.get("targetCityId", "")) == str(ecid)) or \
                   (ex is not None and ey is not None
                    and m.get("islandX") == ex and m.get("islandY") == ey)
            if not same:
                continue
            known = True
            if m.get("state") in ("TRAVELING", "WAITING_AT_CITY"):
                match_idx = idx
                break

        if match_idx is not None:
            m = missions[match_idx]
            if estate == "WAITING_AT_CITY" and m.get("state") == "TRAVELING" \
                    and _has_agents_en_route(m):
                pass   # older pool; the TRAVELING entry below carries our ETA
            elif estate == "WAITING_AT_CITY" and m.get("state") == "TRAVELING":
                missions[match_idx]["state"]     = "WAITING_AT_CITY"
                missions[match_idx]["arrivedAt"] = now
                if not missions[match_idx].get("executeAfter"):
                    missions[match_idx]["executeAfter"] = now + random.randint(5, 15) * 60
                logger.info(lm("espionage_sync_waiting", city=m.get("targetCityName", "?"),
                               player=m.get("targetPlayerName", "?")))
                changed = True
            elif estate == "TRAVELING" and m.get("state") == "TRAVELING":
                countdown = entry.get("countdown_secs")
                if countdown and (missions[match_idx].get("executeAfter") or 0) < now + countdown:
                    arrival_ts = now + countdown
                    missions[match_idx]["executeAfter"] = arrival_ts + random.randint(5, 15) * 60
                    logger.info(lm("espionage_sync_countdown",
                                   city=m.get("targetCityName", "?"), mins=lm_int(countdown // 60)))
                    changed = True
        elif not known:
            # Espião manualmente despachado — criar missão sintética
            if estate == "WAITING_AT_CITY":
                execute_after = now + random.randint(5, 15) * 60
            else:
                countdown = entry.get("countdown_secs")
                execute_after = (now + countdown + random.randint(5, 15) * 60) if countdown else None

            missions.append({
                "originCityId":           str(origin_city_id),
                "targetCityId":           ecid or "",
                "targetIslandId":         "",
                "targetPlayerName":       "",
                "targetCityName":         entry.get("cityName") or "",
                "islandX":                ex,
                "islandY":                ey,
                "numAgents":              entry.get("numAgents") or 0,
                "state":                  estate,
                "safehousePosition":      None,
                "spySessionId":           None,
                "dispatchedAt":           now,
                "arrivedAt":              now if estate == "WAITING_AT_CITY" else None,
                "executeAfter":           execute_after,
                "executedAt":             None,
                "missionType":            None,
                "result":                 None,
                "syntheticFromSafehouse": True,
            })
            logger.info(lm("espionage_sync_manual_spy",
                           city=entry.get("cityName") or "?", x=ex, y=ey, state=estate))
            changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


# ── When to refresh the spy counts ────────────────────────────────────────────

# A refresh opens the safehouse of every city (~14 requests). While nothing uses the
# counts they barely change, so a quiet empire reads them every few hours, not every cycle.
SPY_COUNTS_QUIET_SECS = 3 * 3600
# A farm target that may act within this window needs fresh counts to pick a spy origin.
_FARM_SOON_SECS = 2 * 3600


def _spy_counts_busy_reason(now):
    """Why the counts must be read this cycle, or None when the empire is quiet."""
    data = _load_spy_counts()
    if now - int(data.get("lastUpdated", 0) or 0) >= SPY_COUNTS_QUIET_SECS:
        return "age"
    by_city = data.get("byCityId") or {}
    if not by_city or any(c.get("inDefense") is None for c in by_city.values()):
        return "unread"
    if any(int(c.get("freeSlots") or 0) > 0 for c in by_city.values()):
        return "free_slots"
    if any(m.get("state") not in _TERMINAL_STATES
           for m in _load_missions().get("missions", [])):
        return "missions"
    if _dispatch_queue_items() or _recall_queue_items():
        return "queue"
    try:
        from db_manager import farm_list
        for t in farm_list():
            if not t.get("enabled"):
                continue
            if t.get("state") != "IDLE" or int(t.get("next_run_at") or 0) <= now + _FARM_SOON_SECS:
                return "farm"
    except Exception:
        return "farm"   # can't tell → read them, as before
    return None


def spy_counts_due(now=None):
    """True when fetch_spy_counts should run this cycle. Logs the skip otherwise."""
    now = time.time() if now is None else now
    reason = _spy_counts_busy_reason(now)
    if reason is None:
        age = now - int(_load_spy_counts().get("lastUpdated", 0) or 0)
        logger.debug(lm("espionage_spy_counts_quiet",
                        age=lm_int(int(age // 60)),
                        next=lm_int(max(0, int((SPY_COUNTS_QUIET_SECS - age) // 60)))))
        return False
    return True


# ── Public: fetch spy counts for all cities ───────────────────────────────────

def fetch_spy_counts(session):
    """
    Fetch spy counts from the safehouse view for every city that has a safehouse.
    Reads safehouse position from own_cities.json (written by empire_collector).
    Saves results to spy_counts.json.
    """
    try:
        with open(OWN_CITIES_PATH) as f:
            cities = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        logger.warning(lm("espionage_own_cities_missing"))
        return

    results = {}
    first = True
    for city in cities:
        city_id   = str(city.get("cityId", ""))
        city_name = city.get("name", "")
        position  = city.get("safehousePosition")

        if position is None:
            logger.info(lm("espionage_no_safehouse", city=city_name))
            continue

        if not first:
            delay = random.randint(5, 15)
            logger.debug(lm("espionage_wait_before_safehouse", secs=lm_int(delay), city=city_name))
            time.sleep(delay)
        else:
            time.sleep(random.randint(3, 8))
        first = False

        counts, html_content = _fetch_city_spy_counts(session, city_id, city_name, position)
        if counts is None:
            counts = {"cityName": city_name, "available": None, "inDefense": None,
                      "inTraining": None, "deployed": None, "trainable": None}
        else:
            active = _parse_active_spy_missions(html_content)
            if active:
                _sync_active_spy_missions(active, city_id)
        logger.debug(lm("espionage_safehouse_counts",
                        city=city_name, defense=counts.get("inDefense"),
                        deployed=counts.get("deployed"), training=counts.get("inTraining")))
        results[city_id] = counts

    data = {"lastUpdated": int(time.time()), "byCityId": results}
    _save_spy_counts(data)
    tot_dep = sum(int(c.get("deployed") or 0) for c in results.values())
    tot_def = sum(int(c.get("inDefense") or 0) for c in results.values())
    logger.info(lm("espionage_safehouses_summary",
                   deployed=lm_int(tot_dep), defense=lm_int(tot_def), cities=lm_int(len(results))))


# ── In-field count (fallback when spy_counts.json is stale) ──────────────────

def count_in_field_by_city():
    """Return {city_id_str: num_agents} for all TRAVELING missions."""
    data = _load_missions()
    counts: dict[str, int] = {}
    for m in data.get("missions", []):
        if m.get("state") == "TRAVELING":
            cid = str(m.get("originCityId", ""))
            counts[cid] = counts.get(cid, 0) + m.get("numAgents", 0)
    return counts


# ── Public API ────────────────────────────────────────────────────────────────

def get_missions():
    return _load_missions()


def has_pending_dispatch():
    """Return True if Flask queued at least one spy dispatch."""
    try:
        return bool(_dispatch_queue_items())
    except Exception:
        return False


def process_dispatch_queue(session):
    """
    Called from smart_sleep. Dispatches all pending spy missions.
    Does a safehouse pre-check (if position data is available) to verify
    there are enough agents before sending.
    """
    settings = _load_espionage_settings()
    if not settings.get("processingEnabled", True):
        logger.info(lm("espionage_processing_disabled"))
        return
    pending = _dispatch_queue_items()
    if not pending:
        return

    # Load cached spy counts for pre-check
    spy_data = _load_spy_counts().get("byCityId", {})

    for i, item in enumerate(pending):
        if i > 0:
            delay = random.randint(15, 35)
            logger.debug(lm("espionage_wait_before_dispatch", secs=lm_int(delay)))
            time.sleep(delay)

        # Each item is removed as soon as it has been handled — whatever happened to it. The
        # removal used to come after the whole batch: one malformed item (no originCityId /
        # islandId) raised before it, nothing was removed and the queue never drained again.
        try:
            spy_data = _dispatch_item(session, item, spy_data)
        except Exception as exc:
            logger.error(lm("espionage_dispatch_item_invalid", item=item), exc_info=True)
            try:
                _append_failed_mission(item, lm("espionage_err_dispatch_exception", error=exc))
            except Exception:
                pass
        finally:
            try:
                from db_manager import queue_remove
                queue_remove(SPY_DISPATCH_QUEUE, [item.get("id")])
            except Exception:
                logger.error(lm("espionage_dispatch_item_remove_failed"), exc_info=True)


def _dispatch_item(session, item, spy_data):
    """Handle one spy_dispatch queue item. Returns the (possibly reloaded) spy-count cache."""
    origin_id  = str(item["originCityId"])
    num_agents = int(item.get("numAgents", 1))

    # Verificar se já há espião em trânsito ou à espera nesta cidade-alvo
    target_cid = str(item["targetCityId"])
    active_missions = _load_missions().get("missions", [])
    already_active = any(
        m.get("state") in ("TRAVELING", "WAITING_AT_CITY")
        and str(m.get("targetCityId", "")) == target_cid
        for m in active_missions
    )
    if already_active:
        logger.info(lm("espionage_spy_already_active",
                       player=item["targetPlayerName"], city=item["targetCityName"]))
        return spy_data

    # Reactivation guard: never send spies to a target whose owner is active again.
    # The cached world scan can be stale, so we confirm live (island view) right before
    # dispatch — the same check the farm runs before every action (_confirm_inactive).
    # An active owner just captures the spies (as happened with Willesden Green on
    # 2026-10-30). Only a CONFIRMED-active/vacation verdict blocks; True or an
    # inconclusive None (fetch failed / not scanned) falls through and still dispatches.
    island_id = str(item.get("islandId") or "")
    if island_id:
        try:
            from farm_manager import _confirm_inactive
            confirmed = _confirm_inactive(session, {
                "target_city_id":   target_cid,
                "island_id":        island_id,
                "target_city_name": item.get("targetCityName", ""),
                "target_player":    item.get("targetPlayerName", ""),
            })
        except Exception:
            logger.warning(lm("espionage_inactivity_check_failed",
                              city=item.get("targetCityName", target_cid)), exc_info=True)
            confirmed = None
        if confirmed is False or confirmed == "vacation":
            reason = (lm("espionage_err_vacation") if confirmed == "vacation"
                      else lm("espionage_err_not_inactive"))
            logger.warning(lm("espionage_dispatch_cancelled",
                              player=item["targetPlayerName"], city=item["targetCityName"],
                              reason=reason))
            _append_failed_mission(item, reason,
                                   "vacation" if confirmed == "vacation" else "active")
            return spy_data

    # Pre-check: inDefense = espiões na cidade, disponíveis para dispatch.
    # available pode ser None se o parser não o calculou — usar inDefense como fallback.
    city_counts  = spy_data.get(origin_id, {})
    in_defense   = city_counts.get("inDefense")
    available    = city_counts.get("available")
    dispatchable = in_defense if in_defense is not None else available
    if dispatchable is not None and dispatchable < num_agents:
        if dispatchable >= 1:
            # Envia com os que houver em vez de falhar a missão inteira.
            logger.info(lm("espionage_dispatch_fewer_agents",
                           player=item["targetPlayerName"], city=item["targetCityName"],
                           requested=lm_int(num_agents), available=lm_int(dispatchable),
                           sending=lm_int(dispatchable)))
            num_agents = dispatchable
        else:
            error = lm("espionage_err_not_enough_spies", available=dispatchable, requested=num_agents)
            logger.warning(lm("espionage_precheck_failed",
                              player=item["targetPlayerName"], error=error))
            _append_failed_mission(item, error)
            return spy_data

    ok, result = _dispatch_spy(
        session,
        origin_city_id=origin_id,
        target_city_id=item["targetCityId"],
        target_island_id=item["islandId"],
        target_player_name=item["targetPlayerName"],
        target_city_name=item["targetCityName"],
        island_x=item["islandX"],
        island_y=item["islandY"],
        num_agents=num_agents,
        num_decoys=item.get("numDecoys", 0),
        fast=bool(item.get("fast")),
        need_garrison=bool(item.get("needGarrison", True)),
        need_movements=bool(item.get("needMovements", False)),
        need_warehouse=bool(item.get("needWarehouse", True)),
    )
    if ok:
        # Decrementar em memória para que o pre-check funcione correctamente
        # nos dispatches seguintes da mesma batch (spy_data carregado uma vez)
        entry = spy_data.setdefault(origin_id, {})
        for key in ("inDefense", "available"):
            if entry.get(key) is not None:
                entry[key] = max(0, entry[key] - num_agents)
    else:
        _append_failed_mission(item, result)
        logger.warning(lm("espionage_dispatch_failed_saved",
                          player=item["targetPlayerName"], result=result))
        # type=11 = sem espiões; actualizar cache em disco e em memória
        if "type=10" not in result and "11" in result:
            counts_data = _load_spy_counts()
            entry = counts_data.setdefault("byCityId", {}).setdefault(origin_id, {})
            entry["inDefense"] = 0
            entry["available"] = 0
            _save_spy_counts(counts_data)
            spy_data = counts_data["byCityId"]
            logger.info(lm("espionage_spy_counts_invalidated", city_id=origin_id))
    return spy_data


def _append_failed_mission(item, error, fail_kind=None):
    """Record a mission that never left. `fail_kind` names a failure that says something about
    the TARGET rather than about us ("vacation", "active"): the targets tab hides the row until
    a newer world scan reads the city as inactive again."""
    failed = {
        "originCityId":     str(item["originCityId"]),
        "targetCityId":     str(item["targetCityId"]),
        "targetIslandId":   str(item["islandId"]),
        "targetPlayerName": item["targetPlayerName"],
        "targetCityName":   item["targetCityName"],
        "islandX":          item["islandX"],
        "islandY":          item["islandY"],
        "numAgents":        item.get("numAgents", 1),
        "state":            "FAILED",
        "error":            error,
        "dispatchedAt":     int(time.time()),
        "arrivedAt":        None,
        "executeAfter":     None,
        "missionType":      None,
        "result":           None,
    }
    if fail_kind:
        failed["failKind"] = fail_kind
    data = _load_missions()
    data["missions"].append(failed)
    _save_missions(data)


def _dispatch_spy(session, origin_city_id, target_city_id, target_island_id,
                  target_player_name, target_city_name, island_x, island_y,
                  num_agents=1, num_decoys=0, fast=False, need_garrison=True,
                  need_movements=False, need_warehouse=True):
    """
    Dispatch spies from origin_city_id to target_city_id.
    `fast` (farm re-scouts): execute warehouse/garrison back-to-back with second-scale
    delays instead of the 5-15 min anti-detection wait — a human farming a known target
    does exactly this. `need_garrison=False` stops after the warehouse inspection (farm
    re-scout of a safe target: an inactive owner can't garrison troops/fleet, so only the
    loot matters). Returns (True, mission_dict) on success, (False, error_str).
    """
    import ikabot.config as ikabot_config

    # Mudar para a cidade de origem antes do dispatch (estabelece contexto de sessão)
    try:
        session.post(params={
            "action":          "header",
            "function":        "changeCurrentCity",
            "actionRequest":   ikabot_config.actionRequest,
            "oldView":         "city",
            "cityId":          str(origin_city_id),
            "backgroundView":  "city",
            "currentCityId":   str(origin_city_id),
            "ajax":            "1",
        })
        time.sleep(random.randint(2, 5))
    except Exception:
        pass

    params = {
        "action": "Espionage",
        "function": "sendSpy",
        "tab": "tabSafehouse",
        "destinationCityId": target_city_id,
        "cityId": origin_city_id,
        "islandId": target_island_id,
        "backgroundView": "city",
        "currentCityId": origin_city_id,
        "templateView": "sendSpy",
        "actionRequest": ikabot_config.actionRequest,
        "ajax": 1,
        f"spies[{origin_city_id}][agents]": num_agents,
        f"spies[{origin_city_id}][decoys]": num_decoys,
    }

    try:
        resp = session.post(params=params)
        resp_data = json.loads(resp, strict=False)

        success = False
        for entry in resp_data:
            if isinstance(entry, list) and entry[0] == "provideFeedback":
                feedback = entry[1]
                if isinstance(feedback, list):
                    for fb in feedback:
                        if isinstance(fb, dict) and fb.get("type") == 10:
                            success = True
                            break
        if not success:
            feedback_types, feedback_texts = [], []
            for entry in resp_data:
                if isinstance(entry, list) and entry[0] == "provideFeedback":
                    fb_list = entry[1] if isinstance(entry[1], list) else [entry[1]]
                    feedback_types = [fb.get("type") if isinstance(fb, dict) else fb for fb in fb_list]
                    feedback_texts = [_strip_tags(str(fb.get("text") or fb.get("locakey") or ""))
                                      for fb in fb_list if isinstance(fb, dict)]
            # The game's reason lives in provideFeedback[].text — the raw response starts with a
            # long updateGlobalData blob, so a truncated raw dump never reached it (we spent days
            # seeing only "types=[11, 11]" with no reason).
            reason = " | ".join(t for t in feedback_texts if t) or lm("espionage_err_no_text")
            logger.warning(lm("espionage_dispatch_failed",
                              player=target_player_name, city=target_city_name,
                              types=feedback_types, reason=reason))
            return False, lm("espionage_err_dispatch_rejected", types=feedback_types, reason=reason)
    except Exception as e:
        logger.error(lm("espionage_dispatch_exception", error=e))
        return False, str(e)

    safehouse_pos = None
    try:
        with open(OWN_CITIES_PATH) as f:
            _cities = json.load(f)
        for _c in _cities:
            if str(_c.get("cityId")) == str(origin_city_id):
                safehouse_pos = _c.get("safehousePosition")
                break
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    mission = {
        "originCityId":      str(origin_city_id),
        "targetCityId":      str(target_city_id),
        "targetIslandId":    str(target_island_id),
        "targetPlayerName":  target_player_name,
        "targetCityName":    target_city_name,
        "islandX":           island_x,
        "islandY":           island_y,
        "numAgents":         num_agents,
        "state":             "TRAVELING",
        "fast":              bool(fast),
        "needGarrison":      bool(need_garrison) or bool(need_movements),
        "needMovements":     bool(need_movements),
        "needWarehouse":     bool(need_warehouse) or not (need_garrison or need_movements),
        "safehousePosition": safehouse_pos,
        "spySessionId":      None,
        "dispatchedAt":      int(time.time()),
        "arrivedAt":         None,
        "executeAfter":      None,
        "executedAt":        None,
        "missionType":       None,
        "result":            None,
    }

    # Fetch missions view immediately to read the arrival countdown
    if safehouse_pos is not None:
        try:
            time.sleep(random.randint(3, 7))
            _, missions_html = _fetch_spy_missions_view(
                session, origin_city_id, target_city_id, safehouse_pos)
            countdown_secs = _parse_arrival_countdown(missions_html)
            if countdown_secs is not None:
                arrival_ts = int(time.time()) + countdown_secs
                jitter = random.randint(30, 90) if fast else random.randint(5, 15) * 60
                mission["executeAfter"] = arrival_ts + jitter
                logger.info(lm("espionage_arrival_eta",
                               city=target_city_name, mins=lm_int(countdown_secs // 60),
                               total_mins=lm_int((countdown_secs + jitter) // 60)))
            else:
                logger.debug(lm("espionage_countdown_not_found"))
        except Exception as e:
            logger.debug(lm("espionage_post_dispatch_fetch_failed", error=e))

    data = _load_missions()
    data["missions"].append(mission)
    _save_missions(data)

    logger.info(lm("espionage_dispatched",
                   n=lm_int(num_agents), player=target_player_name, city=target_city_name))
    return True, mission


# ── Phase 2: spy state machine helpers ───────────────────────────────────────

def _get_city_safehouse_position(city_id):
    try:
        with open(OWN_CITIES_PATH) as f:
            cities = json.load(f)
        for c in cities:
            if str(c.get("cityId")) == str(city_id):
                return c.get("safehousePosition")
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return None


def _fetch_spy_missions_view(session, origin_city_id, target_city_id, position):
    """
    GET view=spyMissions for origin→target.
    Returns (spy_count, html) where spy_count = agents from origin waiting at target.
    Returns (None, None) on error.
    """
    import ikabot.config as ikabot_config
    url = (
        f"view=spyMissions&targetCityId={target_city_id}&position={position}"
        f"&activeTab=tabSafehouse&backgroundView=city&currentCityId={origin_city_id}"
        f"&templateView=safehouse&actionRequest={ikabot_config.actionRequest}&ajax=1"
    )
    try:
        resp = session.get(url)
        resp_data = json.loads(resp, strict=False)
    except Exception as e:
        logger.error(lm("espionage_spy_missions_get_failed",
                        origin=origin_city_id, target=target_city_id, error=e))
        return None, None

    html = ""
    for entry in resp_data:
        if isinstance(entry, list) and entry[0] == "changeView":
            inner = entry[1]
            if isinstance(inner, list) and len(inner) > 1 and isinstance(inner[1], str):
                html = inner[1]
            break

    try:
        params = _parse_view_params(resp_data)
        key = (str(origin_city_id), str(target_city_id))
        if params:
            _view_params[key] = params
        else:
            _view_params.pop(key, None)
    except Exception:
        logger.debug(lm("espionage_mission_params_unreadable"), exc_info=True)

    spy_count = 0
    for entry in resp_data:
        if isinstance(entry, list) and entry[0] == "updateTemplateData":
            td = entry[1]
            if isinstance(td, dict):
                val = td.get(f"js_spyCount_{origin_city_id}")
                if val is not None:
                    try:
                        spy_count = int(str(val))
                    except (ValueError, TypeError):
                        pass
            break

    return spy_count, html






# Game's own text for the last executeMission rejection (read right after the call).
_last_execute_feedback = ""

# The game's anti-cheat answer ("Foi detectada uma tentativa de fazer batota! O endereço de IP e
# ID de Jogador foi registada!") comes back as a plain type=11 when a form carries a value the UI
# could never send — e.g. more agents than are stationed (25/11: 4 agents asked, 1 there, six
# flags in a morning). Matched on the text: the feedback carries no locakey.
_CHEAT_FLAG_MARKERS = ("batota", "cheat")


def _is_cheat_flag(feedback_text):
    t = str(feedback_text or "").lower()
    return any(k in t for k in _CHEAT_FLAG_MARKERS)


# ── Agents and decoys from the game's own odds ───────────────────────────────────
# The spyMissions view ships the numbers its mission window uses (updateTemplateData.load_js
# params): the target's free spies, city level, safehouse level, inactivity, and per mission
# riskBefore / riskPerSpy / successChance / decoy cost. spy_odds() is the window's script, line
# for line (the game's spy-missions JS), so the bot sees exactly the odds a player sees.
# Kept per (origin, target) from the last view fetch — every leg fetches it right before
# executing, so planning costs no extra request.
_view_params = {}

# Decoy cost resource ids (missionData[...]["301"] = {resource id: amount per decoy}).
_DECOY_RESOURCE_NAMES = {0: "Wood", 1: "Wine", 2: "Marble", 3: "Crystal", 4: "Sulfur"}
_DECOY_GOLD_FLOOR = 50000          # never spend gold on decoys below this
_DECOY_WINE_HOURS = 24             # keep a day of the origin's wine consumption


def _parse_view_params(resp_data):
    """The mission window's parameters from a spyMissions response, or None."""
    for entry in resp_data or []:
        if not (isinstance(entry, list) and len(entry) > 1 and entry[0] == "updateTemplateData"):
            continue
        td = entry[1] if isinstance(entry[1], dict) else {}
        loads = td.get("load_js")
        for lj in (loads if isinstance(loads, list) else [loads]):
            if not isinstance(lj, dict) or not lj.get("params"):
                continue
            try:
                p = json.loads(lj["params"]) if isinstance(lj["params"], str) else lj["params"]
            except (ValueError, TypeError):
                continue
            if isinstance(p, dict) and isinstance(p.get("missionData"), dict):
                return p
    return None


def spy_odds(params, mission_type, agents, decoys=0):
    """(success %, discovery risk %) for `agents` + `decoys` on one mission — the game's own
    formula from the mission window. None if the view carried no data for this mission."""
    md = (params or {}).get("missionData", {}).get(str(mission_type))
    if not isinstance(md, dict) or "successChance" not in md:
        return None

    def c(key, default):
        try:
            return float(params.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    min_chance, max_chance = c("cEspionageMinChance", 5), c("cEspionageMaxChance", 95)
    basic = c("targetFreeSpies", 0) * 5 - c("targetCityLevel", 0) * 2
    mission_risk = basic + float(md.get("riskBefore", 0)) + c("remainingRisk", 0)
    minimum_risk = max(min_chance, agents * float(md.get("riskPerSpy", 0)))
    if params.get("isTargetInactive"):
        mission_risk /= c("cSpyRiskReductionFactorInactivity", 10)
        minimum_risk /= c("cSpyRiskReductionFactorInactivity", 10)
    elif c("targetSafehouseLevel", 1) == 0:
        mission_risk /= c("cSpyRiskReductionFactorNoSafehouse", 2)
        minimum_risk /= c("cSpyRiskReductionFactorNoSafehouse", 2)
    risk = min(max_chance, c("targetGovFactor", 0)
               + max(minimum_risk, mission_risk - decoys * c("cEspionageDecoyRiskREduction", 10)))
    chance = min(round((1.0 - (1.0 - float(md["successChance"]) / 100.0) ** agents) * 100),
                 c("cEspionageMaxSuccessChance", 99))
    success = min(max_chance, max(min_chance, (100 - risk) * chance / 100)) if agents > 0 else 0
    return success, risk


def plan_spy_loadout(params, mission_type, stationed, target_success=90, max_decoys=2):
    """(agents, decoys, success, risk) for one mission with `stationed` spies at the target.
    Agents and decoys come out of the same stationed pool. The smallest loadout (fewest spies,
    then fewest decoys) that reaches `target_success`; if none does, the best success the pool
    allows. None when the odds are unknown."""
    if stationed < 1 or spy_odds(params, mission_type, 1) is None:
        return None
    best_hit = best_any = None
    for d in range(0, max(0, min(max_decoys, stationed - 1)) + 1):
        for n in range(1, stationed - d + 1):
            success, risk = spy_odds(params, mission_type, n, d)
            cand = (n, d, success, risk)
            if success >= target_success:
                if best_hit is None or (n + d, d) < (best_hit[0] + best_hit[1], best_hit[1]):
                    best_hit = cand
                break   # more agents with the same decoys only costs more
            if best_any is None or (success, -(n + d)) > (best_any[2], -(best_any[0] + best_any[1])):
                best_any = cand
    return best_hit or best_any


def _decoys_affordable(origin_id, params, mission_type, wanted):
    """How many of `wanted` decoys the origin can pay for (gold is global; goods come from the
    origin). Unknown resources → 0: a decoy the game can't charge is a rejected mission."""
    if wanted <= 0:
        return 0
    md = (params or {}).get("missionData", {}).get(str(mission_type)) or {}
    cost = md.get(str((params or {}).get("cEspionageDecoy", 301))) or {}
    if not isinstance(cost, dict) or not cost:
        return 0
    try:
        gold_id = int(params.get("cGold", 5))
        with open(OWN_CITIES_PATH) as f:
            name = next((c.get("name") for c in json.load(f)
                         if str(c.get("cityId")) == str(origin_id)), None)
        with open(os.path.join(LOGS_DIR, "resources.json")) as f:
            res = json.load(f).get(name) or {}
        with open(os.path.join(LOGS_DIR, "statusSummary.json")) as f:
            gold = int(((json.load(f).get("gold") or {}).get("total")) or 0)
    except Exception:
        return 0
    n = wanted
    for rid, per in cost.items():
        per = int(per or 0)
        if per <= 0:
            continue
        rid = int(rid)
        if rid == gold_id:
            spare = gold - _DECOY_GOLD_FLOOR
        else:
            have = int(res.get(_DECOY_RESOURCE_NAMES.get(rid, ""), 0) or 0)
            spare = have - (int(res.get("wineConsumptionPerHour", 0) or 0) * _DECOY_WINE_HOURS
                            if rid == 1 else 0)
        n = min(n, max(0, spare) // per)
    return n


# Decoy costs when no view of the origin has been read yet (the spyMissions view carries the
# real ones): warehouse 100 gold, garrison 70 wine, movements 100 sulfur.
_DEFAULT_DECOY_PARAMS = {
    "cGold": 5, "cEspionageDecoy": 301,
    "missionData": {"5": {"301": {"5": 100}}, "6": {"301": {"1": 70}}, "7": {"301": {"4": 100}}},
}


def decoys_affordable(origin_id, mission_type, wanted):
    """How many of `wanted` decoys `origin_id` can pay for on `mission_type`, with the costs of
    the last view read from that origin (or the known defaults). No request."""
    params = next((p for (o, _t), p in _view_params.items() if o == str(origin_id)
                   and str(mission_type) in (p.get("missionData") or {})), None)
    return _decoys_affordable(origin_id, params or _DEFAULT_DECOY_PARAMS, mission_type, wanted)


_LEG_KEYS = {"armazém": "espionage_leg_warehouse", "guarnição": "espionage_leg_garrison",
             "movimentos": "espionage_leg_movements"}


def _leg_label(leg):
    """The mission leg's name in the log language, for the log and the cheat-flag alert. The
    leg values themselves (Portuguese ids) stay as they are."""
    key = _LEG_KEYS.get(leg)
    return lm(key) if key else leg


def _mission_loadout(m, spy_count, mission_type, leg):
    """(agents, decoys, success %) for this leg. Never more spies than the game says are
    stationed (spy_count = the slider max) — asking for more is what it flags as cheating.
    With the view's odds, the smallest loadout reaching the target success (decoys only if the
    origin can pay for them), and the plan is kept on the mission (legOdds) so a re-run can
    tell whether a smaller pool would do worse; without odds, the mission's agents capped to
    what is there and success None."""
    want = max(1, int(m.get("numAgents") or 1))
    params = _view_params.get((str(m.get("originCityId")), str(m.get("targetCityId"))))
    plan = None
    if params and spy_count > 0:
        settings = _load_espionage_settings()
        max_decoys = _decoys_affordable(m.get("originCityId"), params, mission_type,
                                        int(settings.get("spyMaxDecoys", 2)))
        plan = plan_spy_loadout(params, mission_type, spy_count,
                                int(settings.get("spyTargetSuccess", 90)), max_decoys)
    if plan:
        agents, decoys, success, risk = plan
        logger.info(lm("espionage_loadout",
                       city=m.get("targetCityName", "?"), leg=_leg_label(leg), agents=lm_int(agents),
                       decoys=lm("espionage_decoys", n=lm_int(decoys)) if decoys else "",
                       success=lm_int(round(success)), risk=risk, stationed=lm_int(spy_count)))
        odds = dict(m.get("legOdds") or {})
        odds[str(mission_type)] = {"success": round(success), "stationed": int(spy_count)}
        m["legOdds"] = odds
        return agents, decoys, success
    if spy_count >= want:
        return want, 0, None
    logger.warning(lm("espionage_loadout_capped",
                      city=m.get("targetCityName", "?"), leg=_leg_label(leg), agents=lm_int(spy_count),
                      wanted=lm_int(want), stationed=lm_int(spy_count)))
    return spy_count, 0, None


def _alert_cheat_flag(m, leg):
    try:
        from telegram_notifier import notify_game_cheat_flag
        # The notifier has no lm(): translate the leg id here (#64).
        notify_game_cheat_flag(m.get("targetCityName", "?"), _leg_label(leg), _last_execute_feedback)
    except Exception:
        pass


def _execute_spy_mission(session, origin_city_id, target_city_id, position,
                         spy_session_id, num_agents, mission_type, num_decoys=0):
    """POST executeMission. Returns (ok, reason):
      (True,  "ok")          provideFeedback type=10 — the mission ran.
      (False, "rejected")    a provideFeedback came back but not type=10 (e.g. type=11):
                             a real server rejection that may be transient → worth a retry.
      (False, "no_feedback") the server only re-rendered the tab with no provideFeedback at
                             all — the mission silently did NOT run (spy busy / nothing to
                             inspect at a city being attacked). Retrying the identical call
                             almost never helps (seen live: 3 retries all no-op'd).
      (False, "exception")   the request or parse blew up."""
    import ikabot.config as ikabot_config
    params = {
        "action":           "Espionage",
        "function":         "executeMission",
        "tab":              "tabSafehouse",
        "targetCity":       target_city_id,
        "cityId":           origin_city_id,
        "islandId":         origin_city_id,
        "mission":          mission_type,
        f"spies[{origin_city_id}][agents]":  num_agents,
        f"spies[{origin_city_id}][decoys]":  num_decoys,
        "payCityId":        origin_city_id,
        "position":         position,
        "targetCityId":     target_city_id,
        "activeTab":        "tabSafehouse",
        "backgroundView":   "city",
        "currentCityId":    origin_city_id,
        "templateView":     "spyMissions",
        "actionRequest":    ikabot_config.actionRequest,
        "ajax":             1,
    }
    if spy_session_id:
        params["spy"] = spy_session_id

    try:
        resp = session.post(params=params)
        resp_data = json.loads(resp, strict=False)

        global _last_execute_feedback
        _last_execute_feedback = ""
        saw_feedback = False
        types, texts = [], []
        for entry in resp_data:
            if isinstance(entry, list) and entry[0] == "provideFeedback":
                saw_feedback = True
                fb_list = entry[1] if isinstance(entry[1], list) else [entry[1]]
                for fb in fb_list:
                    if isinstance(fb, dict):
                        if fb.get("type") == 10:
                            return True, "ok"
                        types.append(fb.get("type"))
                        texts.append(_strip_tags(str(fb.get("text") or fb.get("locakey") or "")))
        if saw_feedback:
            # The reason is in provideFeedback[].text; the raw response opens with a long
            # updateGlobalData blob, so the old raw[:300] dump never reached it.
            _last_execute_feedback = " | ".join(t for t in texts if t) or "sem texto"
            save_capture("spy_execute_rejected.json", resp)
            if _is_cheat_flag(_last_execute_feedback):
                # The game logs IP + player id for this one: never retry the same call.
                logger.error(lm("espionage_execute_cheating",
                                mission=lm_int(mission_type), agents=int(num_agents or 0),
                                feedback=_last_execute_feedback))
                return False, "cheat_flag"
            logger.warning(lm("espionage_execute_rejected",
                              mission=lm_int(mission_type), types=types,
                              reason=_last_execute_feedback))
            return False, "rejected"
        logger.warning(lm("espionage_execute_no_feedback",
                          mission=lm_int(mission_type), raw=resp[:300]))
        return False, "no_feedback"
    except Exception as e:
        logger.error(lm("espionage_execute_exception", error=e))
        return False, "exception"








# ── Report baseline (P13.1): tie a report to the execution that produced it ───────
# Reports used to be stamped reportedAt = parse time (now the game's own date, with readAt
# for the parse time), and the collectors used to take the NEWEST report of the target city that had a resources / troops table. So
# when a new report was missing or had failed (no table), the PREVIOUS scout's report was
# adopted as if it were fresh — an old "clean port" read as current, invisibly to every
# freshness guard downstream. Report ids come from one game-wide increasing sequence, so the
# highest id seen at any parse BEFORE an executeMission is a lower bound: only reports with a
# greater id can have been produced by that execution. Each leg stores that bound when it
# executes and its collector ignores anything at or below it.
REPORT_STATE_PATH = os.path.join(LOGS_DIR, "spy_report_state.json")
_REPORT_BASELINE_MAX_AGE = 10 * 60   # re-read the tab before executing if our last look is older
_report_state = {"max": None, "at": 0, "loaded": False, "lossMax": None}


def _load_report_state():
    if _report_state["loaded"]:
        return
    _report_state["loaded"] = True
    try:
        with open(REPORT_STATE_PATH) as f:
            d = json.load(f)
        _report_state["max"] = int(d["max"]) if d.get("max") is not None else None
        _report_state["at"] = int(d.get("at", 0) or 0)
        _report_state["lossMax"] = int(d["lossMax"]) if d.get("lossMax") is not None else None
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
        pass


def _save_report_state():
    try:
        atomic_write_json(REPORT_STATE_PATH, {"max": _report_state["max"], "at": _report_state["at"],
                                              "lossMax": _report_state.get("lossMax")})
    except Exception:
        pass


def _alert_agent_losses(reports):
    """Tell the operator about agents lost, with the game's own numbers (P13.64). Every
    report states lost/sent — including the "report back" one written when spies come home,
    which no collector reads (Corinto: 1 of 4 lost on the way back, unnoticed). Each report is
    announced once: the highest id already announced is kept in the report state. The first
    look only sets that mark, so old reports are not announced after the fact. A failed
    mission that lost EVERY agent is left to the mission-failure alert."""
    _load_report_state()
    ids = sorted((int(r) for r in reports if str(r).isdigit()))
    if not ids:
        return
    mark = _report_state.get("lossMax")
    if mark is not None:
        for rid in ids:
            if rid <= mark:
                continue
            r = reports.get(str(rid)) or reports.get(rid) or {}
            lost, sent = r.get("lostAgents"), r.get("sentAgents")
            if not lost or not sent or (r.get("failed") and lost >= sent):
                continue
            logger.warning(lm("espionage_agents_lost_report",
                              city=r.get("targetCityName") or "?", lost=lm_int(lost),
                              sent=lm_int(sent), subject=r.get("subject") or ""))
            try:
                from telegram_notifier import notify_spy_agents_lost
                notify_spy_agents_lost(r.get("targetCityName") or "?", r.get("targetOwner") or "",
                                       int(lost), int(sent), r.get("subject") or "")
            except Exception:
                pass
    if mark is None or ids[-1] > mark:
        _report_state["lossMax"] = ids[-1]
        _save_report_state()


def _note_report_ids(report_ids):
    """Record that the reports tab was just read and the highest report id it held."""
    _load_report_state()
    ids = []
    for r in report_ids or ():
        try:
            ids.append(int(r))
        except (TypeError, ValueError):
            pass
    cur = _report_state["max"]
    top = max(ids) if ids else None
    if top is not None and (cur is None or top > cur):
        _report_state["max"] = top
    elif cur is None:
        _report_state["max"] = 0          # tab read, no reports at all → everything later is new
    _report_state["at"] = int(time.time())
    _save_report_state()


def _report_baseline(session, origin_city_id, position):
    """Highest report id known to exist right now — call it just BEFORE an executeMission.
    Re-reads the reports tab first when we have never looked or our last look is stale, so
    a report that appeared in between (e.g. scouted by hand in-game) can't pass as this
    execution's. None only if the tab could not be read at all (collector then falls back
    to the legacy 'newest report' behaviour rather than stalling the mission)."""
    _load_report_state()
    if _report_state["max"] is None or time.time() - _report_state["at"] > _REPORT_BASELINE_MAX_AGE:
        time.sleep(random.randint(3, 8))
        html = _fetch_reports_html(session, origin_city_id, position)
        if html:
            _note_report_ids(split_report_chunks(html).keys())
    return _report_state["max"]


# A leg whose report is not in the tab yet used to be re-polled on every spy step (≥15s
# apart): a mission that had FAILED in the game — no resources table, so never matched —
# was polled ~180 times an hour for two hours (seen in the first hour of request accounting,
# 14/11: 186 safehouse views in one hour for two stuck missions). Back off instead.
_COLLECT_BACKOFF = (30, 60, 120, 240, 480, 600)


def _collect_later(missions, i, key, now):
    """Push mission i's collect time `key` forward, a little further after every miss."""
    misses = int(missions[i].get("collectMisses", 0) or 0)
    missions[i]["collectMisses"] = misses + 1
    missions[i][key] = now + _COLLECT_BACKOFF[min(misses, len(_COLLECT_BACKOFF) - 1)]


def _report_is_for(report, m):
    """True if a parsed report is about mission m's target city."""
    target_cid = str(m.get("targetCityId", ""))
    report_cid = report.get("targetCityId")
    if report_cid and target_cid:
        return str(report_cid) == target_cid
    target = (m.get("targetCityName") or "").strip().lower()
    found = (report.get("targetCityName") or "").strip().lower()
    return bool(target) and target == found


def _failed_report_for(reports, m, baseline):
    """The game's own "mission failed" report for mission m's current leg, or None.

    Only meaningful with a baseline: every report newer than it was produced after this leg
    executed, and the only mission run on that target since is this leg — so an explicit
    failure (result icon "Missão falhada!" / noReport body) for the city IS this leg failing.
    Arrival notices are not failures."""
    if baseline is None:
        return None
    for rid in sorted(reports.keys(), key=lambda x: int(x), reverse=True):
        if not _is_new_report(rid, baseline):
            break
        r = reports[rid]
        if r.get("failed") and not r.get("isArrival") and _report_is_for(r, m):
            return r
    return None


def _apply_agent_losses(mission, report):
    """Record the agents a mission lost, as the game's report states them (lost/sent), and
    shrink the mission's numAgents to the survivors — the next leg (and a later re-execution of
    the parked spies) must not ask for agents that are no longer there. Returns the number
    lost (0 when the report does not say)."""
    lost, sent = (report or {}).get("lostAgents"), (report or {}).get("sentAgents")
    if not sent or not lost or lost < 0:
        return 0
    lost = min(int(lost), int(sent))
    mission["lostAgents"] = int(mission.get("lostAgents", 0) or 0) + lost
    mission["numAgents"] = max(0, int(sent) - lost)
    logger.info(lm("espionage_agents_lost_left",
                   city=mission.get("targetCityName", "?"), lost=lm_int(lost), sent=lm_int(sent),
                   left=lm_int(mission["numAgents"])))
    return lost


def _failed_report_error(report):
    """Mission error text for a failed report. Says the spies are gone ONLY when the game
    says all of them were lost (lost == sent) — that wording is a spy-gone marker."""
    lost, sent = report.get("lostAgents"), report.get("sentAgents")
    if sent and lost is not None and lost >= sent:
        return lm("espionage_err_report_all_lost", lost=lm_int(lost), sent=lm_int(sent))
    if sent is not None and lost is not None:
        return lm("espionage_err_report_some_lost", lost=lm_int(lost), sent=lm_int(sent))
    return lm("espionage_err_report_no_data")


def _is_new_report(report_id, baseline):
    """True if the report can belong to an execution whose baseline is `baseline`."""
    if baseline is None:
        return True
    try:
        return int(report_id) > int(baseline)
    except (TypeError, ValueError):
        return False


_REPORT_PAGE_SIZE = 10    # the game lists 10 reports per page of the tab
_REPORT_MAX_PAGES = 3     # how far back a collector may page looking for its leg's report


def _fetch_reports_page(session, origin_city_id, position, offset=0):
    """GET one page of the safehouse reports tab and return its raw HTML (full content of
    every report on that page — warehouse, garrison AND movements). Empty string on failure."""
    import ikabot.config as ikabot_config
    paging = f"&offset={int(offset)}&sortBy=date&order=desc" if offset else ""
    url = (
        f"view=safehouse&activeTab=tabReports&cityId={origin_city_id}&position={position}"
        f"{paging}&backgroundView=city&currentCityId={origin_city_id}"
        f"&templateView=safehouse&actionRequest={ikabot_config.actionRequest}&ajax=1"
    )
    try:
        resp = session.get(url)
        resp_data = json.loads(resp, strict=False)
    except Exception as e:
        logger.error(lm("espionage_reports_tab_get_failed", error=e))
        return ""

    html = ""
    for entry in resp_data:
        if isinstance(entry, list) and entry[0] == "changeView":
            inner = entry[1]
            if isinstance(inner, list) and len(inner) > 1 and isinstance(inner[1], str):
                html = inner[1]
            break

    if not html:
        logger.warning(lm("espionage_reports_tab_no_html"))
    elif not offset:
        save_capture("spy_reports_tab.html", html)
    return html


def _has_next_reports_page(html, offset):
    """True if the page's paginator links to the page after `offset`."""
    import re
    wanted = int(offset) + _REPORT_PAGE_SIZE
    for m in re.finditer(r'class="paginator_link"[^>]*?href="[^"]*?offset=(\d+)', html or "", re.S):
        if int(m.group(1)) == wanted:
            return True
    return False


def _fetch_reports_html(session, origin_city_id, position, baseline=None):
    """HTML of the reports tab. The tab shows only 10 reports per page and a full scout
    writes 4-5 of them, so with two scouts running a leg's report can be pushed off the first
    page before it is collected. Given the leg's `baseline` (highest report id that existed
    before it executed), keep reading older pages while EVERY report seen so far is newer
    than it — i.e. until known territory is reached — up to _REPORT_MAX_PAGES. Without a
    baseline only the first page is read (nothing tells us where to stop)."""
    html = _fetch_reports_page(session, origin_city_id, position)
    if not html or baseline is None:
        return html
    try:
        floor = int(baseline)
    except (TypeError, ValueError):
        return html
    page, offset, pages = html, 0, 1
    while pages < _REPORT_MAX_PAGES:
        ids = [int(r) for r in split_report_chunks(page).keys()]
        if not ids or min(ids) <= floor or not _has_next_reports_page(page, offset):
            break
        offset += _REPORT_PAGE_SIZE
        time.sleep(random.randint(3, 8))
        page = _fetch_reports_page(session, origin_city_id, position, offset)
        if not page:
            break
        logger.debug(lm("espionage_reports_page_read", page=lm_int(pages + 1), baseline=baseline))
        html += page
        pages += 1
    return html


def _fetch_all_reports(session, origin_city_id, position, baseline=None):
    """
    GET the safehouse reports tab and return all parsed report data {report_id: data}.
    The page HTML already contains full content for every report (read and unread alike).
    `baseline` lets the fetch page back until that report id is reached.
    """
    html = _fetch_reports_html(session, origin_city_id, position, baseline=baseline)
    if not html:
        return {}
    reports = _parse_reports_from_html(html)
    _alert_agent_losses(reports)
    _note_report_ids(reports.keys())
    return reports


def _enemy_return_from_movements(html, city_name, now=None):
    """Read the enemy fleet's REAL return time from a spy-on-movements report, as an absolute
    epoch, or None if nothing relevant is seen. This replaces the fixed disperse_min guess for
    enemy_return_at (F4.b): the port is unsafe for unescorted troops once a defending fleet is
    back, so we want the SOONEST future arrival of a fleet coming INTO the target city.

    We only count inbound-to-defend movements (action contains 'voltar'/'defender'/'apoio') so
    our own attack waves ('Pilhar'/'Ocupar', which also show in the report) are never mistaken
    for the enemy fleet returning. The destination (the report's first column) must match the
    target city. Future arrivals only — a movement already landed is reflected by the garrison
    scout instead. Fail-safe: any parse problem yields None and the caller keeps its estimate."""
    if now is None:
        now = int(time.time())
    cn = (city_name or "").lower()
    _INBOUND = ("voltar", "defender", "apoio", "apoyo", "support", "return")
    best = None
    try:
        for m in parse_fleet_movements(html or ""):
            action = (m.get("action") or "").lower()
            if not any(k in action for k in _INBOUND):
                continue
            if cn and cn not in (m.get("target") or "").lower():
                continue
            arr = m.get("arrival")
            if arr and arr > now and (best is None or arr < best):
                best = arr
    except Exception:
        return None
    return best












# ── Phase 2: public state machine functions ───────────────────────────────────

# A spy reaches its target in minutes. One that is still not found in the safehouse after this much
# ACTIVE time (downtime is discounted) was caught or lost; waiting longer only leaves the farm
# target stuck in SPYING for hours (target C / target D / target E sat 4-9h on 07/11).
_SPY_ARRIVAL_TIMEOUT_SECS = 3 * 3600


def check_spy_arrivals(session):
    """TRAVELING → WAITING_AT_CITY for missions whose spy has arrived at target."""
    data = _load_missions()
    missions = data.get("missions", [])
    changed = False
    now = time.time()

    for i, m in enumerate(missions):
        if m.get("state") != "TRAVELING":
            continue

        execute_after = m.get("executeAfter")

        if execute_after:
            # Arrival time known from post-dispatch fetch — skip polling until close to execute time.
            # Check 2 min before execution to confirm spy is there and get session ID.
            if now < execute_after - 120:
                continue
        else:
            # No arrival time known — fall back to polling after minimum 20 min
            if now - m.get("dispatchedAt", 0) < 1200:
                continue

        origin_id = str(m["originCityId"])
        position = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
        if not position:
            continue

        time.sleep(random.randint(5, 15))
        spy_count, html = _fetch_spy_missions_view(session, origin_id, m["targetCityId"], position)

        if spy_count is None:
            continue

        countdown = _parse_arrival_countdown(html or "") if spy_count is not None else None
        if 0 < spy_count < max(1, int(m.get("numAgents") or 1)) and countdown:
            # Agents already there are an older pool from the same origin; ours are still
            # travelling — not arrived yet (25/11: executed early, game flagged it as cheating).
            jitter = random.randint(30, 90) if m.get("fast") else random.randint(5, 15) * 60
            missions[i]["executeAfter"] = int(now) + countdown + jitter
            logger.info(lm("espionage_old_agents_on_site",
                           city=m["targetCityName"], n=lm_int(spy_count),
                           mins=lm_int(countdown // 60)))
            changed = True
        elif spy_count > 0:
            spy_id = _parse_spy_session_id(html)
            missions[i]["state"] = "WAITING_AT_CITY"
            missions[i]["arrivedAt"] = int(now)
            missions[i]["safehousePosition"] = position
            missions[i]["spySessionId"] = spy_id
            # Keep existing executeAfter if already set (from post-dispatch fetch);
            # otherwise assign a fresh random delay now
            if not execute_after:
                offset = random.randint(30, 90) if m.get("fast") else random.randint(5, 15) * 60
                missions[i]["executeAfter"] = int(now) + offset
            logger.info(lm("espionage_spies_arrived",
                           city=m["targetCityName"], spy_id=spy_id,
                           mins=lm_int(max(0, (missions[i]["executeAfter"] - int(now)) // 60))))
            changed = True
        elif active_elapsed(m.get("dispatchedAt", 0), now) > _SPY_ARRIVAL_TIMEOUT_SECS:  # B7: discounts downtime
            missions[i]["state"] = "FAILED"
            missions[i]["error"] = lm("espionage_err_no_arrival")
            logger.warning(lm("espionage_no_arrival_failed", city=m["targetCityName"]))
            changed = True
        elif execute_after and now >= execute_after - 120:
            # Expected arrival time passed but spy not found — refresh countdown
            countdown = _parse_arrival_countdown(html or "")
            if countdown:
                new_eta = int(now) + countdown
                jitter = random.randint(30, 90) if m.get("fast") else random.randint(5, 15) * 60
                missions[i]["executeAfter"] = new_eta + jitter
                logger.info(lm("espionage_still_travelling",
                               city=m["targetCityName"],
                               mins=lm_int((new_eta + jitter - int(now)) // 60)))
                changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


# A confirmed-stationed spy (spy_count > 0) that hits a transient server rejection on
# executeMission is retried a few times before the mission is given up for dead, instead
# of being discarded to terminal FAILED on the first type=11 (which stranded the spy
# abroad and forced a fresh dispatch — see reexecute_stationed_spy / the GUI re-exec).
_WAREHOUSE_MAX_RETRIES = 3


# The safehouse view failing to load (network blip, bad JSON → spy_count None) is NOT the same
# as the view loading and showing 0 spies. Treating None as 0 declared a perfectly good
# stationed spy "detected", which is a spy-gone marker: the pool was never reused again and a
# "spies lost" alert went out (P13.6). A failed read is retried shortly; only after several
# in a row is the leg given up, with an error that does not claim the spies are gone.
_VIEW_FETCH_MAX_FAILS = 5


def _view_unreachable(missions, i, retry_key, now):
    """Count one failed safehouse read for mission i and reschedule its leg. Returns True
    while it should keep retrying, False once it has failed too many times in a row."""
    fails = int(missions[i].get("viewFailures", 0) or 0) + 1
    missions[i]["viewFailures"] = fails
    if fails >= _VIEW_FETCH_MAX_FAILS:
        missions[i]["viewFailures"] = 0
        return False
    wait = random.randint(60, 180)
    missions[i][retry_key] = now + wait
    logger.info(lm("espionage_view_not_loaded",
                   city=missions[i].get("targetCityName", "?"), fails=lm_int(fails),
                   max=lm_int(_VIEW_FETCH_MAX_FAILS), secs=lm_int(wait)))
    return True


def execute_waiting_missions(session):
    """WAITING_AT_CITY → EXECUTING: execute warehouse inspection after executeAfter."""
    data = _load_missions()
    missions = data.get("missions", [])
    changed = False
    now = int(time.time())

    for i, m in enumerate(missions):
        if m.get("state") != "WAITING_AT_CITY":
            continue
        if now < m.get("executeAfter", now + 1):
            continue

        if m.get("needWarehouse") is False and m.get("needGarrison", True):
            # Inactive fleet target with a known warehouse (the farm estimates it from its own
            # returns): only the garrison is read. No request here — the garrison leg fetches
            # the view itself.
            missions[i]["state"] = "WAITING_FOR_GARRISON"
            missions[i]["garrisonExecuteAfter"] = now
            missions[i]["garrisonExecutedAt"] = None
            missions[i]["garrisonResult"] = None
            logger.info(lm("espionage_warehouse_skipped", city=m["targetCityName"]))
            changed = True
            continue

        origin_id = str(m["originCityId"])
        position = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
        if not position:
            continue

        time.sleep(random.randint(10, 25))
        spy_count, html = _fetch_spy_missions_view(session, origin_id, m["targetCityId"], position)

        if spy_count is None:
            if not _view_unreachable(missions, i, "executeAfter", now):
                missions[i]["state"] = "FAILED"
                missions[i]["error"] = lm("espionage_err_view_unreachable",
                                          n=lm_int(_VIEW_FETCH_MAX_FAILS))
                logger.warning(lm("espionage_view_unreachable_failed",
                                  city=m["targetCityName"], n=lm_int(_VIEW_FETCH_MAX_FAILS)))
            changed = True
            continue
        missions[i]["viewFailures"] = 0
        if not spy_count:
            missions[i]["state"] = "FAILED"
            missions[i]["error"] = lm("espionage_err_spy_vanished")
            logger.warning(lm("espionage_spy_vanished", city=m["targetCityName"]))
            changed = True
            continue

        # Fewer stationed than sent while some are still on the way (an older survivor made the
        # mission look arrived): wait for the rest instead of running with the wrong count.
        want = max(1, int(m.get("numAgents") or 1))
        countdown = _parse_arrival_countdown(html or "") if spy_count < want else None
        if countdown:
            jitter = random.randint(30, 90) if m.get("fast") else random.randint(5, 15) * 60
            missions[i]["executeAfter"] = now + countdown + jitter
            logger.info(lm("espionage_waiting_for_agents",
                           city=m["targetCityName"], n=lm_int(spy_count), wanted=lm_int(want),
                           mins=lm_int(countdown // 60)))
            changed = True
            continue

        spy_id = _parse_spy_session_id(html) or m.get("spySessionId")
        missions[i]["reportBaselineId"] = _report_baseline(session, origin_id, position)

        time.sleep(random.randint(5, 15))
        agents, decoys, _success = _mission_loadout(m, spy_count, MISSION_WAREHOUSE, "armazém")
        ok, reason = _execute_spy_mission(
            session, origin_id, m["targetCityId"], position,
            spy_id, agents, MISSION_WAREHOUSE, num_decoys=decoys,
        )

        if ok:
            missions[i]["state"] = "EXECUTING_WAREHOUSE"
            missions[i]["executedAt"] = now
            missions[i]["collectMisses"] = 0
            missions[i]["collectAfter"] = now + (random.randint(20, 45) if m.get("fast")
                                                 else random.randint(60, 300))
            missions[i]["missionType"] = "warehouse"
            missions[i]["spySessionId"] = spy_id
            missions[i]["warehouseRetries"] = 0
            logger.info(lm("espionage_warehouse_executed", city=m["targetCityName"]))
        elif reason == "cheat_flag":
            # Never repeat a call the game flagged: fail now, spies stay stationed (reusable —
            # the next run re-reads the safehouse and sends only what is there).
            missions[i]["state"] = "FAILED"
            missions[i]["error"] = lm("espionage_err_cheat_flag")
            missions[i]["warehouseRetries"] = 0
            _alert_cheat_flag(m, "armazém")
        elif reason == "no_feedback":
            # The server just re-rendered the safehouse tab without running the mission —
            # the spy is busy or there's nothing to inspect (common at a city we're
            # attacking). Retrying the identical call doesn't help (seen live: 3 identical
            # retries all no-op'd), so give up this round immediately. The spy stays
            # stationed (spy_count > 0 above), so the mission is still reusable/recallable.
            missions[i]["state"] = "FAILED"
            missions[i]["error"] = lm("espionage_err_no_feedback")
            missions[i]["warehouseRetries"] = 0
            logger.info(lm("espionage_warehouse_not_run", city=m["targetCityName"]))
        else:
            # A genuine rejection with feedback (type=11) or a transient exception: the spy
            # is confirmed stationed (spy_count > 0), so don't discard it on the first
            # failure — bounce back to WAITING_AT_CITY with backoff and retry a few times.
            retries = missions[i].get("warehouseRetries", 0) + 1
            missions[i]["warehouseRetries"] = retries
            if retries >= _WAREHOUSE_MAX_RETRIES:
                missions[i]["state"] = "FAILED"
                missions[i]["error"] = lm(
                    "espionage_err_rejected", n=lm_int(retries),
                    reason=(lm("espionage_err_reason_suffix", reason=_last_execute_feedback)
                            if _last_execute_feedback else ""))
                logger.warning(lm("espionage_warehouse_rejected_failed",
                                  city=m["targetCityName"], n=lm_int(retries)))
            else:
                backoff = random.randint(90, 240) * retries
                missions[i]["state"] = "WAITING_AT_CITY"
                missions[i]["executeAfter"] = now + backoff
                missions[i]["error"] = lm("espionage_err_rejected_retry", n=lm_int(retries),
                                          max=lm_int(_WAREHOUSE_MAX_RETRIES), secs=lm_int(backoff))
                logger.info(lm("espionage_warehouse_rejected_retry",
                               city=m["targetCityName"], n=lm_int(retries),
                               max=lm_int(_WAREHOUSE_MAX_RETRIES), secs=lm_int(backoff)))
        changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


def collect_mission_results(session):
    """EXECUTING_WAREHOUSE → WAITING_FOR_GARRISON or DONE/FAILED."""
    data = _load_missions()
    missions = data.get("missions", [])
    changed = False
    now = int(time.time())

    for i, m in enumerate(missions):
        if m.get("state") not in ("EXECUTING", "EXECUTING_WAREHOUSE"):
            continue
        if now < m.get("collectAfter", m.get("executedAt", 0) + 60):
            continue

        origin_id = str(m["originCityId"])
        position = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
        if not position:
            continue

        time.sleep(random.randint(5, 15))
        reports = _fetch_all_reports(session, origin_id, position,
                                     baseline=m.get("reportBaselineId"))

        if not reports:
            _collect_later(missions, i, "collectAfter", now)
            changed = True
            continue

        matched = False
        target     = (m.get("targetCityName") or "").lower()
        target_cid = str(m.get("targetCityId", ""))
        baseline = m.get("reportBaselineId")
        bad = _failed_report_for(reports, m, baseline)
        if bad:
            # The game says this inspection failed: stop waiting (it used to sit 2h for a
            # report that could never match) and let the caller retry / send fresh spies.
            missions[i]["state"] = "FAILED"
            missions[i]["error"] = _failed_report_error(bad)
            missions[i]["result"] = bad
            _apply_agent_losses(missions[i], bad)
            logger.info(lm("espionage_warehouse_error",
                           city=m["targetCityName"], error=missions[i]["error"]))
            changed = True
            continue
        for rid in sorted(reports.keys(), key=lambda x: int(x), reverse=True)[:_REPORT_PAGE_SIZE * _REPORT_MAX_PAGES]:
            report = reports[rid]
            if not _is_new_report(rid, baseline):
                break   # sorted newest-first: everything from here on predates this execution
            if not report.get("resources"):
                continue
            report_cid = report.get("targetCityId")
            if report_cid and target_cid:
                if str(report_cid) != target_cid:
                    continue
            else:
                found = (report.get("targetCityName") or "").lower()
                if target and found and target[:6] not in found and found[:6] not in target:
                    continue

            missions[i]["result"] = report
            _apply_agent_losses(missions[i], report)

            if report.get("success"):
                settings  = _load_espionage_settings()
                resources = report.get("resources") or {}
                worth_it = _check_garrison_threshold(resources, settings)
                if worth_it and not _is_farm_target(m.get("targetCityId", "")):
                    # Non-farm target: below the 'interesting' bar the city is noise — close
                    # the report (and auto-hide below) instead of spending a garrison mission.
                    worth_it = sum(resources.values()) >= _min_loot_total(settings)
                if worth_it:
                    if not m.get("needGarrison", True):
                        # Farm re-scout of a safe (inactive, no-fleet) target: the loot is all
                        # we need — skip the garrison mission entirely.
                        missions[i]["state"] = "DONE"
                        logger.info(lm("espionage_warehouse_done_safe",
                                       city=m["targetCityName"],
                                       total=f"{sum(resources.values()):,}"))
                    else:
                        delay = random.randint(20, 60) if m.get("fast") else random.randint(1, 5) * 60
                        missions[i]["state"] = "WAITING_FOR_GARRISON"
                        missions[i]["garrisonExecuteAfter"] = now + delay
                        missions[i]["garrisonExecutedAt"]   = None
                        missions[i]["garrisonResult"]       = None
                        logger.info(lm("espionage_warehouse_threshold_met",
                                       city=m["targetCityName"],
                                       total=f"{sum(resources.values()):,}", secs=lm_int(delay)))
                elif str(m.get("targetCityId", "")) in _enabled_farm_target_ids():
                    # An ENABLED farm target is the farm's to judge (P13.61): it applies its own
                    # per-target min_loot, disables the target and marks it ignored ONCE. This
                    # pipeline used to recall the spy and ignore it too, 20 seconds earlier —
                    # two strikes per drain (so "permanent" came twice as fast), and a recall
                    # of spies the farm keeps stationed on purpose.
                    missions[i]["state"] = "DONE"
                    logger.info(lm("espionage_warehouse_below_farm",
                                   city=m["targetCityName"], total=f"{sum(resources.values()):,}"))
                else:
                    missions[i]["state"] = "DONE"
                    logger.info(lm("espionage_warehouse_below_done",
                                   city=m["targetCityName"], total=f"{sum(resources.values()):,}"))
                    total = sum(resources.values())
                    note = "Abaixo do threshold de saque (recursos: {:,})".format(total)
                    # Recall spy before auto-ignoring
                    _origin_id = str(m.get("originCityId", ""))
                    _position  = m.get("safehousePosition") or _get_city_safehouse_position(_origin_id)
                    if _origin_id and _position:
                        _queue_recall({
                            "targetCityId":   str(m.get("targetCityId", "")),
                            "targetIslandId": str(m.get("targetIslandId", "")),
                            "originCityId":   _origin_id,
                            "position":       _position,
                            "cityName":       m.get("targetCityName", ""),
                            "spySessionId":   m.get("spySessionId"),
                            "numAgents":      m.get("numAgents", 1),
                            "queuedAt":       int(time.time()),
                        })
                        logger.info(lm("espionage_recall_below_threshold",
                                       city=m["targetCityName"]))
                    _auto_mark_ignored(
                        m.get("targetCityId"), m.get("targetPlayerName", ""),
                        m.get("islandX"), m.get("islandY"), note,
                    )
            else:
                missions[i]["state"] = "FAILED"
                missions[i]["error"] = lm("espionage_err_mission_failed")
                logger.info(lm("espionage_warehouse_failed", city=m["targetCityName"]))

            matched = True
            changed = True
            break

        if not matched and active_elapsed(m.get("executedAt", 0), now) > 7200:  # B7: discount downtime
            missions[i]["state"] = "FAILED"
            missions[i]["error"] = lm("espionage_err_report_missing")
            logger.warning(lm("espionage_report_missing_failed", city=m["targetCityName"]))
            changed = True
        elif not matched:
            _collect_later(missions, i, "collectAfter", now)
            changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


def execute_garrison_missions(session):
    """WAITING_FOR_GARRISON → EXECUTING_GARRISON after delay."""
    data = _load_missions()
    missions = data.get("missions", [])
    changed = False
    now = int(time.time())

    for i, m in enumerate(missions):
        if m.get("state") != "WAITING_FOR_GARRISON":
            continue
        if now < m.get("garrisonExecuteAfter", now + 1):
            continue

        origin_id = str(m["originCityId"])
        position = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
        if not position:
            continue

        time.sleep(random.randint(10, 25))
        spy_count, html = _fetch_spy_missions_view(session, origin_id, m["targetCityId"], position)

        if spy_count is None:
            if not _view_unreachable(missions, i, "garrisonExecuteAfter", now):
                missions[i]["state"] = "DONE"
                missions[i]["garrisonResult"] = {"error": lm("espionage_err_garrison_view_unreachable")}
                logger.warning(lm("espionage_view_unreachable_warehouse_only",
                                  city=m["targetCityName"], n=lm_int(_VIEW_FETCH_MAX_FAILS)))
            changed = True
            continue
        missions[i]["viewFailures"] = 0
        if not spy_count:
            # Spy left before garrison — keep warehouse result, mark DONE
            missions[i]["state"] = "DONE"
            logger.info(lm("espionage_spy_back_before_garrison", city=m["targetCityName"]))
            changed = True
            continue

        spy_id = _parse_spy_session_id(html) or m.get("spySessionId")
        missions[i]["garrisonBaselineId"] = _report_baseline(session, origin_id, position)

        time.sleep(random.randint(5, 15))
        agents, decoys, _success = _mission_loadout(m, spy_count, MISSION_GARRISON, "guarnição")
        ok, _reason = _execute_spy_mission(
            session, origin_id, m["targetCityId"], position,
            spy_id, agents, MISSION_GARRISON, num_decoys=decoys,
        )
        if _reason == "cheat_flag":
            _alert_cheat_flag(m, "guarnição")

        if ok:
            missions[i]["state"] = "EXECUTING_GARRISON"
            missions[i]["garrisonExecutedAt"] = now
            missions[i]["collectMisses"] = 0
            missions[i]["garrisonCollectAfter"] = now + (random.randint(20, 45) if m.get("fast")
                                                         else random.randint(60, 300))
            missions[i]["spySessionId"] = spy_id
            logger.info(lm("espionage_garrison_executed", city=m["targetCityName"]))
        else:
            missions[i]["state"] = "DONE"
            missions[i]["garrisonResult"] = {"error": lm("espionage_err_garrison_rejected")}
            logger.warning(lm("espionage_garrison_rejected", city=m["targetCityName"]))
        changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


def _ships_in_port(report):
    """Enemy ships a garrison report counted in the harbour (its "Frotas em" section)."""
    try:
        from attack_manager import _classify_enemy_fleet
        return sum(_classify_enemy_fleet(report.get("troops") or {}, report.get("fleet")))
    except Exception:
        return 0


def collect_garrison_results(session):
    """EXECUTING_GARRISON → DONE: fetch and parse garrison reports."""
    data = _load_missions()
    missions = data.get("missions", [])
    changed = False
    now = int(time.time())

    for i, m in enumerate(missions):
        if m.get("state") != "EXECUTING_GARRISON":
            continue
        if now < m.get("garrisonCollectAfter", m.get("garrisonExecutedAt", 0) + 60):
            continue

        origin_id = str(m["originCityId"])
        position = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
        if not position:
            continue

        time.sleep(random.randint(5, 15))
        reports = _fetch_all_reports(session, origin_id, position,
                                     baseline=m.get("garrisonBaselineId"))

        if not reports:
            _collect_later(missions, i, "garrisonCollectAfter", now)
            changed = True
            continue

        matched = False
        target     = (m.get("targetCityName") or "").lower()
        target_cid = str(m.get("targetCityId", ""))
        baseline = m.get("garrisonBaselineId")
        bad = _failed_report_for(reports, m, baseline)
        if bad:
            # Garrison inspection failed in the game: finish on the warehouse result, with a
            # garrison that is explicitly NOT a clean reading (success False, no troops key).
            missions[i]["state"] = "DONE"
            _apply_agent_losses(missions[i], bad)
            missions[i]["garrisonResult"] = {"success": False, "error": _failed_report_error(bad),
                                             "reportId": bad.get("reportId")}
            logger.info(lm("espionage_garrison_failed", city=m["targetCityName"],
                           error=missions[i]["garrisonResult"]["error"]))
            changed = True
            continue
        for rid in sorted(reports.keys(), key=lambda x: int(x), reverse=True)[:_REPORT_PAGE_SIZE * _REPORT_MAX_PAGES]:
            report = reports[rid]
            if not _is_new_report(rid, baseline):
                break   # older than this garrison execution → never adopt a previous scout's read
            if report.get("troops") is None:
                continue  # None = not a garrison report (warehouse report); {} = garrison with no troops
            report_cid = report.get("targetCityId")
            if report_cid and target_cid:
                if str(report_cid) != target_cid:
                    continue
            else:
                found = (report.get("targetCityName") or "").lower()
                if target and found and target[:6] not in found and found[:6] not in target:
                    continue
            missions[i]["garrisonResult"] = report
            _apply_agent_losses(missions[i], report)
            _tr = report.get("troops") or {}
            logger.info(lm("espionage_garrison_summary",
                           city=m["targetCityName"],
                           summary=lm("espionage_garrison_units", units=lm_int(sum(int(v or 0) for v in _tr.values())), types=lm_int(len(_tr))) if _tr else lm("espionage_garrison_no_troops")))
            # Fleet target: chain a spy-on-movements leg to read the enemy fleet's REAL return
            # ETA before finishing (F4.b), instead of marking DONE on the garrison alone.
            # Ships counted in the harbour already settle it: a blockade goes first whatever is
            # at sea, so the movements leg (the lowest odds of all, 20% a spy) adds nothing. It
            # only runs when the port reads EMPTY — the one case where a fleet may be out and
            # due back (94 of ~102 movements reports in two weeks said "nothing returning").
            ships_in_port = _ships_in_port(report)
            if m.get("needMovements") and ships_in_port > 0:
                missions[i]["state"] = "DONE"
                missions[i]["movementsResult"] = {"enemyReturnAt": None,
                                                  "skipped": "shipsInPort",
                                                  "shipsInPort": ships_in_port}
                logger.info(lm("espionage_garrison_ships_in_port",
                               city=m["targetCityName"], ships=lm_int(ships_in_port)))
            elif m.get("needMovements"):
                delay = random.randint(15, 40) if m.get("fast") else random.randint(1, 4) * 60
                missions[i]["state"] = "WAITING_FOR_MOVEMENTS"
                missions[i]["movementsExecuteAfter"] = now + delay
                missions[i]["movementsExecutedAt"]   = None
                missions[i]["movementsResult"]       = None
                logger.info(lm("espionage_garrison_ready",
                               city=m["targetCityName"], secs=lm_int(delay)))
            else:
                missions[i]["state"] = "DONE"
            matched = True
            changed = True
            break

        if not matched and active_elapsed(m.get("garrisonExecutedAt", 0), now) > 7200:  # B7: discount downtime
            missions[i]["state"] = "DONE"
            missions[i]["garrisonResult"] = {"error": lm("espionage_err_garrison_report_missing")}
            logger.warning(lm("espionage_garrison_report_missing", city=m["targetCityName"]))
            changed = True
        elif not matched:
            _collect_later(missions, i, "garrisonCollectAfter", now)
            changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


def execute_movements_missions(session):
    """WAITING_FOR_MOVEMENTS → EXECUTING_MOVEMENTS after delay. Runs the spy-on-movements
    mission (MISSION_MOVEMENTS) on the spy already stationed at the target, to read the enemy
    fleet's real return ETA. Fail-safe: if the spy is gone or the server rejects it, the
    mission goes straight to DONE keeping the garrison result (caller falls back to its
    disperse_min estimate)."""
    data = _load_missions()
    missions = data.get("missions", [])
    changed = False
    now = int(time.time())

    for i, m in enumerate(missions):
        if m.get("state") != "WAITING_FOR_MOVEMENTS":
            continue
        if now < m.get("movementsExecuteAfter", now + 1):
            continue

        origin_id = str(m["originCityId"])
        position = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
        if not position:
            continue

        time.sleep(random.randint(10, 25))
        spy_count, html = _fetch_spy_missions_view(session, origin_id, m["targetCityId"], position)

        if spy_count is None:
            if not _view_unreachable(missions, i, "movementsExecuteAfter", now):
                missions[i]["state"] = "DONE"   # movementsResult stays None → sweep incomplete
                logger.warning(lm("espionage_view_unreachable_no_movements",
                                  city=m["targetCityName"], n=lm_int(_VIEW_FETCH_MAX_FAILS)))
            changed = True
            continue
        missions[i]["viewFailures"] = 0
        if not spy_count:
            # Spy left before movements — finish on the garrison result.
            missions[i]["state"] = "DONE"
            logger.info(lm("espionage_spy_back_before_movements", city=m["targetCityName"]))
            changed = True
            continue

        agents, decoys, success = _mission_loadout(m, spy_count, MISSION_MOVEMENTS, "movimentos")
        floor = int(_load_espionage_settings().get("spyMinMovementsSuccess", 60) or 0)
        if success is not None and success < floor:
            # The lowest-odds leg (20% a spy, no decoys without sulfur at the origin): a coin
            # flip that costs half the pool when it fails (target J, 25/11: 10 → 5 → 2 in
            # 11 minutes). Don't roll it — the sweep stays incomplete, the spies stay stationed,
            # and the farm skips the round instead of re-scouting into the same odds.
            missions[i]["state"] = "DONE"
            missions[i]["movementsSkipped"] = "low_odds"
            logger.warning(lm("espionage_movements_low_odds",
                              city=m["targetCityName"], success=lm_int(round(success)),
                              floor=lm_int(floor)))
            changed = True
            continue
        missions[i]["movementsSkipped"] = None

        spy_id = _parse_spy_session_id(html) or m.get("spySessionId")
        missions[i]["movementsBaselineId"] = _report_baseline(session, origin_id, position)

        time.sleep(random.randint(5, 15))
        ok, _reason = _execute_spy_mission(
            session, origin_id, m["targetCityId"], position,
            spy_id, agents, MISSION_MOVEMENTS, num_decoys=decoys,
        )
        if _reason == "cheat_flag":
            _alert_cheat_flag(m, "movimentos")

        if ok:
            missions[i]["state"] = "EXECUTING_MOVEMENTS"
            missions[i]["movementsExecutedAt"] = now
            missions[i]["collectMisses"] = 0
            missions[i]["movementsCollectAfter"] = now + (random.randint(20, 45) if m.get("fast")
                                                          else random.randint(60, 300))
            missions[i]["spySessionId"] = spy_id
            logger.info(lm("espionage_movements_executed", city=m["targetCityName"]))
        else:
            missions[i]["state"] = "DONE"
            logger.info(lm("espionage_movements_rejected", city=m["targetCityName"]))
        changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


def collect_movements_results(session):
    """EXECUTING_MOVEMENTS → DONE: fetch the reports tab, read the enemy fleet's real return
    ETA from the spy-on-movements report and store it as movementsResult.enemyReturnAt (epoch)
    or None. Always ends DONE — the movements leg only ADDS the real ETA; its absence just
    leaves the caller on its own estimate."""
    data = _load_missions()
    missions = data.get("missions", [])
    changed = False
    now = int(time.time())

    for i, m in enumerate(missions):
        if m.get("state") != "EXECUTING_MOVEMENTS":
            continue
        if now < m.get("movementsCollectAfter", m.get("movementsExecutedAt", 0) + 60):
            continue

        origin_id = str(m["originCityId"])
        position = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
        if not position:
            continue

        time.sleep(random.randint(5, 15))
        html = _fetch_reports_html(session, origin_id, position,
                                   baseline=m.get("movementsBaselineId"))

        if not html:
            if active_elapsed(m.get("movementsExecutedAt", 0), now) > 7200:  # B7: discount downtime
                missions[i]["state"] = "DONE"
                logger.warning(lm("espionage_movements_report_missing", city=m["targetCityName"]))
                changed = True
            continue

        # Only reports produced after this leg executed may speak for it. Without the bound the
        # whole tab was parsed, so when the new movements report was missing an OLD one (or
        # none at all) read as "no fleet returning → clean port" and sealed the sweep.
        baseline = m.get("movementsBaselineId")
        if baseline is not None:
            chunks = split_report_chunks(html)
            _note_report_ids(chunks.keys())
            fresh = [c for rid, c in chunks.items() if _is_new_report(rid, baseline)]
            if not fresh:
                if active_elapsed(m.get("movementsExecutedAt", 0), now) > 7200:
                    missions[i]["state"] = "DONE"   # movementsResult stays None → incomplete
                    logger.warning(lm("espionage_movements_report_not_seen",
                                      city=m["targetCityName"]))
                else:
                    _collect_later(missions, i, "movementsCollectAfter", now)
                changed = True
                continue
            html = "".join(fresh)
            bad = _failed_report_for(_parse_reports_from_html(html), m, baseline)
            if bad:
                # The movements mission failed in the game: the port is NOT confirmed. Leave
                # movementsResult None so the farm treats the sweep as incomplete.
                _apply_agent_losses(missions[i], bad)
                missions[i]["state"] = "DONE"
                logger.info(lm("espionage_movements_failed_report",
                               city=m["targetCityName"], error=_failed_report_error(bad)))
                changed = True
                continue

        eta = _enemy_return_from_movements(html, m.get("targetCityName"), now)
        missions[i]["movementsResult"] = {"enemyReturnAt": eta}
        missions[i]["state"] = "DONE"
        # Mark a fully verified sweep so the dashboard can show it and the farm can skip a
        # redundant re-scout when the target is added (None when any leg is missing/failed).
        missions[i]["fullSweepAt"] = full_sweep_at(missions[i])
        if eta:
            logger.info(lm("espionage_movements_enemy_returning",
                           city=m["targetCityName"], mins=lm_int(max(0, (eta - now) // 60))))
        else:
            logger.info(lm("espionage_movements_port_clear", city=m["targetCityName"]))
        changed = True

    if changed:
        data["missions"] = missions
        _save_missions(data)


# FAILED reasons that mean no spy is stationed any more (captured / vanished) or ever was
# (the dispatch was refused or never attempted). Re-arming such a mission only burns a
# safehouse fetch + a farm scout attempt on a ghost.
# Lower case; matched against the lowered error. Each reason is listed in Portuguese AND in
# English: the error follows LOG_LANG, and missions saved before #48 keep their Portuguese
# text. Keep in step with the copy in ikabot_gui/app.py (test_spy_error_texts.py checks both).
_SPY_GONE_MARKERS = (
    "não encontrado ao tentar executar",   # safehouse showed 0 spies
    "not found when trying to execute",
    "possivelmente capturado",             # never arrived / every agent lost
    "possibly captured",
    "servidor rejeitou o dispatch",        # sendSpy refused → nothing left home
    "server rejected the dispatch",
    "não está inactivo",                   # dispatch cancelled by the reactivation guard
    "no longer inactive",
    "férias",                              # dispatch cancelled: vacation
    "player on vacation",
    "espiões insuficientes",               # dispatch cancelled: no spies at origin
    "not enough spies",
    "reposto no arranque",                 # manual clean-start reset (old missions only)
)


def _strip_tags(s):
    import html as _html
    import re as _re
    return _html.unescape(_re.sub(r"<[^>]+>", " ", s)).strip()[:300]


def _spy_pool_gone(error):
    e = str(error or "").lower()
    return any(k in e for k in _SPY_GONE_MARKERS)


# A leg that already succeeded is reused on a re-run for this long instead of being redone —
# a failed garrison or movements leg is retried on its own, not from a fresh warehouse.
_LEG_REUSE_MAX_AGE = 2 * 3600


def _leg_time(res, fallback=None):
    ts = (res or {}).get("reportedAt") or fallback
    try:
        return int(ts or 0)
    except (TypeError, ValueError):
        return 0


def _warehouse_leg_ok(m, now):
    res = m.get("result") or {}
    return (bool(res.get("success")) and isinstance(res.get("resources"), dict)
            and bool(res.get("resources"))
            and now - _leg_time(res, m.get("executedAt")) <= _LEG_REUSE_MAX_AGE)


def _garrison_leg_ok(m, now):
    g = m.get("garrisonResult") or {}
    return (bool(g.get("success")) and "troops" in g and g.get("error") is None
            and now - _leg_time(g, m.get("garrisonExecutedAt")) <= _LEG_REUSE_MAX_AGE)


def _pool_odds_too_low(m, mission_type):
    """True when re-running `mission_type` on this parked pool would roll worse odds than the
    attempt that just failed — the caller then sends a fresh batch (or skips the round).

    - The movements leg was not run for low odds and the origin still can't pay its decoys:
      nothing has changed, the same pool would get the same verdict.
    - The pool lost agents since the leg was planned: a smaller pool never does better (the plan
      is the best loadout over the pool). With the view's odds still in memory the new plan is
      compared with the old one; without them, a leg that already missed the target success is
      not retried on fewer spies (target J, 25/11: 49% on 10, then 36% on the 5 left)."""
    settings = _load_espionage_settings()
    origin, target = str(m.get("originCityId")), str(m.get("targetCityId"))
    max_decoys = int(settings.get("spyMaxDecoys", 2))
    if mission_type == MISSION_MOVEMENTS and m.get("movementsSkipped") == "low_odds":
        if max_decoys <= 0 or decoys_affordable(origin, MISSION_MOVEMENTS, max_decoys) < max_decoys:
            logger.info(lm("espionage_reuse_no_odds", city=m.get("targetCityName", "?")))
            return True
        return False
    prev = (m.get("legOdds") or {}).get(str(mission_type))
    pool = int(m.get("numAgents") or 0)
    if not isinstance(prev, dict) or pool >= int(prev.get("stationed") or 0):
        return False
    target_success = int(settings.get("spyTargetSuccess", 90))
    params = _view_params.get((origin, target))
    if params and pool > 0:
        plan = plan_spy_loadout(params, mission_type, pool, target_success,
                                _decoys_affordable(origin, params, mission_type, max_decoys))
        worse = plan is None or plan[2] < min(float(prev.get("success") or 0), target_success)
    else:
        worse = float(prev.get("success") or 0) < target_success
    if worse:
        logger.info(lm("espionage_reuse_worse_odds",
                       city=m.get("targetCityName", "?"), n=lm_int(pool),
                       before=int(prev.get("stationed") or 0),
                       success=int(prev.get("success") or 0)))
    return worse


def reexecute_stationed_spy(target_city_id, fast=True, need_garrison=True, need_movements=False,
                            need_warehouse=True, min_agents=0):
    """Reuse spies already stationed at the target instead of sending fresh ones: a real
    player re-runs the warehouse mission on the spies sitting in the safehouse. Returns
    True if a stationed spy was found (re-executed, or already mid-mission → caller waits),
    False if none exists (caller should dispatch new spies). `need_garrison=False` re-runs
    only the warehouse inspection (safe-target farm re-scout)."""
    data = _load_missions()
    missions = data.get("missions", [])
    now = int(time.time())
    _ACTIVE = ("TRAVELING", "WAITING_AT_CITY", "EXECUTING_WAREHOUSE",
               "WAITING_FOR_GARRISON", "EXECUTING_GARRISON",
               "WAITING_FOR_MOVEMENTS", "EXECUTING_MOVEMENTS")

    def _reusable(m):
        if str(m.get("targetCityId", "")) != str(target_city_id):
            return False
        if not m.get("originCityId"):   # synthetic/imported — no real spy stationed
            return False
        origin_id = str(m.get("originCityId"))
        return bool(m.get("safehousePosition") or _get_city_safehouse_position(origin_id))

    # First pass: if ANY mission for this target is still in flight, a stationed spy is
    # already busy — re-arming a second (DONE/FAILED) mission object for the same target
    # would run a concurrent executeMission on that one spy, which the game rejects
    # (type=11, seen live on Jardim De Cima). So wait for the active one to finish.
    for m in missions:
        if _reusable(m) and m.get("state") in _ACTIVE:
            return True
    # Second pass: no active op — re-arm a parked mission's stationed spy.
    # Every mission from the same origin to this target shares ONE spy pool (the safehouse
    # view is per origin+target), so only the NEWEST mission of each origin tells whether that
    # pool is still alive: an older DONE from the same origin is superseded by a later capture
    # or recall. Among the live pools, the newest wins. Iterating in file order instead re-armed
    # weeks-old ghosts first (target A, 09/11: three "espião desapareceu" in a row, round skipped,
    # while the previous evening's full sweep sat unused further down the list).
    newest_by_origin = {}
    for i, m in enumerate(missions):
        if not _reusable(m):
            continue
        o = str(m.get("originCityId"))
        j = newest_by_origin.get(o)
        if j is None or int(missions[j].get("dispatchedAt") or 0) <= int(m.get("dispatchedAt") or 0):
            newest_by_origin[o] = i
    pools = sorted(newest_by_origin.values(),
                   key=lambda k: int(missions[k].get("dispatchedAt") or 0), reverse=True)
    for i in pools:
        m = missions[i]
        st = m.get("state")
        # A pool worn down by losses (1 survivor of 4) runs every leg on poor odds — let the
        # caller send a fresh batch instead (it joins this pool when it comes from the same city).
        if min_agents and m.get("numAgents") is not None and int(m.get("numAgents") or 0) < min_agents:
            continue
        # DONE = spy parked after a clean run. FAILED = a run was abandoned, but the spy
        # may still be sitting in the safehouse (a transient executeMission rejection, or
        # a report that never arrived — NOT the same as "detected/gone"). In both cases we
        # re-arm the mission and let execute_waiting_missions re-fetch the safehouse: if the
        # spy is truly gone it fails there with spy_count==0, so this never attacks a ghost.
        # A FAILED whose spies were captured or never left (dispatch refused) is skipped.
        if st == "FAILED" and _spy_pool_gone(m.get("error")):
            continue
        if st in ("DONE", "FAILED"):
            offset = random.randint(30, 90) if fast else random.randint(5, 15) * 60
            need_g = bool(need_garrison) or bool(need_movements)
            # Resume where the last run stopped: legs that already succeeded (fresh) are kept,
            # only what failed or never ran is redone — a failed movements leg no longer costs
            # a new warehouse and garrison (target I: 33 warehouses for 17 garrisons in 6 days).
            keep_wh = need_g and _warehouse_leg_ok(m, now)
            keep_g = keep_wh and bool(need_movements) and _garrison_leg_ok(m, now)
            skip_wh = need_g and not need_warehouse and not keep_wh
            resume_type = (MISSION_MOVEMENTS if keep_g else
                           MISSION_GARRISON if (keep_wh or skip_wh) else MISSION_WAREHOUSE)
            if _pool_odds_too_low(m, resume_type):
                continue
            if keep_g:
                start, reset = "WAITING_FOR_MOVEMENTS", ("movementsResult", "movementsExecutedAt",
                                                         "movementsCollectAfter")
                missions[i]["movementsExecuteAfter"] = now + offset
                leg = "movimentos"
            elif keep_wh or skip_wh:
                start, reset = "WAITING_FOR_GARRISON", ("garrisonResult", "garrisonExecutedAt",
                                                        "garrisonCollectAfter", "movementsResult",
                                                        "movementsExecutedAt", "movementsExecuteAfter",
                                                        "movementsCollectAfter")
                missions[i]["garrisonExecuteAfter"] = now + offset
                if skip_wh:
                    for k in ("result", "executedAt", "collectAfter"):
                        missions[i][k] = None
                leg = "guarnição"
            else:
                start, reset = "WAITING_AT_CITY", ("result", "garrisonResult", "garrisonExecutedAt",
                                                   "garrisonExecuteAfter", "garrisonCollectAfter",
                                                   "collectAfter", "executedAt", "movementsResult",
                                                   "movementsExecutedAt", "movementsExecuteAfter",
                                                   "movementsCollectAfter")
                missions[i]["executeAfter"] = now + offset
                missions[i]["missionType"] = None
                leg = "armazém"
            missions[i]["state"] = start
            missions[i]["dispatchedAt"] = now   # treat the re-run as a fresh attempt
            missions[i]["fast"] = bool(fast)
            missions[i]["needGarrison"] = need_g
            missions[i]["needMovements"] = bool(need_movements)
            missions[i]["needWarehouse"] = not skip_wh
            missions[i]["warehouseRetries"] = 0
            missions[i]["error"] = None
            missions[i]["fullSweepAt"] = None
            for k in reset:
                missions[i][k] = None
            data["missions"] = missions
            _save_missions(data)
            logger.info(lm("espionage_rerun_stationed",
                           state=st, city=m.get("targetCityName"), leg=_leg_label(leg)))
            return True
    return False


def latest_failure_after(target_city_id, since):
    """The newest FAILED spy mission for the target dispatched after `since`, or None."""
    best = None
    for m in _load_missions().get("missions", []):
        if str(m.get("targetCityId", "")) != str(target_city_id):
            continue
        if m.get("state") == "FAILED" and m.get("dispatchedAt", 0) >= since - 120:
            if best is None or m.get("dispatchedAt", 0) >= best.get("dispatchedAt", 0):
                best = m
    return best


def failure_kept_agents(mission):
    """True when the game reported the mission failed WITHOUT losing a single agent — the
    spies are still parked at the target and it was the inspection itself that failed."""
    res = (mission or {}).get("result")
    if not isinstance(res, dict) or not res.get("failed"):
        return False
    lost, sent = res.get("lostAgents"), res.get("sentAgents")
    return bool(sent) and lost == 0


# States a spy mission passes through while still in flight — anything not terminal
# (DONE/FAILED). Used to tell "the spy is still working" from "the spy is gone".
# Must list EVERY non-terminal state, movements leg included: a missing state makes the farm
# read a spy that is mid-sweep as "never launched" and restart the target (Castle, 06/11).
_LIVE_MISSION_STATES = ("TRAVELING", "WAITING_AT_CITY", "EXECUTING",
                        "EXECUTING_WAREHOUSE", "WAITING_FOR_GARRISON", "EXECUTING_GARRISON",
                        "WAITING_FOR_MOVEMENTS", "EXECUTING_MOVEMENTS")


def _spy_step_due_times(m):
    """(state-specific) timestamp at which this mission's next step may run, or None when
    the state has no timed step. Shared by the sleep-wake ETA and the due check so they can
    never disagree about which states count."""
    st = m.get("state")
    if st == "WAITING_AT_CITY":
        return m.get("executeAfter")
    if st == "WAITING_FOR_GARRISON":
        return m.get("garrisonExecuteAfter")
    if st in ("EXECUTING", "EXECUTING_WAREHOUSE"):
        return m.get("collectAfter")
    if st == "EXECUTING_GARRISON":
        return m.get("garrisonCollectAfter")
    if st == "WAITING_FOR_MOVEMENTS":
        return m.get("movementsExecuteAfter")
    if st == "EXECUTING_MOVEMENTS":
        return m.get("movementsCollectAfter")
    return None


def full_sweep_at(m):
    """Epoch of the OLDEST leg of a complete, successful three-leg sweep, else None.

    "Complete" means the mission is DONE, came from a real spy run (not an imported report),
    asked for movements and that leg actually ran (movementsResult is not None — a spy that
    came home early leaves it None), the warehouse leg returned resources, and the garrison
    leg succeeded (success=True with a troops reading; a failed read is not a clean port).
    Every leg must be dated. The single definition used by the farm (to skip repeating a sweep
    that was just done by hand) and stamped on the mission for the dashboard badge."""
    if m.get("state") != "DONE" or m.get("importedFromReport") or not m.get("originCityId"):
        return None
    if not m.get("needMovements") or m.get("movementsResult") is None:
        return None
    res = m.get("result") or {}
    gres = m.get("garrisonResult") or {}
    if not isinstance(res.get("resources"), dict):
        return None
    if not (gres.get("success") and "troops" in gres and gres.get("error") is None):
        return None
    legs = [res.get("reportedAt"), gres.get("reportedAt"), m.get("movementsExecutedAt")]
    if not all(isinstance(x, (int, float)) and x > 0 for x in legs):
        return None
    return int(min(legs))


def has_due_spy_steps():
    """True if any in-flight spy mission has a step whose time has come (execute a leg or
    collect its report). smart_sleep uses it to progress the spy pipeline mid-sleep: work
    the farm or UI creates while the bot is asleep would otherwise wait for the whole
    remaining sleep (seen live: 8 min lost on the Castle targets)."""
    now = time.time()
    for m in _load_missions().get("missions", []):
        due = _spy_step_due_times(m)
        if due and due <= now:
            return True
    return False


def has_live_mission(target_city_id, since):
    """True if the target has a non-terminal spy mission dispatched at/after `since`.
    The farm uses this to distinguish a spy still in flight (keep waiting) from one that
    silently never launched or vanished (release the SPYING head instead of blocking the
    queue for the full timeout)."""
    for m in _load_missions().get("missions", []):
        if str(m.get("targetCityId", "")) != str(target_city_id):
            continue
        if m.get("state") in _LIVE_MISSION_STATES and m.get("dispatchedAt", 0) >= since - 120:
            return True
    return False


def recall_spy_mission(target_city_id):
    """Queue a recall for a spy stationed at target_city_id.
    Looks up origin city and safehouse position from the active mission.
    The actual game API call is made by _process_recall_queue on the next bot wake-up."""
    data     = _load_missions()
    missions = data.get("missions", [])
    queued   = False
    for i, m in enumerate(missions):
        if m.get("state") in ("TRAVELING", "WAITING_AT_CITY") and str(m.get("targetCityId", "")) == str(target_city_id):
            missions[i]["state"]     = "RECALLED"
            missions[i]["recalledAt"] = int(time.time())
            # Queue the actual game server call
            origin_id = str(m.get("originCityId", ""))
            position  = m.get("safehousePosition") or _get_city_safehouse_position(origin_id)
            if origin_id and position:
                queued = _queue_recall({
                    "targetCityId":   str(target_city_id),
                    "targetIslandId": str(m.get("targetIslandId", "")),
                    "originCityId":   origin_id,
                    "position":       position,
                    "cityName":       m.get("targetCityName", ""),
                    "spySessionId":   m.get("spySessionId"),
                    "numAgents":      m.get("numAgents", 1),
                    "queuedAt":       int(time.time()),
                })
            logger.info(lm("espionage_recalled",
                           city=m.get("targetCityName"),
                           suffix=lm("espionage_recall_queued_suffix") if queued else lm("espionage_recall_no_origin_suffix")))
    data["missions"] = missions
    _save_missions(data)


def _enabled_farm_target_ids():
    """City ids of ENABLED farm targets — their stationed spies are reused between rounds
    and must never be swept. Disabled (drained) targets are NOT exempt: their spies are idle."""
    try:
        from db_manager import farm_list
        return {str(f.get("target_city_id")) for f in farm_list()
                if int(f.get("enabled", 0) or 0) == 1}
    except Exception:
        return set()


def process_recall_unused_flag(session):
    """UI-triggered sweep (.force_recall_unused): recall every spy stationed abroad that
    nothing is using. Ground truth comes from each city's safehouse view (spy_missions.json
    accumulates stale entries), throttled per city. Kept out of the sweep: enabled farm
    targets and targets with a mission still in progress keep ONE pool (the newest live
    mission's origin); their other pools are recalled. Recalls are queued in batches of
    _RECALL_SWEEP_BATCH spaced _RECALL_SWEEP_SPACING_SECS apart — the queue processor honours
    nextAttemptAfter, so a big sweep never turns into a request burst. A target holding spies
    from several origins gets one recall per origin."""
    if not os.path.exists(FORCE_RECALL_UNUSED_FLAG):
        return
    try:
        os.remove(FORCE_RECALL_UNUSED_FLAG)
    except OSError:
        pass
    try:
        with open(OWN_CITIES_PATH) as f:
            own_cities = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        logger.warning(lm("espionage_mass_recall_no_cities"))
        return

    farm_ids = _enabled_farm_target_ids()
    data     = _load_missions()
    missions = data.get("missions", [])
    # Busy = a mission the PIPELINE is really running. Synthetic WAITING_AT_CITY entries
    # (created by the safehouse sync for spies the bot didn't dispatch) are the opposite:
    # they ARE the idle stationed spies this sweep exists to bring home.
    busy     = {str(m.get("targetCityId", "")) for m in missions
                if m.get("state") in ("TRAVELING", "WAITING_AT_CITY", "WAITING_FOR_GARRISON",
                                      "EXECUTING_WAREHOUSE", "EXECUTING_GARRISON")
                and not m.get("recalledAt")
                and not (m.get("state") == "WAITING_AT_CITY"
                         and m.get("syntheticFromSafehouse"))}
    # Keyed by (target, origin): a target can hold spy pools from several own cities and the
    # recall is per origin, so keying by target alone left every pool but the first abroad.
    pending  = {(str(it.get("targetCityId", "")), str(it.get("originCityId", "")))
                for it in _recall_queue_items()}

    # A farm / busy target keeps ONE spy pool: the origin of its newest live mission (the one
    # the pipeline is running or would re-arm — see reexecute_stationed_spy). Every older pool
    # from another origin sits idle in the safehouse forever: seen 09/11, 2-11 pools per farm
    # target (~100 spies) while the farm only ever used the newest.
    keep_origin = {}
    newest = {}
    for m in missions:
        t, o = str(m.get("targetCityId", "")), str(m.get("originCityId") or "")
        if not o or m.get("recalledAt") or m.get("state") == "RECALLED":
            continue
        if m.get("state") == "FAILED" and _spy_pool_gone(m.get("error")):
            continue
        if t not in newest or int(m.get("dispatchedAt") or 0) >= int(newest[t].get("dispatchedAt") or 0):
            newest[t] = m
    for t, m in newest.items():
        keep_origin[t] = str(m.get("originCityId"))

    now = int(time.time())
    queued = skipped_farm = skipped_busy = 0
    changed = False
    for city in own_cities:
        origin_id = str(city.get("cityId", ""))
        position  = city.get("safehousePosition")
        if position is None:
            continue
        time.sleep(random.randint(5, 15))
        counts, html = _fetch_city_spy_counts(session, origin_id, city.get("name", ""), position)
        if not html:
            continue
        entries = _parse_active_spy_missions(html)
        deployed = (counts or {}).get("deployed") or 0
        if deployed and not entries:
            # The game reports deployed spies but the parser saw none — dump the HTML so
            # the parser can be fixed against the real markup.
            try:
                dump = os.path.join(LOGS_DIR, f"debug_safehouse_{origin_id}.html")
                with open(dump, "w") as df:
                    df.write(html)
                logger.warning(lm("espionage_mass_recall_parser_miss",
                                  city=city.get("name", origin_id), deployed=lm_int(deployed),
                                  dump=dump))
            except OSError:
                pass
        for entry in entries:
            if entry.get("state") != "WAITING_AT_CITY":
                continue   # still travelling → mission in progress
            target_id = str(entry.get("cityId") or "")
            if not target_id:
                logger.info(lm("espionage_mass_recall_no_city_id", city=entry.get("cityName")))
                continue
            if target_id in farm_ids or target_id in busy:
                keep = keep_origin.get(target_id)
                if keep is None or keep == origin_id:
                    if target_id in farm_ids:
                        skipped_farm += 1
                    else:
                        skipped_busy += 1
                    continue
                # an older, idle pool from another origin → recalled below
            if (target_id, origin_id) in pending:
                continue
            # Enrich from the newest mission record for this target and mark it recalled.
            # The agent count comes from the safehouse itself ("N estão em uso") when parsed.
            num_agents, island_tid = entry.get("numAgents") or 1, ""
            for i in range(len(missions) - 1, -1, -1):
                m = missions[i]
                if str(m.get("targetCityId", "")) != target_id or m.get("recalledAt"):
                    continue
                if str(m.get("originCityId") or "") not in ("", origin_id):
                    continue   # another origin's pool — its own safehouse entry handles it
                num_agents = entry.get("numAgents") or m.get("numAgents") or 1
                island_tid = str(m.get("targetIslandId", ""))
                if (m.get("state") == "DONE"
                        or (m.get("state") == "WAITING_AT_CITY"
                            and m.get("syntheticFromSafehouse"))):
                    # Mark recalled so execute_waiting_missions won't fire a mission on a
                    # spy that is about to sail home.
                    missions[i]["state"]      = "RECALLED"
                    missions[i]["recalledAt"] = now
                    changed = True
                break
            batch = queued // _RECALL_SWEEP_BATCH
            ok = _queue_recall({
                "targetCityId":     target_id,
                "targetIslandId":   island_tid,
                "originCityId":     origin_id,
                "position":         position,
                "cityName":         entry.get("cityName") or "",
                # No stored id: the processor reads it live from this origin's safehouse view
                # for this target. Mission records go stale (re-arms/syncs copy ids across
                # pools) — 09/11 the same spy id was recalled twice from two different origins.
                "spySessionId":     None,
                "numAgents":        num_agents,
                "queuedAt":         now,
                "nextAttemptAfter": (now + batch * _RECALL_SWEEP_SPACING_SECS
                                     + random.randint(0, 120)) if batch else 0,
            })
            if ok:
                queued += 1
                pending.add((target_id, origin_id))
    if changed:
        data["missions"] = missions
        _save_missions(data)
    logger.info(lm("espionage_mass_recall_queued",
                   queued=lm_int(queued), farm=lm_int(skipped_farm), busy=lm_int(skipped_busy)))


def has_due_recalls():
    """True if at least one pending recall is ready for (re)attempt.
    Mirrors has_due_attacks — items waiting for a spaced retry must not make
    smart_sleep spin without sleeping."""
    try:
        now = int(time.time())
        return any(int(it.get("nextAttemptAfter", 0)) <= now
                   for it in _recall_queue_items())
    except Exception:
        return False


def _retry_recall_later(item):
    """Reschedule a failed recall attempt 3-10 min ahead instead of immediately.
    queue_add replaces by id, so the item is updated in place in the shared queue."""
    item = dict(item, nextAttemptAfter=int(time.time()) + random.randint(3, 10) * 60)
    try:
        from db_manager import queue_add
        queue_add(RECALL_QUEUE, item)
    except Exception:
        logger.error(lm("espionage_recall_reschedule_failed"), exc_info=True)


def _process_recall_queue(session):
    """Send retreat requests to the game server for all due pending recalls."""
    import ikabot.config as ikabot_config
    pending = _recall_queue_items()
    if not pending:
        return
    done_ids = []
    for item in pending:
        if int(time.time()) < int(item.get("nextAttemptAfter", 0)):
            continue
        time.sleep(random.randint(3, 8))
        origin_id  = item.get("originCityId", "")
        target_id  = item.get("targetCityId", "")
        position   = item.get("position", "")
        spy_id     = item.get("spySessionId")
        city_name  = item.get("cityName", "")

        # Fetch spyMissions HTML to extract spy_id if not already stored
        if not spy_id:
            try:
                _, html = _fetch_spy_missions_view(session, origin_id, target_id, position)
                if html:
                    spy_id = _parse_spy_session_id(html)
            except Exception:
                logger.warning(lm("espionage_recall_html_failed", city=city_name), exc_info=True)

        try:
            # mission=8 is "Chamar o espião" (recall) — uses executeMission like warehouse/garrison
            # islandId in the game form is always the origin cityId, not the target island id
            num_agents = item.get("numAgents") or 1
            params = {
                "action":                            "Espionage",
                "function":                          "executeMission",
                "tab":                               "tabSafehouse",
                "targetCity":                        target_id,
                "cityId":                            origin_id,
                "islandId":                          origin_id,
                "mission":                           8,
                f"spies[{origin_id}][agents]":       num_agents,
                f"spies[{origin_id}][decoys]":       0,
                "payCityId":                         origin_id,
                "position":                          position,
                "targetCityId":                      target_id,
                "activeTab":                         "tabSafehouse",
                "backgroundView":                    "city",
                "currentCityId":                     origin_id,
                "templateView":                      "spyMissions",
                "actionRequest":                     ikabot_config.actionRequest,
                "ajax":                              1,
            }
            if spy_id:
                params["spy"] = spy_id
            resp = session.post(params=params)
            try:
                parsed = json.loads(resp, strict=False)
                # provideFeedback type=10 → success; type=11 → spy already home; other → retry
                for entry in parsed:
                    if isinstance(entry, list) and entry[0] == "provideFeedback":
                        fb_list = entry[1] if isinstance(entry[1], list) else [entry[1]]
                        types = [fb.get("type") if isinstance(fb, dict) else fb for fb in fb_list]
                        if 10 in types:
                            logger.info(lm("espionage_recall_accepted", city=city_name, spy=spy_id))
                            done_ids.append(item.get("id"))
                        elif 11 in types:
                            # Type 11: spy already home / mission already concluded — remove silently
                            logger.info(lm("espionage_recall_already_home", city=city_name))
                            done_ids.append(item.get("id"))
                        else:
                            retries = item.get("retries", 0) + 1
                            if retries >= 5:
                                logger.warning(lm("espionage_recall_too_many_attempts",
                                                  city=city_name, types=types))
                                done_ids.append(item.get("id"))
                            else:
                                logger.warning(lm("espionage_recall_refused",
                                                  city=city_name, types=types, n=lm_int(retries)))
                                item["retries"] = retries
                                _retry_recall_later(item)
                        break
                else:
                    # No provideFeedback — check for error entries
                    error_entry = next(
                        (e for e in parsed if isinstance(e, list) and e[0] in ("error", "errorCode")),
                        None
                    )
                    if error_entry:
                        logger.warning(lm("espionage_recall_error",
                                          city=city_name, error=error_entry))
                        _retry_recall_later(item)
                    else:
                        retries = item.get("retries", 0) + 1
                        if retries >= 5:
                            logger.warning(lm("espionage_recall_no_feedback_dropped",
                                              n=lm_int(retries), city=city_name))
                            done_ids.append(item.get("id"))
                        else:
                            logger.warning(lm("espionage_recall_no_feedback",
                                              city=city_name, raw=str(resp)[:400]))
                            item["retries"] = retries
                            _retry_recall_later(item)
            except Exception:
                logger.info(lm("espionage_recall_sent_unparsed", city=city_name))
                done_ids.append(item.get("id"))
        except Exception:
            logger.warning(lm("espionage_recall_exception", city=city_name), exc_info=True)
            _retry_recall_later(item)
    if done_ids:
        try:
            from db_manager import queue_remove
            queue_remove(RECALL_QUEUE, done_ids)
        except Exception:
            logger.error(lm("espionage_recall_queue_cleanup_failed"), exc_info=True)


def process_spy_cycle(session):
    """Progress all spy mission state machines. Called once per bot cycle."""
    for label, fn in [
        ("process_recall_queue",      _process_recall_queue),
        ("check_spy_arrivals",        check_spy_arrivals),
        ("execute_waiting_missions",  execute_waiting_missions),
        ("collect_mission_results",   collect_mission_results),
        ("execute_garrison_missions", execute_garrison_missions),
        ("collect_garrison_results",  collect_garrison_results),
        ("execute_movements_missions", execute_movements_missions),
        ("collect_movements_results",  collect_movements_results),
    ]:
        try:
            fn(session)
        except Exception:
            logger.warning(lm("espionage_step_failed", step=label), exc_info=True)



# ── Import existing safehouse reports ─────────────────────────────────────────

def import_existing_reports(session):
    """
    Fetch all existing espionage reports from the safehouse and import them as
    synthetic DONE missions. Warehouse and garrison reports for the same city are
    merged into a single mission with garrisonResult populated.
    """
    try:
        with open(OWN_CITIES_PATH) as f:
            own_cities = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        logger.warning(lm("espionage_import_no_cities"))
        return

    origin = next(
        (c for c in own_cities if c.get("safehousePosition") is not None),
        None,
    )
    if origin is None:
        logger.warning(lm("espionage_import_no_safehouse"))
        return

    city_id  = str(origin.get("cityId", ""))
    position = origin["safehousePosition"]
    delay = random.randint(2, 5)
    logger.debug(lm("espionage_import_wait", secs=lm_int(delay), city=origin.get("name", "")))
    time.sleep(delay)
    all_reports = _fetch_all_reports(session, city_id, position)
    logger.info(lm("espionage_import_reports_found", n=lm_int(len(all_reports))))

    if not all_reports:
        logger.info(lm("espionage_import_no_reports"))
        return

    world_scan_path = os.path.join(LOGS_DIR, "world_scan.json")
    try:
        with open(world_scan_path) as f:
            world_scan = json.load(f)
        scan_players = world_scan.get("players", [])
    except (FileNotFoundError, json.JSONDecodeError):
        scan_players = []

    scan_lookup: dict = {}
    for p in scan_players:
        key = (p.get("playerName", "").lower(), p.get("islandX"), p.get("islandY"))
        scan_lookup.setdefault(key, []).append(p)

    missions_data = _load_missions()

    # Remove previously imported synthetic missions that have no useful intel
    before = len(missions_data.get("missions", []))
    missions_data["missions"] = [
        m for m in missions_data.get("missions", [])
        if not (
            m.get("importedFromReport")
            and m.get("state") == "DONE"
            and not (m.get("result") or {}).get("resources")
            and not (m.get("result") or {}).get("troops")
            and not m.get("garrisonResult")
        )
    ]
    removed = before - len(missions_data["missions"])
    if removed:
        logger.info(lm("espionage_import_synthetic_removed", n=lm_int(removed)))

    # Latest DONE reportedAt per targetCityId
    latest_done_ts: dict = {}
    for m in missions_data.get("missions", []):
        if m.get("state") == "DONE" and m.get("targetCityId"):
            cid = m["targetCityId"]
            ts = (m.get("result") or {}).get("reportedAt", m.get("dispatchedAt", 0))
            if ts > latest_done_ts.get(cid, 0):
                latest_done_ts[cid] = ts

    n_failed  = 0
    n_no_data = 0
    n_no_scan = 0
    n_no_cid  = 0

    # ── Pass 1: resolve city ID for every valid report ──────────────────────────
    # resolved: list of (target_city_id, island_id_str, report)
    resolved = []
    for report in all_reports.values():
        if not report.get("success"):
            n_failed += 1
            continue
        if report.get("isArrival"):
            n_failed += 1
            continue
        target_owner = report.get("targetOwner")
        island_x     = report.get("islandX")
        island_y     = report.get("islandY")
        if not target_owner or island_x is None or island_y is None:
            n_no_data += 1
            continue

        target_city_id   = report.get("targetCityId") or ""
        city_name_report = report.get("targetCityName", "")
        island_id_str    = ""

        if not target_city_id:
            key = (target_owner.lower(), island_x, island_y)
            candidates = scan_lookup.get(key, [])
            if not candidates:
                n_no_scan += 1
                continue
            matched = next(
                (c for c in candidates if c.get("cityName", "").lower() == (city_name_report or "").lower()),
                candidates[0]
            )
            target_city_id = str(matched.get("cityId", ""))
            island_id_str  = str(matched.get("islandId", ""))
            if not target_city_id:
                n_no_cid += 1
                continue
        else:
            key = (target_owner.lower(), island_x, island_y)
            candidates = scan_lookup.get(key, [])
            if candidates:
                island_id_str = str(candidates[0].get("islandId", ""))

        resolved.append((target_city_id, island_id_str, report))

    # ── Pass 2: group by city — keep latest warehouse + latest garrison ─────────
    # warehouse: reports with resources; garrison: reports where troops is not None
    warehouse_by_city: dict = {}  # city_id → (island_id_str, report)
    garrison_by_city:  dict = {}  # city_id → report

    for target_city_id, island_id_str, report in resolved:
        reported_at = report.get("reportedAt", 0)
        if report.get("troops") is not None:
            # garrison report (troops={} means empty garrison, still a valid report)
            existing = garrison_by_city.get(target_city_id)
            if existing is None or reported_at > existing.get("reportedAt", 0):
                garrison_by_city[target_city_id] = report
        else:
            # warehouse report
            existing = warehouse_by_city.get(target_city_id)
            if existing is None or reported_at > existing[1].get("reportedAt", 0):
                warehouse_by_city[target_city_id] = (island_id_str, report)

    # ── Pass 3: build one synthetic mission per city ────────────────────────────
    all_city_ids = set(warehouse_by_city) | set(garrison_by_city)
    imported = 0
    skipped  = 0

    for target_city_id in all_city_ids:
        w_entry  = warehouse_by_city.get(target_city_id)
        g_report = garrison_by_city.get(target_city_id)

        if w_entry:
            island_id_str, w_report = w_entry
            base_report = w_report
        else:
            # garrison-only city — use garrison report as base
            island_id_str = ""
            base_report   = g_report

        reported_at = max(
            w_entry[1].get("reportedAt", 0) if w_entry else 0,
            g_report.get("reportedAt", 0)   if g_report else 0,
        ) or int(time.time())

        if reported_at <= latest_done_ts.get(target_city_id, 0):
            skipped += 1
            continue

        res    = (w_entry[1].get("resources") if w_entry else None)
        troops = g_report.get("troops") if g_report else None  # None or {} or {unit: count}

        if res and troops is not None:
            mtype = "warehouse+garrison"
        elif res:
            mtype = "warehouse"
        else:
            mtype = "garrison"

        garrison_result = None
        if g_report is not None:
            garrison_result = {
                # Only successful reports reach this point (Pass 1 skips success=False), so this
                # garrison snapshot is a confirmed one — mark it so the farm's garrison_known
                # gate treats it as a real reading, not a failed/suspect scout.
                "success":        True,
                "troops":         troops,
                "targetCityName": g_report.get("targetCityName", base_report.get("targetCityName", "")),
                "reportedAt":     g_report.get("reportedAt", reported_at),
            }

        synthetic = {
            "originCityId":       None,
            "targetCityId":       target_city_id,
            "targetIslandId":     island_id_str,
            "targetPlayerName":   base_report.get("targetOwner", ""),
            "targetCityName":     base_report.get("targetCityName", ""),
            "islandX":            base_report.get("islandX"),
            "islandY":            base_report.get("islandY"),
            "numAgents":          0,
            "state":              "DONE",
            "dispatchedAt":       reported_at,
            "arrivedAt":          reported_at,
            "executeAfter":       reported_at,
            "missionType":        mtype,
            "result": {
                "success":        True,
                "targetCityName": base_report.get("targetCityName", ""),
                "resources":      res or {},
                "reportedAt":     reported_at,
            },
            "garrisonResult":     garrison_result,
            "importedFromReport": True,
        }

        # Replace any older synthetic DONE for this city
        missions_data["missions"] = [
            m for m in missions_data["missions"]
            if not (m.get("targetCityId") == target_city_id
                    and m.get("state") == "DONE"
                    and m.get("importedFromReport"))
        ]
        missions_data["missions"].append(synthetic)
        latest_done_ts[target_city_id] = reported_at
        imported += 1

    _save_missions(missions_data)
    logger.info(lm("espionage_import_done",
                   imported=lm_int(imported), skipped=lm_int(skipped), failed=lm_int(n_failed),
                   no_coords=lm_int(n_no_data), no_scan=lm_int(n_no_scan),
                   no_city_id=lm_int(n_no_cid)))
