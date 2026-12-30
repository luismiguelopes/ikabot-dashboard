#! /usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Target farming (F4): a continuous spy → evaluate → attack → wait → repeat loop per
target, driven by a per-target state machine persisted in SQLite (farm_targets).

Reuses the existing pipelines instead of reimplementing them:
- re-spy by enqueueing into the shared "spy_dispatch" queue (the spy state machine
  drives it to a DONE mission with a fresh report)
- attack by enqueueing into the shared "attack" queue (process_attack_queue dispatches,
  retries, logs to attack_log/loot_log and respects the global pause)

State machine per target:
  IDLE      → when now >= nextRunAt: enqueue a spy → SPYING
  SPYING    → when a fresh DONE report arrives: evaluate loot/garrison;
              worth it → enqueue attack(s) → ATTACKING; else → IDLE (+interval)
              (no report after 6h → IDLE +interval)
  ATTACKING → when troops are estimated back: → IDLE (+interval)
"""

import json
import math
import os
import random
import time

import settings_registry
from empire_utils import LOGS_DIR, lm, lm_int, logger

# P7.1: last-resort backstop, NOT the primary timeout. A live/executing mission is owned by
# the espionage state machine, which terminalises it on its own (FAILED at 12h no-arrival /
# 2h no-report). The farm must never abort a still-live mission earlier than that on a naive
# wall-clock: during downtime the old 6h clock fired on healthy in-flight missions and
# orphaned their reports (the Polis case). So this backstop sits ABOVE the espionage 12h
# limit — it only frees a head if the espionage machine itself somehow never terminated it.
_SPY_TIMEOUT_SECS = 13 * 3600
# Grace after dispatch before a SPYING head with no in-flight mission is treated as stuck.
# Long enough to clear the dispatch-write race and a normal launch; short enough that a
# silently-failed dispatch doesn't pin the whole queue for the full 6h timeout.
_SPY_STUCK_GRACE = 12 * 60
_RELAUNCH_DELAY_RANGE = (1, 15)   # random minutes after troops return before next raid
# Loop mode (F12): a target in mode='loop' is drained aggressively — relaunched a handful of
# SECONDS after its ships dock (jitter, never zero — the anti-detection floor still applies via
# the throttled session) instead of the 1-15 min farm cadence, and with no periodic re-spy.
_LOOP_RELAUNCH_DELAY_RANGE = (30, 120)   # seconds between loop waves
_LOOP_DRY_STRIKES = 2                    # consecutive real returns < min_loot → dry → disable
_SEA_BATTLE_MARGIN_SECS = 20 * 60  # extra troop delay when the blockade must FIGHT combat
                                   # ships (rounds are ~15 min) instead of scaring flee ones
_MAX_SCOUT_FAILS = 3               # consecutive garrison scouts without fleet intel on a
                                   # fleet target before the farm skips the round outright
_SCOUT_ROUND_BACKOFF_CAP = 24 * 3600   # ceiling for the doubling wait between failed scout rounds
_CLEAN_FAIL_RETRY_RANGE = (20, 40)     # minutes × attempt before re-running a mission that failed
                                       # with every agent still parked (discovery risk must decay)
_FLEET_DEFER_RANGE = (30, 60)          # minutes before a fleet target whose raid could not leave
                                       # is scouted again (every retry is a full triple sweep)
_EARLY_RESPY_LEAD = 5 * 60        # spy this long before troops dock, so the report is
                                  # ready on arrival (re-spy rounds skip the post-return wait)
# ── P11.9 Parallel farming ──────────────────────────────────────────────────────
# A small raid sizes its ships to the loot (transporters = ceil(loot/500)), so it leaves many
# trade ships idle. Instead of letting them sit for hours until the single working slot frees,
# the farm may run a SECOND target in parallel. Guard rails (user 2026-11-02):
#   • at most _MAX_CONCURRENT_FARM targets ATTACKING at once (ships committed);
#   • the 2nd slot only opens when there are ≥ _PARALLEL_SHIP_FLOOR free trade ships, so a raid
#     never steals the ships a parallel one still needs;
#   • Case-1 (safe) targets keep priority — the slot is offered by loot/hour, fleet last;
#   • ≤ _MAX_LAUNCHES_PER_CYCLE new game dispatch per cycle: parallel raids open on CONSECUTIVE
#     wakes, never in one burst (anti-detection — a human doesn't fire two attacks the same ms).
# SPYING is NOT a slot: spies use the safehouse, not ships, so a scout never blocks a raid —
# that is why #1 (spying) must step aside for a ready target below it.
# is_fleet_target used to be a one-way ratchet: once set (ships seen, a returning fleet, or a
# bounce) nothing ever cleared it, so a target flagged by one bad inference paid a full triple
# sweep before every raid for ever (18 of 31 targets by 14/11, 9 with no recorded sighting).
# A fleet target now earns its way back: this many CONSECUTIVE complete live sweeps showing no
# ship in port and no fleet due back clear the flag. Any sighting or empty return resets the
# count. `fleetDemoteAfterSweeps` in farm settings overrides; 0 keeps the old ratchet.
_FLEET_DEMOTE_AFTER_SWEEPS = settings_registry.defaults("farm")["fleetDemoteAfterSweeps"]
_MAX_CONCURRENT_FARM = 2
_PARALLEL_SHIP_FLOOR = 50
_PARALLEL_RETRY_BACKOFF = 7 * 60   # all slots busy but no raid return known: retry after this
# Ship floor unmet and no own fleet known to be coming home: the free count can only change by
# chance (a transport we cannot see yet), so retry in a wide random window, not every 7 min.
_SHIPS_UNKNOWN_BACKOFF_RANGE = (15 * 60, 30 * 60)
_DISPATCH_SPACING_RANGE = (15, 30)  # jitter (s) between launches when only the per-cycle cap held
_SLOT_FREE_JITTER_RANGE = (30, 120)  # jitter (s) after the soonest raid return before retrying a held raid
_MAX_LAUNCHES_PER_CYCLE = 1
FARM_SETTINGS_PATH = os.path.join(LOGS_DIR, "farm_settings.json")
MOVEMENTS_PATH = os.path.join(LOGS_DIR, "movements.json")


# Declared once in settings_registry (shared with the dashboard) — P13.30: type, default and
# limits of every farm setting live there. The readers below keep their own guards only
# because tests hand them partial dicts.
_FARM_DEFAULTS = settings_registry.defaults("farm")


def _load_farm_settings():
    return settings_registry.load("farm", FARM_SETTINGS_PATH)


def get_farm_army():
    """User-defined minimal army loadout for the farm: {unitId: qty}.
    Farm targets are pre-scouted safe cities, so a small fixed force is enough — no
    need to empty a city of all its troops. Empty → fall back to all troops."""
    try:
        army = _load_farm_settings().get("army", {})
        return {str(k): int(v) for k, v in army.items() if int(v) > 0}
    except (ValueError, TypeError):
        return {}


# A raid must field at least this fraction of the configured loadout (by unit count), counted on
# the origin's LIVE troops. Below it the army is still out or the wrong city was picked, and a
# token force wastes the whole trade fleet for nothing.
_MIN_ARMY_FRACTION = 0.5


def get_farm_spy_agents():
    """How many spies each farm re-scout sends (from farm settings, default 1)."""
    try:
        return max(1, int(_load_farm_settings().get("spyAgents", _FARM_DEFAULTS["spyAgents"])))
    except (ValueError, TypeError):
        return _FARM_DEFAULTS["spyAgents"]


def get_farm_fleet():
    """User-defined combat-fleet loadout for the blockade wave: {unitId: qty}. A small fixed
    force (e.g. 10 steam rams) drives off flee-ships without exposing the whole fleet. Empty
    → send the origin's entire fleet (legacy behaviour)."""
    try:
        fleet = _load_farm_settings().get("fleet", {})
        return {str(k): int(v) for k, v in fleet.items() if int(v) > 0}
    except (ValueError, TypeError):
        return {}


# A raid sized for N trade ships that leaves with a handful sends the whole army on a
# round trip of hours for a sliver of the loot. Below this fraction of the ships the wave
# was sized for, wait for the fleet instead (P13.8). `minShipFraction` in farm settings.
_MIN_SHIP_FRACTION = _FARM_DEFAULTS["minShipFraction"]


def _min_ship_fraction():
    try:
        return min(1.0, max(0.0, float(_load_farm_settings().get("minShipFraction",
                                                                  _MIN_SHIP_FRACTION))))
    except (ValueError, TypeError):
        return _MIN_SHIP_FRACTION


def _trade_fleet_size():
    """Total trade ships the empire owns (statusSummary.json), or None if unknown."""
    try:
        with open(os.path.join(LOGS_DIR, "statusSummary.json")) as f:
            total = int(json.load(f).get("ships", {}).get("total", 0) or 0)
        return total if total > 0 else None
    except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
        return None


def _min_raid_ships(transporters):
    """Fewest free trade ships a wave that wants `transporters` may leave with (P13.8); 0 when
    the fleet size is unknown. A share of what the wave can actually use: a warehouse bigger
    than the whole fleet "asks" for more ships than exist, and must still go."""
    fleet_size = _trade_fleet_size()
    if not fleet_size:
        return 0
    return math.ceil(min(transporters, fleet_size) * _min_ship_fraction())


def _saved_ship_capacity():
    """Cargo per trade ship from the last empire read (statusSummary.json), or 0."""
    try:
        with open(os.path.join(LOGS_DIR, "statusSummary.json")) as f:
            return max(0, int(json.load(f).get("shipCapacity", 0) or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def _fleet_demote_after():
    try:
        return max(0, int(_load_farm_settings().get("fleetDemoteAfterSweeps",
                                                    _FLEET_DEMOTE_AFTER_SWEEPS)))
    except (ValueError, TypeError):
        return _FLEET_DEMOTE_AFTER_SWEEPS


def _empty_return_strikes():
    """Empty returns in a row after which a target is paused (0 = never)."""
    try:
        return max(0, int(_load_farm_settings().get("emptyReturnStrikes",
                                                    _FARM_DEFAULTS["emptyReturnStrikes"])))
    except (ValueError, TypeError):
        return _FARM_DEFAULTS["emptyReturnStrikes"]


def early_respy_enabled():
    """Pipelined re-spy: scout while the troops return so a re-spy round doesn't pay the
    spy round-trip after they dock. On by default; kill switch in farm settings."""
    return bool(_load_farm_settings().get("earlyRespyEnabled", _FARM_DEFAULTS["earlyRespyEnabled"]))


def _early_report_max_age_secs():
    """How old a pipelined re-spy report may be before a FLEET target stops trusting it.
    When the troops' return is delayed for hours (overnight downtime / inactive hours), a
    "clean port" reading taken during the fleet's dispersal goes stale — the driven-off
    warships are long back — and sending troops on it is a blind raid. Default 2h, override
    via farm settings `earlyReportMaxAgeMins`."""
    try:
        return max(600, int(_load_farm_settings().get(
            "earlyReportMaxAgeMins", _FARM_DEFAULTS["earlyReportMaxAgeMins"])) * 60)
    except Exception:
        return _FARM_DEFAULTS["earlyReportMaxAgeMins"] * 60


def _spy_freshness_secs():
    """P11.7 freshness guard. A confirmed-safe target is raided DIRECTLY on its last scout's
    loot estimate (no periodic re-spy — an inactive owner's warehouse only shrinks, so the
    estimate never drifts optimistically). But if the bot was offline for hours, a co-plunderer
    may have emptied the warehouse meanwhile, so the next direct raid would send the whole army
    round-trip for scraps. Past this scout age, re-scout ONCE before the next direct raid. This
    is NOT a safety guard (reactivation is still caught live by _confirm_inactive) — it only
    saves a wasted wave after downtime. 0 disables it. Default 24h, override `spyFreshnessHours`
    in farm settings."""
    try:
        hours = float(_load_farm_settings().get("spyFreshnessHours",
                                                _FARM_DEFAULTS["spyFreshnessHours"]))
    except (ValueError, TypeError):
        hours = _FARM_DEFAULTS["spyFreshnessHours"]
    return int(hours * 3600) if hours > 0 else 0


def _spy_stale(t, now):
    """True when a confirmed-safe target's last scout is older than the freshness window, so its
    next direct raid should re-scout first (P11.7). Cheap timestamp check — no HTTP. Loop mode
    is exempt: it hammers on real-return intel alone and is short-lived, so a periodic re-scout
    would fight its design (same reason it skips the drainage re-scout)."""
    if str(t.get("mode", "farm")) == "loop":
        return False
    window = _spy_freshness_secs()
    if window <= 0:
        return False
    last = int(t.get("last_spy_at", 0) or 0)
    return last > 0 and now - last > window


def _scout_round_backoff(t, interval):
    """(rounds, wait) for a target whose scout round is being skipped: the wait doubles with
    every consecutive skipped round (interval, 2×, 4×, … up to the cap, never below one
    interval), so an unscoutable target stops burning attempts every interval."""
    rounds = int(t.get("scout_fail_rounds", 0) or 0) + 1
    wait = max(interval, min(interval * (2 ** (rounds - 1)), _SCOUT_ROUND_BACKOFF_CAP))
    return rounds, wait


def _next_round_needs_spy(t):
    """True if the round after the current raid must re-scout: the target currently shows a
    fleet, or it is a known fleet target (its fleet flees and returns, so only a fresh scout
    says whether the port is clean). Same answer in farm and loop mode.

    Safe targets (inactive, no fleet) are never re-spied on a raid count: an inactive owner
    neither produces — the warehouse only shrinks, so the running estimate cannot drift
    optimistically (co-plunderers show up as a small real return, caught by the drainage
    test) — nor gains a fleet or army (game rule); a reactivation is caught by the live
    inactivity check before every raid."""
    return (int(t.get("last_enemy_ships", 0) or 0) > 0
            or int(t.get("is_fleet_target", 0) or 0) == 1)


def _drain_inputs(t):
    """(estimated warehouse, last real return or None) — the two drainage signals, read from
    the loot log. Loop mode sizes its wave to the last real haul."""
    est = _estimated_warehouse(t)
    recent = _recent_return_loot(t)
    if str(t.get("mode", "farm")) == "loop":
        est = max(est, int(recent or 0))
    return est, recent


def idle_decision(t, now, est, recent):
    """What a due IDLE target does next — the ONE definition, used by the scheduler
    (has_due_farm / next_farm_eta) and by the body of process_farm_targets. Pure.

    Returns (action, reason):
      ("raid",  "safe")     direct raid, no scout — needs an attack slot;
      ("scout", "first")    never passed a complete live sweep → full triple sweep;
      ("scout", "fleet")    fleet target / ships seen → always re-scout before troops sail;
      ("scout", "drained")  estimate or last real return below min_loot → check before the
                            last wave goes round-trip for scraps (never in loop mode: its dry
                            test is the run of low real returns);
      ("scout", "stale")    intel looks fine but the last scout is too old (downtime).

    A target is DRAINED when EITHER signal says so: the estimated warehouse (scouted loot
    minus what came home since) is below min_loot, or the last real return itself was —
    troops carry min(warehouse, capacity), so a tiny return proves it is near-empty now."""
    if _never_swept(t):
        return "scout", "first"
    if _next_round_needs_spy(t):
        return "scout", "fleet"
    if str(t.get("mode", "farm")) != "loop":
        min_loot = int(t.get("min_loot", 50000))
        if est < min_loot or (recent is not None and recent < min_loot):
            return "scout", "drained"
    if _spy_stale(t, now):
        return "scout", "stale"
    return "raid", "safe"


def _enabled_targets():
    try:
        from db_manager import farm_list
        return [t for t in farm_list() if t.get("enabled")]
    except Exception:
        logger.error(lm("farm_targets_read_failed"), exc_info=True)
        return []


# Ghost-target cleanup: a drained safe target is disabled + ignored for the re-evaluation window
# (ignoreExpiryDays, 60). Once that window passes the target's fate is decided by the world scan —
# still a listed inactive target → it reappears in the Mundo view for the user to re-add; gone from
# the scan (the game deletes an account after long inactivity, or the owner reactivated) → the
# disabled farm_targets row is dead weight. Prune those dead rows. SAFE against partial/stale
# scans: a target is judged "gone" ONLY on an island the scan actually covered, and only after its
# last real activity is older than the window — never on a just-drained row or an un-scanned island.
_GHOST_CLEANUP_EVERY_SECS = 24 * 3600
_last_ghost_cleanup = 0


def cleanup_ghost_targets():
    """Remove disabled farm targets whose owner's city has vanished from the world scan. Reads
    only local state (no HTTP), and runs at most once per day."""
    global _last_ghost_cleanup
    now = int(time.time())
    if now - _last_ghost_cleanup < _GHOST_CLEANUP_EVERY_SECS:
        return
    _last_ghost_cleanup = now
    try:
        from db_manager import farm_list, farm_remove
        targets = farm_list()
    except Exception:
        logger.error(lm("farm_cleanup_read_failed"), exc_info=True)
        return
    try:
        with open(os.path.join(LOGS_DIR, "world_scan.json")) as f:
            scan = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return
    scanned_islands = {str(i.get("islandId", "")) for i in scan.get("islands", [])}
    if not scanned_islands:
        return   # no island coverage → nothing can be judged "gone"
    scan_city_ids = {str(p.get("cityId", "")) for p in scan.get("players", [])}
    try:
        from espionage_manager import _DEFAULT_IGNORE_EXPIRY_DAYS as _expiry_days
    except Exception:
        _expiry_days = 60
    window = _expiry_days * 86400
    for t in targets:
        if int(t.get("enabled", 0) or 0):
            continue                                         # only disabled (drained/gone) rows
        if str(t.get("island_id", "") or "") not in scanned_islands:
            continue                                         # island not covered → cannot judge
        if str(t.get("target_city_id", "") or "") in scan_city_ids:
            continue                                         # still a listed inactive target → keep
        last = max(int(t.get("last_attack_at", 0) or 0), int(t.get("last_spy_at", 0) or 0))
        if not last or now - last < window:
            continue                                         # never acted on, or still inside window
        farm_remove(str(t.get("target_city_id", "")))
        logger.info(lm("farm_dead_target_removed",
                       city=t.get("target_city_name", t.get("target_city_id", "")),
                       days=lm_int(_expiry_days)))


def has_active_farm():
    return bool(_enabled_targets())


# ── Inactivity confirmation ─────────────────────────────────────────────────────
# A "safe" target (is_fleet_target=0) is raided directly between scouts. The ONLY thing
# that can make it unsafe is the owner stopping being inactive — an inactive player can't
# garrison troops nor receive a deployed fleet (game rule), so no fleet/army can appear.
# So instead of re-spying the garrison we just re-confirm the owner is still inactive.
_SCAN_FRESH_SECS = 48 * 3600


def _scan_says_inactive(target_city_id):
    """Cheap pre-check from world_scan.json (only lists inactive/vacation players). True if
    the target is there in a recent scan; None if unknown/stale (caller confirms live)."""
    try:
        with open(os.path.join(LOGS_DIR, "world_scan.json")) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if int(time.time()) - int(data.get("lastUpdated", 0) or 0) > _SCAN_FRESH_SECS:
        return None
    for p in data.get("players", []):
        if str(p.get("cityId", "")) == str(target_city_id):
            st = p.get("state")
            if st == "vacation":
                return "vacation"
            return st == "inactive"
    return None   # absent → ambiguous (active, or just not scanned)


# Memo so one farm pass (verdict + attack seconds apart) doesn't fetch the same island twice.
_INACTIVE_MEMO_SECS = 120
_inactive_memo = {}   # tid -> (checked_at, True/False)


# tid -> name of the foreign player whose fleet holds the target's port (from the island view).
_port_blockers = {}


def _foreign_port_blocker(city):
    """Name of ANOTHER player whose fleet blocks this city's port, or None. The island view
    carries it as infos.fleetAction = {id, name, tooltip, color: "foreignBlocker"} (seen live on
    ATHLÉTICO 16/11: "Este porto de … está bloqueado pelo jogador …"). That fleet is invisible
    to the spy reports (the garrison lists only the owner's ships, the movements only fleets in
    transit), yet unescorted troops bounce off it — two empty 4h raids after clean full sweeps.
    Our own blockade (colour not "foreign…") is not a blocker."""
    infos = city.get("infos")
    fa = infos.get("fleetAction") if isinstance(infos, dict) else None
    if not isinstance(fa, dict):
        return None
    if str(fa.get("color", "")).lower().startswith("own"):
        return None
    return str(fa.get("name") or "?")


_PORT_BLOCKED_PATH = os.path.join(LOGS_DIR, "farm_port_blocked.json")


def _record_port_blocked(tid, blocker):
    """Keep farm_port_blocked.json ({cityId: {blocker, since, checkedAt}}) in step with what the
    island view shows, so the dashboard can say why the farm leaves a target alone. blocker
    None = the port is free → entry removed. Best effort: never breaks the farm pass."""
    try:
        from empire_utils import atomic_write_json
        try:
            with open(_PORT_BLOCKED_PATH) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        now = int(time.time())
        if blocker is None:
            if tid not in data:
                return
            data.pop(tid)
        else:
            prev = data.get(tid) if isinstance(data.get(tid), dict) else {}
            since = prev.get("since", now) if prev.get("blocker") == blocker else now
            data[tid] = {"blocker": blocker, "since": since, "checkedAt": now}
        atomic_write_json(_PORT_BLOCKED_PATH, data)
    except Exception:
        logger.warning(lm("farm_port_blocked_write_failed"), exc_info=True)


def _clear_blocked_alert(tid):
    try:
        from telegram_notifier import clear_once
        clear_once(f"farm-port-blocked:{tid}")
    except Exception:
        pass


def _confirm_inactive(session, t):
    """Real-time confirmation that the target's owner is still inactive, done immediately
    before EVERY farm action (scout or attack): fetches the island view live and reads the
    city's state at the coordinates. The cached world scan is only a fallback when the live
    fetch fails. Returns True (inactive → farmable), "vacation" (the game REFUSES attacks
    on vacation players — skip the target), "blocked" (inactive, but another player's fleet
    holds the port — skip the target, see _foreign_port_blocker), False (active again →
    unsafe), or None (couldn't tell — caller decides: scout instead of attacking blind)."""
    tid = str(t["target_city_id"])
    if tid in _paused_active:
        # Paused earlier in this pass because its owner showed up active on another of their
        # towns: the pass still holds the stale row, but there is nothing to ask the game.
        return False
    now = time.time()
    hit = _inactive_memo.get(tid)
    if hit and now - hit[0] < _INACTIVE_MEMO_SECS:
        return hit[1]
    island_id = str(t.get("island_id", ""))
    if island_id:
        try:
            from ikabot.helpers.getJson import getIsland
            time.sleep(random.randint(3, 8))
            island = getIsland(session.get("view=island&islandId=" + island_id))
            for c in island.get("cities", []):
                if str(c.get("id", "")) == tid:
                    st = c.get("state")
                    res = "vacation" if st == "vacation" else (st == "inactive")
                    blocker = _foreign_port_blocker(c)
                    if blocker and res is True:
                        _port_blockers[tid] = blocker
                        _record_port_blocked(tid, blocker)
                        res = "blocked"
                    else:
                        _port_blockers.pop(tid, None)
                        _record_port_blocked(tid, None)
                        _clear_blocked_alert(tid)
                    _inactive_memo[tid] = (now, res)
                    return res
        except Exception:
            logger.warning(lm("farm_island_fetch_failed", city=t.get("target_city_name", tid)))
    # The live look failed (or there is no island id): remember the fallback answer too, or
    # every call inside the memo window repeats the failing island request.
    res = _scan_says_inactive(tid)
    _inactive_memo[tid] = (now, res)
    return res


# Targets paused because their owner is active again: {cityId: {player, since}}. The farm
# switches them back on by itself once a world scan reads the owner as inactive again
# (_reactivate_returned_targets); the dashboard reads it to say why a target is off.
_PLAYER_ACTIVE_PATH = os.path.join(LOGS_DIR, "farm_player_active.json")
_paused_active = set()   # tids paused in the current farm pass (cleared at the pass start)


def _load_player_active():
    try:
        with open(_PLAYER_ACTIVE_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_player_active(data):
    try:
        from empire_utils import atomic_write_json
        atomic_write_json(_PLAYER_ACTIVE_PATH, data)
    except Exception:
        logger.warning(lm("farm_player_active_write_failed"), exc_info=True)


def _disable_active_target(t):
    """The owner is active again → none of their towns is farmable. Pause this target and every
    other idle target of the same player at once (one island view is enough to know: the
    others would each cost another request to learn the same), and note them so the farm can
    switch them back on when a world scan sees the owner inactive again. A sibling that is
    mid-scout or mid-raid is left alone: its own pre-action check pauses it."""
    tid = str(t["target_city_id"])
    if tid in _paused_active:
        return
    player = t.get("target_player") or ""
    from db_manager import farm_list, farm_update
    group = [t]
    if player:
        try:
            group += [x for x in farm_list()
                      if x.get("target_player") == player and x.get("enabled")
                      and x.get("state", "IDLE") == "IDLE"
                      and str(x["target_city_id"]) != tid]
        except Exception:
            pass
    now = int(time.time())
    data = _load_player_active()
    names = []
    for x in group:
        xid = str(x["target_city_id"])
        nm = x.get("target_city_name", xid)
        farm_update(x["target_city_id"], {"state": "IDLE", "enabled": 0, "next_action": "spy",
                                          "swept_at": 0, "clean_sweeps": 0,
                                          "respy_launched_at": 0})
        _paused_active.add(xid)
        data[xid] = {"player": player, "since": now}
        logger.warning(lm("farm_player_active", city=nm))
        names.append(nm)
    _save_player_active(data)
    try:
        from telegram_notifier import notify_farm_active
        notify_farm_active(", ".join(names), player)
    except Exception:
        pass


def _scan_inactive_seen():
    """{cityId: seenAt} of the towns the world scan read as inactive. Only entries stamped with
    the time their island was read count: the published scan carries older entries forward
    for islands not (re)read yet, and those say nothing about now."""
    try:
        with open(os.path.join(LOGS_DIR, "world_scan.json")) as f:
            players = json.load(f).get("players", [])
    except (FileNotFoundError, json.JSONDecodeError, OSError, AttributeError):
        return {}
    return {str(p.get("cityId", "")): int(p.get("seenAt") or 0)
            for p in players if p.get("state") == "inactive" and p.get("seenAt")}


def _reactivate_returned_targets():
    """Switch back on the targets paused for an active owner once the world scan has read the
    owner inactive again AFTER the pause. They restart as a first contact (swept_at=0): a
    full sweep before any raid, since the owner may have built up while they were back. A target
    removed from the farm, or switched back on by hand, just leaves the list. No requests."""
    data = _load_player_active()
    if not data:
        return
    from db_manager import farm_list, farm_update
    try:
        targets = {str(x["target_city_id"]): x for x in farm_list()}
    except Exception:
        return
    seen = _scan_inactive_seen()
    now = int(time.time())
    back = {}
    for tid, e in list(data.items()):
        t = targets.get(tid)
        if t is None or t.get("enabled"):
            data.pop(tid)
            continue
        since = int((e or {}).get("since", 0) or 0) if isinstance(e, dict) else 0
        if seen.get(tid, 0) <= since:
            continue
        farm_update(t["target_city_id"], {"enabled": 1, "state": "IDLE", "next_action": "spy",
                                          "swept_at": 0, "clean_sweeps": 0,
                                          "next_run_at": now})
        data.pop(tid)
        _paused_active.discard(tid)
        _inactive_memo.pop(tid, None)
        nm = t.get("target_city_name", tid)
        logger.info(lm("farm_player_inactive_again", city=nm))
        back.setdefault(t.get("target_player") or "", []).append(nm)
    _save_player_active(data)
    for player, names in back.items():
        try:
            from telegram_notifier import notify_farm_reactivated
            notify_farm_reactivated(", ".join(names), player)
        except Exception:
            pass


_VACATION_SKIP_SECS = 24 * 3600


def _skip_vacation_target(t):
    """Vacation mode: the game refuses attacks outright (type=11 'está de férias'), so
    raiding or scouting is pointless — but vacation ends, so instead of disabling the
    target we push it 24h ahead and let the queue advance to the next due target."""
    nm = t.get("target_city_name", t["target_city_id"])
    logger.warning(lm("farm_player_vacation", city=nm))
    from db_manager import farm_update
    farm_update(t["target_city_id"], {"state": "IDLE",
                "next_run_at": int(time.time()) + _VACATION_SKIP_SECS,
                "next_action": "spy"})


_BLOCKED_SKIP_SECS = 6 * 3600


def _skip_blocked_target(t):
    """Another player's fleet holds the port: troops alone bounce, and clearing it means a naval
    battle with an active third player — never the farm's call. Neither scout nor raid; look
    again in a few hours (the island is read anyway before the next action). One alert per
    blockade episode."""
    tid = str(t["target_city_id"])
    nm = t.get("target_city_name", tid)
    blocker = _port_blockers.get(tid, "?")
    logger.warning(lm("farm_port_blocked",
                      city=nm, blocker=blocker, hours=lm_int(_BLOCKED_SKIP_SECS // 3600)))
    try:
        from telegram_notifier import notify_farm_port_blocked
        notify_farm_port_blocked(tid, nm, t.get("target_player", ""), blocker)
    except Exception:
        pass
    from db_manager import farm_update
    farm_update(t["target_city_id"], {"state": "IDLE",
                "next_run_at": int(time.time()) + _BLOCKED_SKIP_SECS,
                "next_action": "spy"})


# ── Exact target matching ───────────────────────────────────────────────────────
# Loot returns, dispatches and fleet movements used to be tied to a target by name SUBSTRING
# (city OR player). That collides: "Town-V" is inside "Town-VII"/"Town-VIII"/"Town-VIV",
# and one player owns several targets — so with two raids in flight a target adopted another
# target's return time / loot, which could even read as a naval bounce. Match by city id when
# the record carries one; otherwise (older rows) by the exact city name plus the player.
_LOOT_KEYS = ("wood", "wine", "marble", "crystal", "sulfur")


def _norm(s):
    return str(s or "").strip().casefold()


def _split_place(label):
    """'City (Player)' (movements.json origin/destination) → (city, player)."""
    label = str(label or "").strip()
    i = label.rfind(" (")
    if i > 0 and label.endswith(")"):
        return label[:i], label[i + 2:-1]
    return label, ""


def _is_target(t, city_id, city, player):
    """True if a record (its city id / city name / player) refers to farm target `t`."""
    tid, cid = str(t.get("target_city_id", "") or ""), str(city_id or "")
    if tid and cid:
        return tid == cid
    name = _norm(t.get("target_city_name"))
    if not name or _norm(city) != name:
        return False
    tp, p = _norm(t.get("target_player")), _norm(player)
    return not tp or not p or tp == p


def _target_loot_rows(t, limit):
    """Loot-log rows that came from this exact target, newest first."""
    # No name pre-filter in SQL: it would hide a renamed city's rows (same id, new name) and let
    # same-named siblings ("Town-VII" for "Town-V") eat the row limit. Read the recent log
    # and match here; `limit` caps the rows RETURNED for this target.
    from db_manager import get_loot_log
    rows = [r for r in get_loot_log(limit=1000)
            if _is_target(t, r.get("from_city_id"), r.get("from_city"), r.get("from_player"))]
    return rows[:limit]


def _movement_place_is_target(t, m, field):
    """field: 'destination' or 'origin' of a movements.json entry."""
    city, player = _split_place(m.get(field))
    cid = m.get("targetCityId" if field == "destination" else "originCityId")
    return _is_target(t, cid, city, player)


def _recent_return_loot(t):
    """ACTUAL loot the last raid on this target brought home (from loot_log), or None if no
    return is recorded since the last attack. Unlike last_loot (the stale SCOUTED warehouse
    total kept for ranking), this reflects how drained the target is RIGHT NOW: troops carry
    min(warehouse, capacity), so a return below min_loot means the warehouse was below the
    threshold when we hit it — the target is drained, even though last_loot is still high."""
    last_atk = int(t.get("last_attack_at", 0) or 0)
    if last_atk <= 0:
        return None
    try:
        for row in _target_loot_rows(t, 30):
            if int(row.get("ts", 0) or 0) < last_atk:
                continue
            return sum(int(row.get(k, 0) or 0) for k in _LOOT_KEYS)
    except Exception:
        return None
    return None


def _consecutive_empty_returns(t):
    """How many of the latest recorded returns from this target came home empty, in a row
    (newest first, stopping at the first one that carried anything)."""
    n = 0
    try:
        for row in _target_loot_rows(t, 10):
            if sum(int(row.get(k, 0) or 0) for k in _LOOT_KEYS) > 0:
                break
            n += 1
    except Exception:
        return 0
    return n


def _returned_since_scout(t):
    """Total loot brought home since the last scout (last_spy_at). Raids only happen after a
    scout's report, so this is exactly what we've drained from the scouted warehouse."""
    since = int(t.get("last_spy_at", 0) or 0)
    if since <= 0:
        return 0
    total = 0
    try:
        for row in _target_loot_rows(t, 100):
            if int(row.get("ts", 0) or 0) < since:
                continue
            total += sum(int(row.get(k, 0) or 0) for k in _LOOT_KEYS)
    except Exception:
        return 0
    return total


def _min_stationed_pool(spy_agents):
    """Below this many agents left at the target, a fresh batch is sent instead of reusing them."""
    return max(3, int(spy_agents or 0) // 2)


# ── Per-raid loot ceiling ─────────────────────────────────────────────────────
# Seen live (07-09/11): EVERY raid comes home with ~206-207k whatever the ship count —
# 6016 ships on Town-VIII, 217 on target C, 1459 on target B all returned ~207k. The game
# caps what one wave carries off (tied to the army sent), so sizing transporters on the
# scouted warehouse (3.5M → ~6000 ships) only parked thousands of trade ships at sea for
# nothing, starving the parallel slot and logistics for hours. When the recent returns
# cluster at a ceiling, size the wave to that ceiling (+ headroom, so a bigger army or a
# rule change shows up as a higher return and the ceiling re-learns itself).


def per_raid_loot_cap(now=None):
    """Loot one wave can bring home, or None if unknown. `lootCapPerRaid` in farm settings
    overrides (>0); otherwise learned from the recent real returns (loot_log)."""
    try:
        manual = int(_load_farm_settings().get("lootCapPerRaid", 0) or 0)
    except (ValueError, TypeError):
        manual = 0
    if manual > 0:
        return manual
    from db_manager import learned_loot_cap
    return learned_loot_cap(now)


def _estimated_warehouse(t):
    """How much loot is likely in the target RIGHT NOW: the scouted warehouse minus what we've
    already brought home since that scout. Ignores regeneration, so it's conservative — it may
    re-scout a touch early, which is far cheaper than sending the whole army round-trip for the
    scraps of an already-drained target (F1). Falls back to the scouted value if unknown."""
    scouted = int(t.get("last_loot", 0) or 0)
    return max(0, scouted - _returned_since_scout(t))


# ── Ship reservation ───────────────────────────────────────────────────────────
# Trade ships ("transporters") are the SAME pool used to pillage and to move resources
# between own cities. Internal logistics (consolidation, wine top-ups, construction
# transports) would otherwise sweep the fleet and starve the farm of ships — but the
# farm GENERATES resources and its raids are time-sensitive, while logistics only moves
# them around and has a freighter fallback the farm doesn't. So logistics must leave a
# reserve of trade ships free for any imminent farm raid. This is the bulletproof part:
# regardless of cycle ordering, logistics can never take the ships the farm is about to
# need.
FARM_RESERVE_HORIZON_MIN = settings_registry.defaults("farm")["reserveHorizonMin"]   # reserve ships for raids becoming due within this window
_MIN_RESERVE_PER_TARGET  = 1


def _reserve_settings():
    """(enabled, horizon_minutes) from farm_settings.json — defaults on, 45 min."""
    s = _load_farm_settings()
    try:
        horizon = max(0, int(s.get("reserveHorizonMin", FARM_RESERVE_HORIZON_MIN)))
    except (ValueError, TypeError):
        horizon = FARM_RESERVE_HORIZON_MIN
    return bool(s.get("shipReserveEnabled", _FARM_DEFAULTS["shipReserveEnabled"])), horizon


def _pending_plunder_transporters(now, horizon_secs):
    """Trade ships already committed to queued army plunders dispatching within horizon."""
    try:
        from db_manager import queue_items
    except Exception:
        return 0
    total = 0
    try:
        for it in queue_items("attack"):
            if it.get("missionType") != "army":
                continue
            tr = int(it.get("transporters", 0) or 0)
            if tr <= 0:
                continue
            if int(it.get("dispatchAfter", 0) or 0) <= now + horizon_secs:
                total += tr
    except Exception:
        pass
    return total


def _launch_need(t):
    """Fewest trade ships the next raid on `t` can leave with, from its loot estimate; 0 if unknown."""
    if int(t.get("last_loot", 0) or 0) <= 0:
        return 0
    cap = _saved_ship_capacity()
    if cap <= 0:
        return 0
    loot = min(_estimated_warehouse(t), per_raid_loot_cap() or float("inf"))
    return _min_raid_ships(math.ceil(loot / cap)) if loot > 0 else 0


def _ships_to_reserve(t, now, horizon):
    """Trade ships logistics must leave for the next raid on `t` (0 = nothing imminent).

    `last_transporters` alone is not enough: it is what the LAST raid took (1 or 2 ships on a
    drained warehouse), so a raid needing 162 had 2 reserved and the wine buyer took every ship
    that came home. A raid that is ready but held (next_action "attack") keeps the ships it needs
    to leave even when its retry is hours away: that retry IS the fleet's return, and a purchase
    made meanwhile would be out for hours again."""
    if t.get("state", "IDLE") == "ATTACKING":
        return 0                            # its ships are already gone
    if int(t.get("next_run_at", 0) or 0) <= now + horizon:
        return max(_MIN_RESERVE_PER_TARGET, int(t.get("last_transporters", 0) or 0),
                   _launch_need(t))
    return _launch_need(t) if t.get("next_action") == "attack" else 0


def farm_ship_reserve(now=None):
    """How many trade ships internal logistics must leave free for the farm right now.

    Counts queued army plunders plus enabled farm targets whose next raid is due within
    the reserve horizon or is ready and waiting for ships (see _ships_to_reserve). Targets currently out on a raid (ATTACKING) aren't counted — their
    ships are already gone. Returns 0 when the reserve is disabled or nothing is imminent.
    Over-reserving is safe (logistics falls back to freighters); under-reserving starves
    the farm, so when a target's transporter count is unknown we still reserve a floor."""
    enabled, horizon_min = _reserve_settings()
    if not enabled:
        return 0
    if now is None:
        now = int(time.time())
    horizon = horizon_min * 60
    reserve = _pending_plunder_transporters(now, horizon)
    targets = _enabled_targets()
    # Only as many raids as there are free attack slots can leave: the sum over EVERY due
    # target (overdue ones included) used to exceed the whole fleet whenever a few targets
    # were waiting, so consolidation, the building queue and non-critical wine never got a
    # trade ship. Reserve for the free slots only — the largest needs, so the bound holds
    # whichever target the farm picks.
    slots = _attack_slots_free(targets)
    needs = sorted((_ships_to_reserve(t, now, horizon) for t in targets), reverse=True)
    return reserve + sum(needs[:slots])


def apply_ship_reserve(ships_available, label, now=None):
    """Subtract the farm reserve from a logistics ship budget, logging when it bites.
    Returns the trade ships logistics may use this round (freighters are unaffected)."""
    try:
        reserve = farm_ship_reserve(now)
    except Exception:
        reserve = 0
    if reserve <= 0 or ships_available <= 0:
        return ships_available
    usable = max(0, ships_available - reserve)
    if usable < ships_available:
        logger.info(lm("farm_ship_reserve",
                       label=label, reserved=lm_int(reserve), usable=lm_int(usable)))
    return usable


def _movements_decoys_ok(city):
    """True when `city` can pay the decoys the movements leg would use (sulfur, read locally)."""
    try:
        from espionage_manager import decoys_affordable, MISSION_MOVEMENTS, _load_espionage_settings
        wanted = int(_load_espionage_settings().get("spyMaxDecoys", 2))
        return wanted > 0 and decoys_affordable(city.get("cityId"), MISSION_MOVEMENTS, wanted) >= wanted
    except Exception:
        return False


def _pick_spy_origin(own_cities, spy_counts, target, want=1, need_movements=False):
    """Closest own city that has a safehouse and spies available to send — preferring one that
    can field all `want` spies (a short scout runs every leg on worse odds), then, when the scout
    reads movements, one that can pay that leg's decoys: without them the leg is a coin flip
    that costs half the pool (target J, 25/11: 49% from a city with no sulfur).

    Ties on distance (all own cities often share one island, hence identical
    coordinates) go to the city with the MOST spies at home — never just the first in
    the list, which sent every scout from a city holding a single spy and had the
    server reject the rest once that spy was gone."""
    by_city = spy_counts.get("byCityId", {})
    tx, ty = target.get("island_x", 0), target.get("island_y", 0)
    best, best_key = None, None
    for c in own_cities:
        if c.get("safehousePosition") is None:
            continue
        counts = by_city.get(str(c.get("cityId")), {})
        avail = counts.get("inDefense")
        if avail is None:
            avail = counts.get("available")
        if not avail or avail <= 0:
            continue
        d = (c.get("x", 0) - tx) ** 2 + (c.get("y", 0) - ty) ** 2
        no_decoys = bool(need_movements) and not _movements_decoys_ok(c)
        key = (int(avail) < want, no_decoys, d, -int(avail))
        if best_key is None or key < best_key:
            best_key, best = key, c
    return best


def _latest_done_report(missions, target_city_id, since):
    """Latest DONE mission for the target with a report newer than `since`."""
    best, best_ts = None, since
    for m in missions:
        if m.get("state") != "DONE":
            continue
        # Only a mission a real spy ran counts as the farm's scout. An IMPORTED report is an
        # old page re-read today, so one "import reports"
        # click during a SPYING wait used to be evaluated as the fresh scout — a stale garrison
        # passed the gate, and a garrison-only import (no resources) read as "drained".
        if m.get("importedFromReport"):
            continue
        if str(m.get("targetCityId", "")) != str(target_city_id):
            continue
        res = m.get("result") or {}
        # reportedAt is the game's own date for the report (server clock); the execution
        # time is ours. A report cannot predate the execution that produced it, so take the
        # later of the two — a clock difference with the server must not hide a fresh report.
        # A run resumed at a later leg (warehouse kept from the previous attempt, or skipped)
        # is as new as its newest leg.
        gres = m.get("garrisonResult") or {}
        ts = (max(int(res.get("reportedAt") or 0), int(m.get("executedAt") or 0),
                  int(gres.get("reportedAt") or 0) if isinstance(gres, dict) else 0,
                  int(m.get("garrisonExecutedAt") or 0), int(m.get("movementsExecutedAt") or 0))
              or m.get("dispatchedAt") or 0)
        if ts >= best_ts:
            best, best_ts = m, ts
    return best


# A verified full sweep may stand in for the first live scout for this long — NON-fleet targets
# only (a fleet target is always re-scouted live, see _recent_full_sweep). 24h is the same window
# the farm already trusts for a confirmed-safe target (spyFreshnessHours): an inactive owner can't
# gain a fleet, and reactivation is caught live by _confirm_inactive before every scout and raid.
_SWEEP_REUSE_MAX_AGE = 24 * 3600


def _recent_full_sweep(missions, t, now):
    """A verified COMPLETE sweep already on file for a never-scouted target, or None.

    A first-contact target needs the full triple sweep (warehouse + garrison + movements) before
    any raid. If the owner already ran exactly that — every leg succeeded, see
    espionage_manager.full_sweep_at — redoing it only burns minutes, so it stands in for the
    first live scout, provided it is under 24 hours old and the target is not a fleet target.
    It is judged on the NEWEST
    report for the target (the one the farm would evaluate): a newer, incomplete report
    supersedes an older complete one. Returns (mission, oldest_leg_timestamp), else None → the
    normal live scout. The farm still runs its usual gate (garrison_known and movements_ok)."""
    from espionage_manager import full_sweep_at
    # A fleet target is NEVER trusted from an earlier sweep: its fleet flees and returns, so it
    # is re-scouted live before every raid. (An 8h-old sweep of a fleet target was reused on
    # 07/11 after a state reset zeroed last_spy_at — that raid went out blind.)
    if int(t.get("is_fleet_target", 0) or 0) == 1:
        return None
    m = _latest_done_report(missions, t["target_city_id"], now - _SWEEP_REUSE_MAX_AGE)
    if not m:
        return None
    oldest = full_sweep_at(m)
    if oldest is None or now - oldest > _SWEEP_REUSE_MAX_AGE:
        return None
    # Same rule for a target that is about to BECOME a fleet target: a sweep that saw ships in
    # port, or a fleet due back, sizes a blockade — that needs a live reading, not one up to a
    # day old. (Such targets can be added from the Targets page since 16/11.)
    from attack_manager import _classify_enemy_fleet
    gres = m.get("garrisonResult") or {}
    if sum(_classify_enemy_fleet(gres.get("troops") or {}, gres.get("fleet"))) > 0:
        return None
    if (m.get("movementsResult") or {}).get("enemyReturnAt"):
        return None
    return m, oldest


# A fleet target's warehouse is only re-inspected when the estimate can't be trusted: an
# inactive owner produces nothing, so the warehouse only shrinks by what our raids bring home
# (loot_log). Re-read it when the estimate nears the floor, a return came back short (someone
# else is plundering too), or the last real reading is older than this.
_WAREHOUSE_READING_MAX_AGE = 24 * 3600


def _last_warehouse_reading_at(missions, target_city_id):
    """When the warehouse of this target was last actually read by a spy (0 = never)."""
    best = 0
    for m in missions or []:
        if str(m.get("targetCityId", "")) != str(target_city_id) or m.get("importedFromReport"):
            continue
        res = m.get("result") or {}
        if res.get("success") and isinstance(res.get("resources"), dict) and res.get("resources"):
            best = max(best, int(res.get("reportedAt") or m.get("executedAt") or 0))
    return best


def warehouse_scout_needed(t, missions, now, est, recent, cap):
    """False when a fleet target's next scout can skip the warehouse leg and use the estimate.
    Pure. Only for an already-swept fleet target in farm mode, with the estimate worth at least
    three thresholds and two full waves, no short return since, and a real reading < 24h old."""
    if int(t.get("is_fleet_target", 0) or 0) != 1 or _never_swept(t):
        return True
    if str(t.get("mode", "farm")) == "loop":
        return True
    min_loot = int(t.get("min_loot", 50000) or 0)
    if recent is not None and recent < min_loot:
        return True
    if est < max(3 * min_loot, 2 * int(cap or 0)):
        return True
    last = _last_warehouse_reading_at(missions, t["target_city_id"])
    return last <= 0 or now - last > _WAREHOUSE_READING_MAX_AGE


# The driven-off fleet's absence (disperse_min) is learned per target from what a movements
# report actually shows after our blockade landed: the prediction is re-timed to the real
# blockade departure by the attack manager, so the gap between prediction and the report is
# the error in disperse_min.
_DISPERSE_MIN_BOUNDS = (60, 600)
_DISPERSE_MATCH_WINDOW = 3 * 3600   # a report this far off is a different event, not a correction


def learned_disperse_min(t, observed_return_at, now):
    """New disperse_min (minutes) for this target from an observed enemy-fleet return, or None
    when the observation can't be tied to our last blockade. Pure."""
    predicted = int(t.get("enemy_return_at", 0) or 0)
    current = max(1, int(t.get("disperse_min", 240) or 240))
    last_atk = int(t.get("last_attack_at", 0) or 0)
    if predicted <= 0 or last_atk <= 0 or not observed_return_at:
        return None
    landed = predicted - current * 60
    if landed < last_atk or landed > now:
        return None   # the prediction isn't from a blockade of ours that already landed
    err = int(observed_return_at) - predicted
    if abs(err) > _DISPERSE_MATCH_WINDOW or abs(err) < 5 * 60:
        return None
    lo, hi = _DISPERSE_MIN_BOUNDS
    return int(max(lo, min(hi, current + err / 60)))


def _free_ships(session):
    """Live count of free transport ships — the farm must not launch a sea raid while
    the previous raid's ships are still returning (would fail with type=11)."""
    try:
        from ikabot.helpers.naval import getAvailableShips
        return int(getAvailableShips(session))
    except Exception:
        return 0


def _real_return_eta(target):
    """Read the ACTUAL arrival time of our returning raid from movements.json — accounts
    for the game's real speeds and the loot-loading time. A returning plunder keeps the
    enemy in `destination` (origin stays our launching city), so match the target there.
    Returns the soonest arrival ts, or None if no return is in flight."""
    try:
        with open(MOVEMENTS_PATH) as f:
            movements = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    best = None
    for m in movements:
        if not m.get("isOwn") or m.get("direction") != "<-":
            continue
        if _movement_place_is_target(target, m, "destination"):   # the enemy this raid hit
            arr = m.get("arrivalTime", 0)
            if arr and (best is None or arr < best):
                best = arr
    return best


_RAID_GRACE_SECS = 5 * 60   # let movements populate before trusting "no movement = home"


def _raid_in_flight(target):
    """True if ANY own movement (outbound OR returning) involves this target — i.e. the raid
    isn't home yet. Used to detect when an overshooting return estimate has already elapsed:
    no movement to/from the target + grace passed = troops are back, don't keep waiting."""
    try:
        with open(MOVEMENTS_PATH) as f:
            movements = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return False
    for m in movements:
        if not m.get("isOwn"):
            continue
        if any(_movement_place_is_target(target, m, fld) for fld in ("destination", "origin")):
            return True
    return False


_MOVEMENTS_FRESH_SECS = 10 * 60


def _movements_fresh(now):
    """True if movements.json was written recently. A failed movements read now leaves the
    old file in place (it used to be overwritten with an empty list), so "no movement to the
    target" only means "the troops are home" when the file is actually fresh."""
    try:
        return now - os.path.getmtime(MOVEMENTS_PATH) <= _MOVEMENTS_FRESH_SECS
    except OSError:
        return False


def _queued_raid(target):
    """The army wave for this target still waiting in the attack queue, or None. While it is
    there the troops have NOT left: the attack manager may be deferring it (no free ships) or
    holding it for its blockade. Without this look the farm saw "no movement after 5 minutes",
    declared the raid over, and queued a second one on top of the first."""
    try:
        from db_manager import queue_items
        tid = str(target.get("target_city_id", ""))
        for it in queue_items("attack"):
            if (str(it.get("targetCityId", "")) == tid and it.get("missionType", "army") == "army"
                    and it.get("targetType", "enemy") != "own"):
                return it
    except Exception:
        pass
    return None


def _attack_was_sent(target):
    """True if a successful dispatch to this target was logged since the farm queued the raid.

    The farm marks a target ATTACKING when it ENQUEUES the raid; the attack manager sends it later
    and may defer it (no free ships, wine reserve) and finally drop it after repeated deferrals.
    Only an actual dispatch reaches attack_log, so its absence means the troops never left.
    Without this check a dropped raid looked like "troops back with no loot" and was read as a
    naval bounce (Castle, 07/11), reclassifying a clean target as a fleet target for nothing.
    Unknown (log unreadable) → True, i.e. the legacy behaviour."""
    try:
        from db_manager import get_attack_log
        since = int(target.get("last_attack_at", 0) or 0) - 120
        for r in get_attack_log(limit=300):   # no SQL name filter — see _target_loot_rows
            if not _is_target(target, r.get("target_city_id"), r.get("target_city"),
                              r.get("target_player")):
                continue
            if r.get("success") and int(r.get("ts", 0) or 0) >= since:
                return True
        return False
    except Exception:
        return True


def _soonest_own_return(now):
    """Arrival time of the first own fleet coming home (a raid or a transport — both bring
    trade ships back), read from movements.json; None when none is known."""
    try:
        with open(MOVEMENTS_PATH) as f:
            movements = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    arrivals = [int(m.get("arrivalTime") or 0) for m in movements
                if isinstance(m, dict) and m.get("isOwn") and m.get("direction") == "<-"]
    arrivals = [a for a in arrivals if a > now]
    return min(arrivals) if arrivals else None


def _ships_back_eta(target, now, session=None, first_city_id=None):
    """When to retry an attack that's blocked on ships: the real return arrival from the
    movements API (so we wake exactly when the fleet lands). This target's own raid first; else
    any own fleet coming home, since a transport or a market purchase holds the same trade ships.
    With none known, a wide random window: each retry costs live reads and the free count can
    only change by chance (retrying every 5-15 min went on for 7 hours on 27/12). Refreshes movements first (rate-limited across targets) so the
    just-launched raid's return is actually in the data."""
    if session and first_city_id and now - getattr(_ships_back_eta, "_last_refresh", 0) > 90:
        _ships_back_eta._last_refresh = now
        try:
            from empire_collector import refresh_movements
            refresh_movements(session, first_city_id)
        except Exception:
            pass
    eta = _real_return_eta(target)
    if not eta or eta <= now:
        eta = _soonest_own_return(now)
    if eta:
        return eta + random.randint(30, 90)   # small buffer after the fleet docks
    return now + random.randint(*_SHIPS_UNKNOWN_BACKOFF_RANGE)


def _spy_is_stuck(t, now):
    """A SPYING head whose spy has neither returned a report nor left any in-flight mission:
    the dispatch silently failed or the mission record vanished. Past the grace window this
    is a dead head that must be released so the queue advances — without waiting the full
    6h timeout. (A genuinely in-flight spy always has a live mission, so this never fires
    on a healthy wait.)"""
    disp = int(t.get("spy_dispatched_at", 0))
    if now - disp <= _SPY_STUCK_GRACE:
        return False
    try:
        from espionage_manager import has_live_mission
        # ANY live mission on the target counts, whenever it was dispatched: the farm may be
        # waiting on spies sent earlier (re-arming parked spies defers to a mission already
        # in flight). Counting only missions dispatched after this round began called that
        # wait "stuck" and restarted the round every ~25 min (target A, 15/11).
        return not has_live_mission(t["target_city_id"], 0)
    except Exception:
        return False


def _spy_report_ready(missions, t, now):
    """True if a SPYING target has a fresh report, has timed out, or is a dead head."""
    if _latest_done_report(missions, t["target_city_id"], int(t.get("spy_dispatched_at", 0)) - 120):
        return True
    if now - int(t.get("spy_dispatched_at", 0)) > _SPY_TIMEOUT_SECS:
        return True
    return _spy_is_stuck(t, now)


# ── Pure queue: one active target at a time ─────────────────────────────────────
# Farming all targets in parallel made them fight over one city's trade-ship pool and
# spin re-spying with "0 navios". Instead we drain ONE target at a time: pick the best
# loot/hour target, hammer it until its scouted loot falls below min_loot, then disable
# it for good and move to the next. Priority is dynamic — it re-ranks as fresh spy reports
# update last_loot, without waiting to scout every target first.

_DEFAULT_ROUND_TRIP = 4 * 3600   # fallback when a target's real travel time isn't known yet


def _round_trip_secs(t):
    """Round-trip travel estimate for loot/hour ranking. Uses the real one-way troop time
    measured on the last raid (×2) when known, else a neutral default."""
    j = int(t.get("last_troop_journey", 0) or 0)
    return j * 2 if j > 0 else _DEFAULT_ROUND_TRIP


def _priority_score(t):
    """Loot per second: higher = attacked first. Targets with no scouted loot yet score 0
    (they wait until nothing better is known), but are still spied/attacked when they reach
    the head — the per-target state machine always scouts before committing troops."""
    return int(t.get("last_loot", 0) or 0) / max(1, _round_trip_secs(t))


def _queue_head(targets):
    """The single target the farm works right now: the one already mid-cycle (SPYING/
    ATTACKING — its ships/spies are committed), else the highest loot/hour target. None if
    the list is empty. Tie-break by last_loot then creation order (stable)."""
    if not targets:
        return None
    active = [t for t in targets if t.get("state", "IDLE") != "IDLE"]
    if active:
        return active[0]
    # Among IDLE targets prefer the DUE ones: a rich target rescheduled into the future
    # (vacation skip, retry backoff) must not block due targets behind it.
    now = int(time.time())
    due = [t for t in targets if now >= int(t.get("next_run_at", 0) or 0)]
    pool = due or targets
    # Loop targets (F12) jump the queue ahead of regular farm targets: a drain campaign is
    # meant to finish fast, so it gets first claim on the single working slot (and, via the
    # ship reserve, on trade ships) until it dries up.
    return max(pool, key=lambda t: (1 if str(t.get("mode", "farm")) == "loop" else 0,
                                    _priority_score(t), int(t.get("last_loot", 0) or 0),
                                    -int(t.get("created_at", 0) or 0)))


def _attack_slots_free(targets):
    """P11.9: how many more targets may enter ATTACKING right now, by the concurrency cap
    alone (the ship floor is checked at launch time, not here — the scheduler must not do an
    HTTP getAvailableShips on every poll)."""
    attacking = sum(1 for t in targets if t.get("state") == "ATTACKING")
    return max(0, _MAX_CONCURRENT_FARM - attacking)


def _never_swept(t):
    """First contact = the target has NEVER passed a confirmed full live sweep (garrison
    success + completed movements leg) through the SPYING gate. Deliberately NOT
    last_spy_at == 0: last_spy_at is stamped when a scout is DISPATCHED, so a first scout that
    failed left it non-zero and the target fell straight into the direct-raid path with no
    sweep at all — unescorted troops bounced off the local fleet (target G, 10/11)."""
    return int(t.get("swept_at", 0) or 0) == 0


def _idle_needs_attack_slot(t, now):
    """P11.9: whether a due IDLE target's next move is a direct RAID (consumes an attack slot)
    rather than a scout (spies, no slot) — so the scheduler only withholds a wake for a
    would-be raid when both slots are busy. Asks idle_decision, the same function the body
    runs, instead of mirroring its conditions by hand."""
    est, recent = _drain_inputs(t)
    return idle_decision(t, now, est, recent)[0] == "raid"


def _farm_working_set(targets, now):
    """P11.9: the targets to advance this cycle, replacing the single queue head. SPYING and
    ATTACKING targets are ALWAYS advanced — a scout (safehouse, no ships) must never block a
    raid, and an in-flight raid must be checked for its return. The due IDLE targets are then
    offered by priority (loop first, then loot/hour, then last_loot) so a free attack slot opens
    on the next-best target instead of idling behind a committed head. Launch gating (cap, ship
    floor, per-cycle burst) happens in the body, not here."""
    active = [t for t in targets if t.get("state", "IDLE") != "IDLE"]
    idle_due = [t for t in targets if t.get("state", "IDLE") == "IDLE"
                and now >= int(t.get("next_run_at", 0) or 0)]
    idle_due.sort(key=lambda t: (1 if str(t.get("mode", "farm")) == "loop" else 0,
                                 _priority_score(t), int(t.get("last_loot", 0) or 0),
                                 -int(t.get("created_at", 0) or 0)),
                  reverse=True)
    return active + idle_due


def has_due_farm():
    """Precise due-check for smart_sleep — True when ANY target the working set would advance is
    actually ready to act (P11.9: no longer just the single head). A due IDLE target only counts
    when an attack slot is free, so both slots busy → the farm sleeps on returns/reports."""
    targets = _enabled_targets()
    if not targets:
        return False
    now = int(time.time())
    slot_free = _attack_slots_free(targets) > 0
    missions = None
    for t in targets:
        st = t.get("state", "IDLE")
        if st == "ATTACKING":
            ra = int(t.get("attack_return_at", 0))
            if now >= ra:
                return True
            if (early_respy_enabled() and int(t.get("respy_launched_at", 0)) == 0
                    and _next_round_needs_spy(t) and now >= ra - _EARLY_RESPY_LEAD):
                return True
        elif st == "SPYING":
            if missions is None:
                from espionage_manager import _load_missions
                missions = _load_missions().get("missions", [])
            if _spy_report_ready(missions, t, now):
                return True
        elif now >= int(t.get("next_run_at", 0)):   # IDLE and due
            # A would-be raid only counts when an attack slot is free; a scout always wakes.
            if slot_free or not _idle_needs_attack_slot(t, now):
                return True
    return False


def next_farm_eta():
    """Soonest wake time across the working set (P11.9: every target, not just the head) —
    IDLE next run (only while an attack slot is free), ATTACKING return / early-respy, SPYING
    stuck-backstop. A live spy's report wake is driven by spy_eta elsewhere; the SPYING value
    here is the backstop that re-evaluates a dead mission at its grace/timeout deadline."""
    targets = _enabled_targets()
    if not targets:
        return None
    now = int(time.time())
    slot_free = _attack_slots_free(targets) > 0
    etas = []
    for t in targets:
        st = t.get("state", "IDLE")
        if st == "SPYING":
            disp = int(t.get("spy_dispatched_at", 0))
            grace = disp + _SPY_STUCK_GRACE
            etas.append(max(now, grace if now < grace else disp + _SPY_TIMEOUT_SECS))
        elif st == "ATTACKING":
            ra = int(t.get("attack_return_at", 0))
            if (early_respy_enabled() and int(t.get("respy_launched_at", 0)) == 0
                    and _next_round_needs_spy(t)):
                etas.append(max(ra - _EARLY_RESPY_LEAD, now))
            else:
                etas.append(max(ra, now))
        elif slot_free or not _idle_needs_attack_slot(t, now):   # IDLE: scouts always, raids only
            etas.append(max(int(t.get("next_run_at", 0) or 0), now))   # when a slot is free
    return min(etas) if etas else None


# Per-ship cargo capacity only changes with research, but it was asked of the game (one page
# load) on EVERY farm pass — and the farm passes run every minute or so while it works.
_SHIP_CAP_TTL = 6 * 3600
_ship_cap_cache = {}


def _ship_capacity(session):
    """Cargo per trade ship, read from the game at most every _SHIP_CAP_TTL."""
    now = time.time()
    if _ship_cap_cache.get("cap") and now - _ship_cap_cache.get("at", 0) < _SHIP_CAP_TTL:
        return _ship_cap_cache["cap"]
    try:
        from ikabot.helpers.pedirInfo import getShipCapacity
        cap, _ = getShipCapacity(session)
        if cap > 0:
            _ship_cap_cache.update(cap=int(cap), at=now)
            return int(cap)
    except Exception:
        pass
    return _ship_cap_cache.get("cap") or 500


def process_farm_targets(session, in_active_hours=True):
    if not in_active_hours:
        return
    from empire_utils import is_paused
    if is_paused():
        return
    cleanup_ghost_targets()   # prune dead rows (once/day); runs even with no enabled targets left
    _paused_active.clear()
    _reactivate_returned_targets()   # before the read: a target switched back on runs now
    targets = _enabled_targets()
    if not targets:
        return

    import json
    from db_manager import farm_update, queue_add
    from espionage_manager import _load_missions, SPY_COUNTS_PATH, OWN_CITIES_PATH
    from attack_manager import (
        _build_troop_units, _build_fleet_units, _classify_enemy_fleet, _calc_travel_secs,
        MILITARY_JSON_PATH,
    )

    def _load(path, default):
        try:
            with open(path) as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    own_cities  = _load(OWN_CITIES_PATH, [])
    spy_counts  = _load(SPY_COUNTS_PATH, {})
    military    = _load(MILITARY_JSON_PATH, {})
    missions    = _load_missions().get("missions", [])
    first_city_id = str(own_cities[0]["cityId"]) if own_cities else None
    farm_army   = get_farm_army()   # {} → send all troops (legacy behaviour)
    spy_agents  = get_farm_spy_agents()
    now = int(time.time())

    ship_cap = _ship_capacity(session)

    def _enqueue_attack(t, loot, enemy_ships, combat_ships=0):
        """Pick origin, build units and enqueue the attack(s). Returns (return_at,
        transporters) or None if no usable origin. Cadence is the real round-trip.
        combat_ships > 0 → the blockade wave has to FIGHT (not just scare off flee
        ships), so the troops get an extra battle margin before sailing."""
        name = t.get("target_city_name", t["target_city_id"])
        ix, iy = t.get("island_x", 0), t.get("island_y", 0)

        refreshed = set()   # cities whose military counts were fetched live during this call

        def _units(city_name):
            """(loadout units this city could send, all its troops, has a combat fleet) from the
            CURRENT military data. 'Sendable' is capped per unit at the configured quantity, so a
            city is judged on what a raid would actually field."""
            m = military.get("byCityName", {}).get(city_name, {})
            troops = m.get("troops", {}) or {}
            amt = lambda u: int((troops.get(u) or {}).get("amount", 0) or 0)
            total = sum(int((v or {}).get("amount", 0) or 0) for v in troops.values())
            sendable = (sum(min(q, amt(u)) for u, q in farm_army.items()) if farm_army else total)
            has_fleet = any(int((v or {}).get("amount", 0) or 0) > 0
                            for v in (m.get("fleet", {}) or {}).values())
            return sendable, total, has_fleet

        def _last_raid_origin():
            """Name of the city the last successful raid left from (it may hold the army)."""
            try:
                from db_manager import get_attack_log
                for r in get_attack_log(limit=20):
                    if r.get("success") and r.get("mission_type", "army") == "army":
                        return r.get("origin_city") or ""
            except Exception:
                pass
            return ""

        def _live_refresh(c):
            nm, cid = c.get("name", ""), str(c.get("cityId"))
            if nm in refreshed:
                return
            try:
                from empire_collector import refresh_city_military
                fresh = refresh_city_military(session, cid, nm)
                if fresh:
                    military.setdefault("byCityName", {})[nm] = fresh
            except Exception:
                pass
            refreshed.add(nm)

        def _pick_origin(needs_fleet):
            """The city holding the most military units for this raid — always, not a fixed city.

            The 8h military cache lags troops that were out on a raid when it was written, so a
            city that really holds the army can look empty (and a city with a handful of mortars
            can look best). So: rank by the cache, but confirm the best few LIVE, always including
            the city the previous raid left from, and choose by the live counts. Stops early once
            a city can field the whole loadout (nothing can beat that)."""
            cities = [c for c in own_cities if c.get("name")]
            ranked = sorted(cities, key=lambda c: _units(c["name"])[:2], reverse=True)
            cand = ranked[:3]
            last = _last_raid_origin()
            if last and all(c["name"] != last for c in cand):
                cand += [c for c in cities if c["name"] == last][:1]
            loadout = sum(farm_army.values()) if farm_army else 0
            best, best_key = None, None
            for i, c in enumerate(cand):
                if i:
                    time.sleep(random.randint(2, 5))
                _live_refresh(c)
                sendable, total, has_fleet = _units(c["name"])
                if needs_fleet and not has_fleet:
                    continue
                key = (sendable, total)
                if best is None or key > best_key:
                    best, best_key = c, key
                if loadout and sendable >= loadout:
                    break
            if best is None or best_key[0] <= 0:
                return None
            return (best.get("name", ""), str(best.get("cityId")), best.get("x", 0), best.get("y", 0))

        # ── F4.b: decide whether this wave needs a blockade first ───────────────
        # enemy_ships>0  → fleet present now → blockade first.
        # enemy_ships==0 on a known fleet-target whose fleet is still dispersed
        #   (enemy_return_at in the future) → troops only, AS LONG AS they land before the
        #   fleet returns; if it would return first, clear the port again with a blockade.
        need_fleet = enemy_ships > 0
        ret_at = int(t.get("enemy_return_at", 0))
        if enemy_ships == 0 and ret_at > now:
            troop_j = int(t.get("last_troop_journey", 0))
            if troop_j <= 0 or now + troop_j + 300 >= ret_at:
                need_fleet = True   # fleet back too soon (or timing unknown) → re-blockade
        # Defence in depth for the stale-intel case: on a known fleet-target whose dispersed
        # fleet has ALREADY returned (enemy_return_at in the past) AND whose scout is no longer
        # fresh, a 0-ship reading is not credible — the warships are back. Clear the port with
        # a blockade instead of sending troops blind. A genuinely fresh scout (spy_age ~0) is
        # trusted and skips this, so it never over-blockades a port that is really empty.
        if (enemy_ships == 0 and int(t.get("is_fleet_target", 0)) == 1
                and ret_at and ret_at <= now
                and now - int(t.get("last_spy_at", 0) or 0) > _early_report_max_age_secs()):
            need_fleet = True

        origin = _pick_origin(need_fleet)
        if not origin:
            return None
        origin_name, origin_id, ox, oy = origin

        # Size troops/fleet from LIVE origin counts: the 8h military cache lags the loadout
        # units cycling through raids, so cached counts get rejected with "no units selected".
        if origin_name not in refreshed:
            try:
                from empire_collector import refresh_city_military
                fresh = refresh_city_military(session, origin_id, origin_name)
                if fresh:
                    military.setdefault("byCityName", {})[origin_name] = fresh
            except Exception:
                pass

        fleet_travel = _calc_travel_secs(ox, oy, ix, iy)
        troop_travel = int(fleet_travel * 2 / 3)   # rough fallback (real times below)
        wave_loot = loot
        raid_cap = per_raid_loot_cap(now)
        if raid_cap and raid_cap < loot:
            wave_loot = raid_cap
            logger.info(lm("farm_loot_capped", city=name, loot=lm_int(loot), cap=lm_int(raid_cap)))
        transporters = max(1, math.ceil(wave_loot / ship_cap))
        min_transporters = _min_raid_ships(transporters)
        if min_transporters and _free_ships_once() < min_transporters:
            logger.info(lm("farm_raid_held_ships",
                           city=name, needed=lm_int(transporters), free=lm_int(_free_ships_once()),
                           min=lm_int(min_transporters)))
            return None
        if farm_army:
            avail = military.get("byCityName", {}).get(origin_name, {}).get("troops", {})
            troop_units = {uid: min(qty, avail.get(uid, {}).get("amount", 0))
                           for uid, qty in farm_army.items()
                           if avail.get(uid, {}).get("amount", 0) > 0}
        else:
            troop_units = _build_troop_units(origin_name, military)
        if not troop_units:
            return None
        if farm_army:
            fielded, wanted = sum(troop_units.values()), sum(farm_army.values())
            if fielded < wanted * _MIN_ARMY_FRACTION:
                logger.info(lm("farm_raid_held_troops",
                               city=name, origin=origin_name, fielded=lm_int(fielded),
                               pct=int(_MIN_ARMY_FRACTION * 100), wanted=lm_int(wanted)))
                return None

        # Combat fleet for the blockade: the configured small loadout (e.g. 10 steam rams)
        # capped to what the origin has; empty loadout → whole fleet (legacy).
        fleet_units = {}
        if need_fleet:
            farm_fleet = get_farm_fleet()
            if farm_fleet:
                avail_f = military.get("byCityName", {}).get(origin_name, {}).get("fleet", {})
                fleet_units = {uid: min(qty, avail_f.get(uid, {}).get("amount", 0))
                               for uid, qty in farm_fleet.items()
                               if avail_f.get(uid, {}).get("amount", 0) > 0}
                # A configured loadout is a CEILING on what the farm may expose. When those
                # ships are away (out on another blockade) this used to fall back to the
                # origin's whole fleet — every other warship in the city. Wait instead, and
                # do not send a token force either (same floor as the army).
                fielded, wanted = sum(fleet_units.values()), sum(farm_fleet.values())
                if fielded < wanted * _MIN_ARMY_FRACTION:
                    logger.info(lm("farm_raid_held_blockade_ships",
                                   city=name, origin=origin_name, fielded=lm_int(fielded),
                                   wanted=lm_int(wanted)))
                    return None
            else:
                fleet_units = _build_fleet_units(origin_name, military)
            if not fleet_units:
                logger.info(lm("farm_raid_held_no_blockade_fleet", city=name, origin=origin_name))
                return None

        # Real travel time from the game form (slowest unit sets the pace). Fetched for EVERY
        # raid now, not just fleet ones: the cheap _calc_travel_secs estimate can overshoot
        # badly, leaving attack_return_at far in the future so the target stays stuck in
        # ATTACKING (troops already home, ships free) and blocks the whole queue. One extra
        # throttled form fetch is worth an accurate return time.
        is_fleet_target = need_fleet or ret_at > 0 or int(t.get("is_fleet_target", 0)) == 1
        est_fleet, est_troop = fleet_travel, troop_travel
        try:
            import ikabot.config as ikc
            from attack_manager import (fetch_fleet_journey, fetch_troop_journey,
                                        record_travel_calibration)
            rt = fetch_troop_journey(session, ikc, origin_id, t["target_city_id"])
            if rt:
                troop_travel = rt
                record_travel_calibration("troop", est_troop, rt)
            if need_fleet:
                rf = fetch_fleet_journey(session, ikc, origin_id, t["target_city_id"],
                                         list(fleet_units))
                if rf:
                    fleet_travel = rf
                    record_travel_calibration("fleet", est_fleet, rf)
        except Exception:
            logger.warning(lm("farm_travel_times_failed", city=name))

        base = {
            "originCityId":     str(origin_id), "originCityName": origin_name,
            "targetCityId":     str(t["target_city_id"]), "targetCityName": name,
            "targetPlayerName": t.get("target_player", ""),
            "islandX": ix, "islandY": iy, "islandId": str(t.get("island_id", "")),
            "targetType": "enemy", "addedAt": now,
            # Who queued it — read by the attack history. Never sent to the game.
            "source": "farm",
            # P11.10: the farm recycles transporters non-stop, so its raids must yield trade
            # ships to wine logistics when a city is low on autonomy (see wine_ship_reserve).
            # Manual UI attacks are NOT flagged — they take priority as the user intends.
            "respectWineReserve": 1,
        }
        new_enemy_return = ret_at  # unchanged unless we blockade again

        if need_fleet:
            # Wave 1: blockade fleet leaves now, ARRIVES at now+fleet_travel and drives the
            # enemy fleet off (it flees & disperses). Wave 2: troops timed to LAND fleet_lead
            # after the fleet — inside the clean window. Transports are usually faster than
            # warships, so we DELAY the troop launch (real times) so the order is fleet→troops.
            # The two waves are ONE operation (P13.2): the army item names the fleet item it
            # depends on, and the attack manager only releases it once the blockade has really
            # been sent — re-timed from the moment it left. If the blockade is retried the
            # troops wait; if it is dropped the troops are cancelled. Before, the army kept its
            # original schedule whatever happened to the fleet and could land first, or alone.
            import uuid as _uuid
            fleet_item_id = _uuid.uuid4().hex[:8]
            queue_add("attack", dict(base, id=fleet_item_id, missionType="fleet",
                      units=fleet_units, transporters=0, dispatchAfter=now))
            fleet_lead    = max(1, int(t.get("fleet_lead_min", 5))) * 60
            if combat_ships > 0:
                fleet_lead += _SEA_BATTLE_MARGIN_SECS   # sea battle rounds take ~15 min
            fleet_arrival = now + fleet_travel
            troop_arrival = fleet_arrival + fleet_lead
            army_after    = max(now, troop_arrival - troop_travel)
            return_at     = troop_arrival + troop_travel + 300
            # the driven-off fleet returns disperse_min after the blockade lands
            new_enemy_return = fleet_arrival + max(1, int(t.get("disperse_min", 240))) * 60
            logger.info(lm("farm_raid_blockade_and_troops",
                           city=name, origin=origin_name, loot=lm_int(loot),
                           ships=lm_int(transporters), fleet_mins=lm_int(round(fleet_travel / 60)),
                           lead_mins=lm_int(fleet_lead // 60),
                           enemy_hours=lm_int(max(1, int(t.get("disperse_min", 240))) // 60)))
        else:
            army_after    = now
            troop_arrival = now + troop_travel
            return_at     = troop_arrival + troop_travel + 300
            if ret_at > now:
                logger.info(lm("farm_raid_troops_only",
                               city=name, origin=origin_name,
                               dispersed_mins=lm_int(max(0, (ret_at - now) // 60)),
                               loot=lm_int(loot), ships=lm_int(transporters)))
            else:
                logger.info(lm("farm_raid_scheduled",
                               city=name, origin=origin_name, loot=lm_int(loot),
                               ships=lm_int(transporters)))
        army_item = dict(base, missionType="army", units=troop_units,
                         transporters=transporters, minTransporters=min_transporters,
                         dispatchAfter=army_after)
        if need_fleet:
            army_item.update(waitsForFleet=fleet_item_id, fleetTravel=int(fleet_travel),
                             troopTravel=int(troop_travel), fleetLead=int(fleet_lead))
        queue_add("attack", army_item)
        return {"return_at": return_at, "transporters": transporters,
                "enemy_return_at": new_enemy_return, "troop_journey": troop_travel,
                "is_fleet_target": 1 if (is_fleet_target or enemy_ships > 0) else 0}

    def _launch_respy(t, need_garrison=True, force_fresh=False):
        """Re-scout a target: reuse spies already stationed there (fast, no travel, no
        spies burned), else dispatch fresh ones. `need_garrison=False` → warehouse-only
        re-scout (safe target). `force_fresh=True` skips the parked spies (used once they
        have been rejected _MAX_SCOUT_FAILS times — they are detected/dead) and dispatches
        new ones. A known fleet target also chains a spy-on-movements leg (need_movements)
        so the enemy fleet's real return ETA is read, not guessed. Returns 'stationed'/
        'dispatched' on success, or None when no spy origin is available."""
        tid = t["target_city_id"]
        # Fleet targets: read the enemy fleet's real return ETA from a movements scout so we
        # never send unescorted troops into a fleet that is merely dispersed and due back.
        # P12.2: the FIRST live scout of ANY target is a full sweep — garrison AND movements —
        # not just a garrison snapshot. A fleet out at sea (raiding, or bounced out by another
        # attacker and still sailing home) reads 0 ships in the harbour, so a garrison-only
        # first scout would seal a defended port as "clean" (the target A bounce, 05/11). The
        # movements leg reveals any enemy fleet due back, so a target is confirmed safe only
        # once BOTH legs come back clean.
        first_contact = _never_swept(t)
        need_movements = need_garrison and (
            int(t.get("is_fleet_target", 0)) == 1 or first_contact)
        # Inactive fleet target with a trustworthy estimate: read only the garrison (and the
        # movements if the port is empty). The estimate becomes the scouted value from now on,
        # so the next estimate keeps subtracting what comes home after this scout.
        need_warehouse = True
        if need_garrison:
            est, recent = _drain_inputs(t)
            need_warehouse = warehouse_scout_needed(t, missions, now, est, recent,
                                                    per_raid_loot_cap(now))

        def _adopt_estimate():
            if not need_warehouse:
                t["last_loot"] = est
                farm_update(tid, {"last_loot": est})
                logger.info(lm("farm_respy_garrison_only",
                               city=t.get("target_city_name", tid), est=lm_int(est)))

        if not force_fresh:
            from espionage_manager import reexecute_stationed_spy
            if reexecute_stationed_spy(tid, fast=True, need_garrison=need_garrison,
                                       need_movements=need_movements,
                                       need_warehouse=need_warehouse,
                                       min_agents=_min_stationed_pool(spy_agents)):
                _adopt_estimate()
                return "stationed"
        origin = _pick_spy_origin(own_cities, spy_counts, t, want=spy_agents,
                                  need_movements=need_movements)
        if not origin:
            return None
        queue_add("spy_dispatch", {
            "originCityId":     str(origin["cityId"]),
            "targetCityId":     str(tid),
            "islandId":         str(t.get("island_id", "")),
            "targetPlayerName": t.get("target_player", ""),
            "targetCityName":   t.get("target_city_name", tid),
            "islandX":          t.get("island_x", 0),
            "islandY":          t.get("island_y", 0),
            "numAgents":        spy_agents,
            "numDecoys":        0,
            "fast":             True,   # warehouse→garrison back-to-back
            "needGarrison":     bool(need_garrison),
            "needMovements":    bool(need_movements),
            "needWarehouse":    bool(need_warehouse),
            "queuedAt":         now,
        })
        _adopt_estimate()
        return "dispatched"

    def _safe_target_verdict(t):
        """Decide a target's next re-scout. EVERY verdict starts with a live inactivity
        re-check at the coordinates (user rule: never spy or attack without re-confirming
        the owner is still inactive). Returns:
          - "disable": the owner is active again → disabled + alerted.
          - "garrison": needs a FULL scout — first contact, a fleet target, (P5.5) a safe
            target whose inactivity could NOT be confirmed (island fetch + scan both failed),
            OR the periodic re-spy cadence is due (see below).
            Escalating to a garrison scout instead of attacking blind closes the fail-open hole.
          - "warehouse": safe target confirmed still inactive, between cadence scouts → a
            warehouse-only re-scout is safe (loot + drainage check, no mission on the garrison).
        """
        confirmed = _confirm_inactive(session, t)
        if confirmed is False:
            _disable_active_target(t)
            return "disable"
        if confirmed == "vacation":
            _skip_vacation_target(t)
            return "skip"
        if confirmed == "blocked":
            _skip_blocked_target(t)
            return "skip"
        if _never_swept(t) or int(t.get("is_fleet_target", 0)) == 1:
            return "garrison"
        if confirmed is not True:
            return "garrison"
        # Confirmed still inactive → a warehouse-only re-scout (loot + drainage check) is enough.
        # No periodic garrison re-scout on a safe target: an inactive owner cannot gain a fleet or
        # army (game rule, see the module comment above), and to build one it must go ACTIVE first
        # — which the pre-attack live inactivity check (_confirm_inactive) catches and disables the
        # target before any raid. So there is never a hidden fleet to look for here. (The real
        # Martelo 31/10 bounce was a known fleet-target's flee-and-return fleet, not a safe target
        # growing one — handled by is_fleet_target + the movements scout, not by this cadence.)
        return "warehouse"

    # P11.9 parallel-farming budget (shared across the working-set loop below).
    #  • _attacking counts raids in flight — the launch gate caps it at _MAX_CONCURRENT_FARM and
    #    requires the ship floor before opening the 2nd slot. It is bumped as we launch this cycle.
    #  • _launch_budget caps NEW game dispatches (attack enqueue OR spy launch) to one per cycle,
    #    so a 2nd parallel raid opens on the NEXT wake, never in the same burst (anti-detection).
    #  • _free_ships is read at most once per cycle (an HTTP getAvailableShips), lazily, and the
    #    wine reserve (P11.10) is subtracted from it: ships held for wine are NOT the farm's to
    #    count. So the parallel-slot floor (≥50) and the "0 ships" check both see only the ships
    #    the farm may actually use — a 2nd parallel raid never opens on, nor dispatches into, the
    #    reserved ships (the dispatch-time cap enforces the same floor as a second line of defence).
    _state = {"attacking": sum(1 for x in targets if x.get("state") == "ATTACKING"),
              "budget": _MAX_LAUNCHES_PER_CYCLE, "free_ships": None, "wine_reserve": None,
              "ships_back_at": None, "ships_wait": 0}

    # Raids held this cycle, by reason ("slots", "ships", "cycle"), logged as one summary line
    # per reason after the loop instead of one line per target.
    _held = {"slots": [], "ships": [], "cycle": []}
    _name_counts = {}
    for x in targets:
        n = x.get("target_city_name", "")
        _name_counts[n] = _name_counts.get(n, 0) + 1

    def _label(t):
        """Target name for a log line, with its city id when another target has the same name."""
        name = t.get("target_city_name", "") or str(t["target_city_id"])
        if _name_counts.get(t.get("target_city_name", ""), 0) > 1:
            return "%s (%s)" % (name, t["target_city_id"])
        return name

    def _soonest_return():
        """The raid in flight that comes back first, as (target, return_at), or (None, 0)."""
        flying = [x for x in targets if x.get("state") == "ATTACKING"
                  and int(x.get("attack_return_at", 0) or 0) > now]
        if not flying:
            return None, 0
        first = min(flying, key=lambda x: int(x["attack_return_at"]))
        return first, int(first["attack_return_at"])

    def _wine_reserve_once():
        if _state["wine_reserve"] is None:
            try:
                from transport_manager import wine_ship_reserve
                _state["wine_reserve"] = max(0, int(wine_ship_reserve()))
            except Exception:
                _state["wine_reserve"] = 0
        return _state["wine_reserve"]

    def _free_ships_once():
        """Trade ships the FARM may use this cycle = live free ships minus the wine reserve and
        minus the ships promised to waves whose blockade has already left (#32)."""
        if _state["free_ships"] is None:
            try:
                from attack_manager import wave_ship_reserve
                waves = wave_ship_reserve()
            except Exception:
                waves = 0
            _state["free_ships"] = max(0, _free_ships(session) - _wine_reserve_once() - waves)
        return _state["free_ships"]

    def _can_dispatch():
        """A new game dispatch (scout OR raid) is allowed this cycle — the one-per-cycle cap
        spaces every launch, so parallel raids open on consecutive wakes, never in one burst."""
        return _state["budget"] > 0

    def _raid_ships_ready():
        """Enough usable trade ships (live free count minus the wine reserve) to make a raid
        worth sending. The direct-raid path had no ship check at all, so raids were enqueued with
        4 ships free and then silently dropped by the attack manager."""
        ready = _free_ships_once() >= _PARALLEL_SHIP_FLOOR
        try:
            import telegram_notifier as _tg
            reserve = _wine_reserve_once()
            raw = _free_ships_once() + reserve
            if ready:
                _tg.clear_farm_waiting_reserve()
            elif reserve > 0 and raw >= _PARALLEL_SHIP_FLOOR:
                # Only the wine reserve stands between the farm and a raid — say so, once.
                _tg.notify_farm_waiting_reserve(raw, reserve, _PARALLEL_SHIP_FLOOR)
        except Exception:
            pass
        return ready

    def _defer_for_ships(t, **extra):
        """Hold a raid until the previous one's ships are back, keeping its intel."""
        eta = _ships_back_eta(t, now, session, first_city_id)
        fields = {"state": "IDLE", "next_run_at": eta, "next_action": "attack"}
        fields.update(extra)
        farm_update(t["target_city_id"], fields)
        logger.info(lm("farm_parallel_held",
                       city=t.get("target_city_name", ""), free=lm_int(_free_ships_once()),
                       floor=lm_int(_PARALLEL_SHIP_FLOOR), mins=lm_int(max(0, (eta - now) // 60))))

    def _deferred_retry_at(t, enemy_ships):
        """When to retry a raid that had its report but could not leave (no troops, ships or
        blockade fleet). A target with ships in port / a fleet target re-scouts on every
        retry — a full triple sweep — so the 5-15 min fallback meant a sweep every few minutes
        for as long as the fleet was away. Give those at least _FLEET_DEFER_RANGE."""
        eta = _ships_back_eta(t, now, session, first_city_id)
        if enemy_ships > 0 or int(t.get("is_fleet_target", 0) or 0) == 1:
            eta = max(eta, now + random.randint(*_FLEET_DEFER_RANGE) * 60)
        return eta

    def _can_launch_attack():
        """True if a NEW raid may be enqueued now: a dispatch is left this cycle, the concurrency
        cap is not reached, and (for a parallel 2nd+ slot) the ship floor is met."""
        if not _can_dispatch():
            return False
        if _state["attacking"] >= _MAX_CONCURRENT_FARM:
            return False
        if _state["attacking"] >= 1 and _free_ships_once() < _PARALLEL_SHIP_FLOOR:
            return False
        return True

    def _spent_dispatch():
        _state["budget"] -= 1

    def _spent_attack():
        _state["attacking"] += 1
        _spent_dispatch()

    def _ships_free_at():
        """When trade ships can next come home: the soonest farm raid return or the soonest own
        returning movement, whichever is first; 0 when neither is known. Read once per cycle."""
        if _state["ships_back_at"] is None:
            _, raid_back = _soonest_return()
            known = [x for x in (raid_back, _soonest_own_return(now)) if x and x > now]
            _state["ships_back_at"] = min(known) if known else 0
        return _state["ships_back_at"]

    def _attack_backoff():
        """How long to hold a raid that couldn't launch, and why: (seconds, reason).
          • "slots": every attack slot is taken. Nothing can launch before a raid comes back, so
            hold until the soonest known return (plus jitter). The scheduler does not wake for a
            held raid while the slots are full (has_due_farm), so this is the real retry time.
          • "ships": a parallel slot is free but the ship floor is not met. Free ships only grow
            when our own fleet comes home, so hold until the first known return (a farm raid or
            any own returning movement) plus jitter; with none known, a wide random window.
            Polling every 7 min cost a live ship read each time and changed nothing.
          • "cycle": only this cycle's one-dispatch cap held it — a short human-like jitter so the
            queue keeps a 1-2 min cadence. The best target still goes first: when a slot opens the
            working set is sorted by priority again."""
        if _state["attacking"] >= _MAX_CONCURRENT_FARM:
            _, back_at = _soonest_return()
            if back_at:
                return (max(60, back_at - now) + random.randint(*_SLOT_FREE_JITTER_RANGE),
                        "slots")
            return _PARALLEL_RETRY_BACKOFF, "slots"
        if _state["attacking"] >= 1 and _free_ships_once() < _PARALLEL_SHIP_FLOOR:
            back_at = _ships_free_at()
            if back_at:
                wait = max(60, back_at - now) + random.randint(*_SLOT_FREE_JITTER_RANGE)
            else:
                wait = random.randint(*_SHIPS_UNKNOWN_BACKOFF_RANGE)
            _state["ships_wait"] = max(_state["ships_wait"], wait)
            return wait, "ships"
        return random.randint(*_DISPATCH_SPACING_RANGE), "cycle"

    def _defer_parallel(t, backoff, reason, **extra):
        """A launch was blocked only by the parallel budget/slot/ship floor — not by intel. Hold
        the target for `backoff` seconds and keep its report/loot (pass last_loot/last_enemy_ships
        via extra) so it retries directly, without re-scouting. The backoff also stops the
        scheduler busy-waking while the ship floor is unmet (P0.1 loop guard). The log line is
        written once per reason after the loop (_log_held)."""
        fields = {"state": "IDLE", "next_run_at": now + backoff, "next_action": "attack"}
        fields.update(extra)
        farm_update(t["target_city_id"], fields)
        _held[reason].append(_label(t))

    def _log_held():
        """One summary line per reason for the raids held this cycle."""
        if _held["slots"]:
            first, back_at = _soonest_return()
            if first is not None:
                logger.info(lm("farm_held_slots", busy=_state["attacking"],
                               max=_MAX_CONCURRENT_FARM, who=_label(first),
                               at=time.strftime("%H:%M", time.localtime(back_at)),
                               n=len(_held["slots"]), targets=", ".join(_held["slots"])))
            else:
                logger.info(lm("farm_held_slots_unknown", busy=_state["attacking"],
                               max=_MAX_CONCURRENT_FARM, n=len(_held["slots"]),
                               targets=", ".join(_held["slots"])))
        if _held["ships"]:
            logger.info(lm("farm_held_ships", free=_free_ships_once(),
                           floor=_PARALLEL_SHIP_FLOOR, mins=max(1, _state["ships_wait"] // 60),
                           n=len(_held["ships"]), targets=", ".join(_held["ships"])))
        if _held["cycle"]:
            logger.info(lm("farm_held_cycle", n=len(_held["cycle"]),
                           targets=", ".join(_held["cycle"])))

    # Working set (P11.9): advance committed targets (spying/attacking) AND offer the free attack
    # slot to the best due IDLE target, instead of freezing behind a single head. The `continue`-
    # based body is unchanged — it just runs for each target in turn, with the launch gate above.
    for t in _farm_working_set(targets, now):
        tid      = t["target_city_id"]
        state    = t.get("state", "IDLE")
        interval = max(1, int(t.get("interval_hours", 8))) * 3600
        name     = t.get("target_city_name", tid)

        # ── IDLE → next raid ────────────────────────────────────────────────
        # Two regimes:
        #  • SAFE target (is_fleet_target=0, set by a FULL scout that confirmed no fleet):
        #    raid directly with troops, no periodic scout. An inactive owner can't gain a
        #    fleet/army and doesn't produce (game rule), so the warehouse only shrinks — the
        #    loot estimate never drifts optimistically. Reactivation is re-confirmed live by
        #    _confirm_inactive before every raid; drainage and a stale scout (P11.7 freshness
        #    guard, after downtime) both force a re-scout before the next raid.
        #  • FLEET target (is_fleet_target=1, e.g. The Rock): never direct-attack — always a
        #    full re-scout (garrison + movements) because its fleet flees and returns.
        # The danger from the old blind shortcut (sending troops into a returning fleet) is
        # gone: the gate is is_fleet_target, which only a full scout can set to 0.
        if state == "IDLE":
            if now < int(t.get("next_run_at", 0)):
                continue

            min_loot   = int(t.get("min_loot", 50000))
            first_scout = _never_swept(t)

            # Two regimes, decided in one place (idle_decision): a confirmed-safe target with
            # fresh, undrained intel raids directly; everything else scouts first.
            est, recent = _drain_inputs(t)
            action, reason = idle_decision(t, now, est, recent)
            if action == "raid":
                # P11.9: a safe direct raid needs an attack slot. If one isn't free this cycle,
                # hold the target (keep intel) instead of spending the pre-attack island fetch.
                if not _can_launch_attack():
                    _defer_parallel(t, *_attack_backoff())
                    continue
                # No point sending (or even queuing) a raid the attack manager would defer for
                # lack of ships — keep the intel and retry when the fleet is back.
                if not _raid_ships_ready():
                    _defer_for_ships(t)
                    continue
                # Live inactivity check at the coordinates immediately before the raid
                # (user rule): False → target gone; None → scout instead of blind attack.
                confirmed = _confirm_inactive(session, t)
                if confirmed is False:
                    _disable_active_target(t)
                    continue
                if confirmed == "vacation":
                    _skip_vacation_target(t)
                    continue
                if confirmed == "blocked":
                    _skip_blocked_target(t)
                    continue
                if confirmed is None:
                    logger.info(lm("farm_inactivity_unconfirmed", city=name))
                if confirmed is True:
                    res = _enqueue_attack(t, est, 0)   # size troops to the realistic remaining loot
                    if res:
                        _spent_attack()
                        farm_update(tid, {
                            "state": "ATTACKING", "attack_return_at": res["return_at"],
                            "last_attack_at": now, "last_transporters": res["transporters"],
                            "respy_launched_at": 0,
                            "total_raids": int(t.get("total_raids", 0)) + 1,
                            "enemy_return_at": res["enemy_return_at"],
                            "last_troop_journey": res["troop_journey"],
                        })
                        logger.info(lm("farm_direct_attack", city=name, est=lm_int(est)))
                        continue
                    # Origin has no free troops/ships right now (still returning) — retry when
                    # they land, don't burn a scout.
                    eta = _ships_back_eta(t, now, session, first_city_id)
                    farm_update(tid, {"state": "IDLE", "next_run_at": eta, "next_action": "attack"})
                    logger.info(lm("farm_no_units_retry",
                                   city=name, mins=lm_int(max(0, (eta - now) // 60))))
                    continue
            elif reason == "drained" and int(t.get("last_loot", 0)) >= min_loot:
                # Scouted loot still looks rich but the target is drained — re-scout instead of
                # sending a raid that would scrape the bottom (F1).
                why = (lm("farm_why_last_return", loot=lm_int(recent))
                       if recent is not None and recent < min_loot
                       else lm("farm_why_estimated", loot=lm_int(est)))
                logger.info(lm("farm_drained_respy", city=name, why=why, min_loot=lm_int(min_loot)))
            elif reason == "stale":
                # P11.7 freshness guard: intel still looks good but the last scout is too old
                # (likely a long downtime) — re-scout once before the next direct raid instead
                # of risking a whole wave on a warehouse a co-plunderer may have emptied offline.
                logger.info(lm("farm_stale_respy",
                               city=name,
                               mins=lm_int((now - int(t.get("last_spy_at", 0) or 0)) // 60)))

            # ── Periodic / first scout ──────────────────────────────────────
            # First contact and fleet targets need the full garrison; a safe target's periodic
            # re-scout is warehouse-only (loot + drained check) and instead re-confirms the
            # owner is still inactive — the only thing that can turn it unsafe.
            verdict = _safe_target_verdict(t)
            if verdict in ("disable", "skip"):
                continue
            need_garrison = (verdict == "garrison")

            # A complete, fresh scout the owner ran by hand stands in for the first live one:
            # evaluate it through the normal SPYING gate instead of repeating the whole sweep.
            if first_scout:
                reuse = _recent_full_sweep(missions, t, now)
                if reuse:
                    ts = reuse[1]
                    farm_update(tid, {"state": "SPYING", "spy_dispatched_at": ts,
                                      "last_spy_at": ts, "respy_launched_at": 0,
                                      "force_fresh_spy": 0})
                    logger.info(lm("farm_manual_scout_used",
                                   city=name, mins=lm_int((now - ts) // 60)))
                    continue

            # P11.9: one dispatch per cycle (scout or raid). If spent, hold this scout for the
            # next wake so launches never fire in a burst.
            if not _can_dispatch():
                _defer_parallel(t, random.randint(*_DISPATCH_SPACING_RANGE), "cycle",
                                next_action="spy")
                continue
            spy = _launch_respy(t, need_garrison=need_garrison,
                                force_fresh=bool(int(t.get("force_fresh_spy", 0) or 0)))
            if spy is None:
                logger.info(lm("farm_no_spy_city", city=name))
                farm_update(tid, {"next_run_at": now + 3600})
                continue
            _spent_dispatch()
            farm_update(tid, {"state": "SPYING", "spy_dispatched_at": now,
                              "last_spy_at": now, "respy_launched_at": 0,
                              "force_fresh_spy": 0})
            tag = "" if need_garrison else lm("farm_tag_warehouse_only")
            if spy == "stationed":
                logger.info(lm("farm_respy_stationed", city=name, tag=tag))
            else:
                logger.info(lm("farm_respy_sent", city=name, spies=lm_int(spy_agents), tag=tag))
            continue

        # ── SPYING → evaluate the fresh report ──────────────────────────────
        if state == "SPYING":
            m = _latest_done_report(missions, tid, int(t.get("spy_dispatched_at", 0)) - 120)
            if not m:
                from espionage_manager import latest_failure_after, failure_kept_agents
                failed = latest_failure_after(tid, int(t.get("spy_dispatched_at", 0)))
                if failed:
                    # The (reused or fresh) spy failed. Count consecutive failures: a target
                    # whose scouts keep failing must not keep winning the queue head and
                    # re-arming spies every few minutes — that starves every other farm target
                    # (seen live: Jardim De Cima looped ~12h, Valíria/Braavos never ran). Past
                    # the cap, skip the round — each consecutive skipped round waits twice as
                    # long (target A: warehouse failed 3× a day, every day) — and send FRESH
                    # spies next time instead of the parked ones.
                    kept = failure_kept_agents(failed)
                    fails = int(t.get("scout_fail_count", 0) or 0) + 1
                    if fails >= _MAX_SCOUT_FAILS:
                        rounds, wait = _scout_round_backoff(t, interval)
                        farm_update(tid, {"state": "IDLE", "next_run_at": now + wait,
                                          "next_action": "spy", "scout_fail_count": 0,
                                          "force_fresh_spy": 1, "scout_fail_rounds": rounds})
                        logger.warning(lm("farm_scout_round_skipped",
                                          city=name, fails=lm_int(fails),
                                          reason=lm("farm_reason_kept_agents") if kept else lm("farm_reason_spies_rejected"),
                                          rounds=lm_int(rounds), hours=lm_int(wait // 3600)))
                    elif kept:
                        # Nobody was caught: the parked spies are fine, the inspection itself
                        # failed. Re-running it minutes later meets the same raised discovery
                        # risk — give it time to decay, longer after each failure.
                        wait = random.randint(*_CLEAN_FAIL_RETRY_RANGE) * 60 * fails
                        logger.info(lm("farm_scout_failed_kept",
                                       city=name, fails=lm_int(fails), max=lm_int(_MAX_SCOUT_FAILS),
                                       mins=lm_int(wait // 60)))
                        farm_update(tid, {"state": "IDLE", "next_run_at": now + wait,
                                          "next_action": "spy", "scout_fail_count": fails})
                    else:
                        wait = random.randint(5, 15) * 60
                        logger.info(lm("farm_scout_failed",
                                       city=name, fails=lm_int(fails), max=lm_int(_MAX_SCOUT_FAILS),
                                       mins=lm_int(wait // 60)))
                        farm_update(tid, {"state": "IDLE", "next_run_at": now + wait,
                                          "next_action": "spy", "scout_fail_count": fails})
                elif _spy_is_stuck(t, now):
                    # No report, no failure, and no in-flight mission: the dispatch never took.
                    # Release the head now so the queue advances instead of blocking on it for
                    # the full timeout. Short retry, like the failed path.
                    wait = random.randint(5, 15) * 60
                    logger.info(lm("farm_spy_never_left", city=name, mins=lm_int(wait // 60)))
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + wait, "next_action": "spy"})
                elif now - int(t.get("spy_dispatched_at", 0)) > _SPY_TIMEOUT_SECS:
                    # Last-resort backstop only: the mission is still 'live' after 13h, beyond
                    # the espionage machine's own 12h termination. Free the head so the queue
                    # can't freeze. NOT the normal path — a live mission is left to reach
                    # DONE (evaluated above) or FAILED (retried above) on its own.
                    logger.warning(lm("farm_spy_stuck", city=name))
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + interval,
                                      "next_action": "spy"})
                # else: mission is live and within the backstop → keep waiting. The espionage
                # state machine owns its progression; the farm no longer aborts it on a naive
                # wall-clock, which used to kill in-flight reports across downtime.
                continue

            # The warehouse reading must be a real one BEFORE it can mean anything (P13.9): the
            # "drained → disable + ignore for 60 days" verdict below used to run on whatever
            # was there — a missing/empty/failed result read as "0 loot", and resources=None
            # crashed the pass. An unusable reading is a failed scout: try again.
            wres = m.get("result") or {}
            resources = wres.get("resources")
            skipped_wh = m.get("needWarehouse") is False and not resources
            if skipped_wh:
                # Warehouse not inspected on purpose (inactive fleet target, see
                # warehouse_scout_needed): the estimate set at launch stands in for it.
                resources = {"estimate": _estimated_warehouse(t)}
            if (not isinstance(resources, dict) or not resources
                    or (wres.get("success") is False and not skipped_wh)):
                tries = int(t.get("scout_fail_count", 0) or 0) + 1
                if tries >= _MAX_SCOUT_FAILS:
                    rounds, wait = _scout_round_backoff(t, interval)
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + wait,
                                      "scout_fail_count": 0, "next_action": "spy",
                                      "force_fresh_spy": 1, "scout_fail_rounds": rounds})
                    logger.warning(lm("farm_warehouse_report_round_skipped",
                                      city=name, tries=lm_int(tries), rounds=lm_int(rounds),
                                      hours=lm_int(wait // 3600)))
                else:
                    wait = random.randint(5, 15) * 60
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + wait,
                                      "scout_fail_count": tries, "next_action": "spy"})
                    logger.info(lm("farm_warehouse_report_invalid",
                                   city=name, tries=lm_int(tries), max=lm_int(_MAX_SCOUT_FAILS),
                                   mins=lm_int(wait // 60)))
                continue
            loot     = sum(int(v or 0) for v in resources.values())
            gres     = m.get("garrisonResult") or {}
            garrison = gres.get("troops") or {}
            # Real enemy-fleet return ETA from the movements scout (fleet targets): feeds the
            # troop-timing guard in _enqueue_attack so we never land unescorted troops after a
            # dispersed fleet is back. Only overwrites the stored estimate when the scout
            # actually read a returning fleet (None = clean/unknown → keep the disperse_min
            # guess). Both t and the DB are updated so _enqueue_attack sees the fresh value.
            mv = m.get("movementsResult")
            if isinstance(mv, dict) and mv.get("enemyReturnAt"):
                learned = learned_disperse_min(t, mv["enemyReturnAt"], now)
                if learned is not None:
                    old_d = max(1, int(t.get("disperse_min", 240) or 240))
                    t["disperse_min"] = learned
                    farm_update(tid, {"disperse_min": learned})
                    logger.info(lm("farm_flee_time_adjusted",
                                   city=name,
                                   delta=(int(mv["enemyReturnAt"]) - int(t.get("enemy_return_at", 0) or 0)) // 60,
                                   old=lm_int(old_d), new=lm_int(learned)))
                was_safe = int(t.get("is_fleet_target", 0) or 0) == 0
                t["enemy_return_at"] = int(mv["enemyReturnAt"])
                # P12.2: a fleet at sea and due back means this IS a fleet target even if the
                # garrison snapshot reads 0 ships right now. Lock that in so the direct-raid
                # shortcut can never fire on it — troops must wait for a blockade or a movements
                # scout that comes back clean. This is what a garrison-only first scout missed.
                t["is_fleet_target"] = 1
                farm_update(tid, {"enemy_return_at": int(mv["enemyReturnAt"]),
                                  "is_fleet_target": 1})
                if was_safe:
                    logger.info(lm("farm_reclassified_fleet_target", city=name))
            # A rejected/absent/FAILED garrison scout carries NO fleet intel — it is not the
            # same as "scouted and saw an empty port". A report only confirms a clean port when
            # it actually COMPLETED ("completada com sucesso" → success=True); a success=False
            # report with an empty troops {} is a failed/suspect scout, NOT a clean port. Reading
            # that {} as "0 enemy" sent unescorted troops into target A's fleet (06/11 bounce).
            # (Imported reports carry no success key but are built only from successful reports
            # → default True.)
            garrison_known = (bool(gres.get("success", True))
                              and ("troops" in gres) and (gres.get("error") is None))
            # Movements leg: a fleet target / first-contact scout REQUESTS movements
            # (needMovements) to catch a fleet that is out at sea and due back. If that leg never
            # ran (spy returned first → movementsResult is None), the port is NOT confirmed — a
            # patrolling fleet could still be out. Only a COMPLETED movements report (a dict,
            # clean or carrying an ETA) confirms it. This was the second hole at target A.
            never_swept = _never_swept(t)
            movements_ok = ((m.get("movementsResult") is not None)
                            if (m.get("needMovements") or never_swept) else True)
            # Type-based decision: flee ships (lancha/reparador) are driven off by a blockade;
            # any other warship actually fights → too dangerous. combat ships beyond the
            # tolerated cap (max_enemy_ships, default 0) → skip + alert.
            combat_ships, flee_ships = _classify_enemy_fleet(garrison, gres.get("fleet"))
            min_loot   = int(t.get("min_loot", 50000))
            max_combat = int(t.get("max_enemy_ships", 0))

            if loot < min_loot:
                # Drained: the target's scouted loot fell below its threshold → disable it
                # for good and let the queue advance to the next-best target.
                logger.info(lm("farm_target_drained",
                               city=name, loot=lm_int(loot), min_loot=lm_int(min_loot)))
                try:
                    from telegram_notifier import notify_farm_drained
                    notify_farm_drained(name, t.get("target_player", ""), loot)
                except Exception:
                    pass
                # Also hide it from the inactives list (mark 'ignorar' → moves to the
                # "Ignoradas" tab, reversible there) — a drained target is just noise.
                try:
                    from espionage_manager import _auto_mark_ignored
                    _auto_mark_ignored(tid, t.get("target_player", ""),
                                       t.get("island_x", ""), t.get("island_y", ""),
                                       f"Drenado pelo farm — saque {loot} < {min_loot}")
                except Exception:
                    pass
                farm_update(tid, {"state": "IDLE", "enabled": 0, "last_loot": loot,
                                  "next_action": "spy"})
                continue
            if combat_ships > max_combat:
                logger.warning(lm("farm_too_many_warships",
                                  city=name, ships=lm_int(combat_ships), max=lm_int(max_combat)))
                try:
                    from telegram_notifier import notify_farm_blocked
                    notify_farm_blocked(name, t.get("target_player", ""), combat_ships)
                except Exception:
                    pass
                farm_update(tid, {"state": "IDLE", "next_run_at": now + interval,
                                  "last_loot": loot, "last_enemy_ships": combat_ships + flee_ships,
                                  "is_fleet_target": 1,
                                  "next_action": "spy"})
                continue

            # Every enemy ship must be cleared by the blockade wave before the troops sail:
            # unescorted transports lose ANY sea fight (seen live: 150 hoplites bounced off
            # 2 triremes). Flee ships run from the blockade; tolerated combat ships
            # (≤ max_enemy_ships) get fought by it — never ignored.
            enemy_ships = flee_ships + combat_ships

            # Ships counted in the harbour make this a fleet target NOW, not when the raid is
            # queued. The flag used to be written only with the queued waves: a sweep that saw
            # ships but had to hold the raid (slot busy, ships out) left a sealed sweep on a
            # "safe" target, and the next round took the safe shortcut — warehouse-only scout,
            # troops-only wave into 22 warships (target F 16/11, stopped only by a lack of
            # trade ships). Same for a target last seen with ships whose flag is unset for any
            # reason: a report without a garrison leg says nothing about that harbour.
            seen_ships = enemy_ships if garrison_known else 0
            if int(t.get("is_fleet_target", 0) or 0) == 0 and (
                    seen_ships > 0 or int(t.get("last_enemy_ships", 0) or 0) > 0):
                t["is_fleet_target"] = 1
                fields = {"is_fleet_target": 1, "clean_sweeps": 0}
                if seen_ships > 0:
                    fields["last_enemy_ships"] = seen_ships
                farm_update(tid, fields)
                logger.info(lm("farm_became_fleet_target",
                               city=name,
                               ships=lm_int(seen_ships or int(t.get("last_enemy_ships", 0) or 0))))

            # INCOMPLETE SWEEP → never raid on the guess. A target needs a FULL live sweep before
            # troops sail: a completed garrison AND (when requested) a completed movements leg.
            # This fires for a fleet target, or ANY first-contact scout — both set needMovements.
            # A failed garrison (success=False) or a movements leg that never ran = incomplete
            # intel; unescorted troops bounce off the local fleet and sail home empty (target D
            # 29/10 "regressam porque perderiam num combate marítimo"; target A 06/11, troops sent
            # on a success=False garrison {} + null movements). Re-scout instead; after a few
            # straight failures skip the round rather than loop forever.
            needs_full_sweep = (int(t.get("is_fleet_target", 0)) == 1
                                or bool(m.get("needMovements")) or never_swept)
            if needs_full_sweep and not (garrison_known and movements_ok):
                tries = int(t.get("scout_fail_count", 0)) + 1
                why = (lm("farm_why_garrison_rejected") if not garrison_known
                       else lm("farm_why_movements_not_run"))
                if garrison_known and m.get("movementsSkipped") == "low_odds":
                    # The movements leg was held back on poor odds. Re-scouting at once only
                    # helps if some city can send spies WITH decoys; otherwise skip the round.
                    why = lm("farm_why_movements_low_odds")
                    if not any(_movements_decoys_ok(c) and c.get("safehousePosition") is not None
                               for c in own_cities):
                        tries = _MAX_SCOUT_FAILS
                if tries >= _MAX_SCOUT_FAILS:
                    rounds, wait = _scout_round_backoff(t, interval)
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + wait,
                                      "last_loot": loot, "scout_fail_count": 0,
                                      "next_action": "spy", "scout_fail_rounds": rounds})
                    logger.warning(lm("farm_sweep_round_skipped",
                                      city=name, tries=lm_int(tries), why=why,
                                      rounds=lm_int(rounds), hours=lm_int(wait // 3600)))
                else:
                    wait = random.randint(3, 8) * 60
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + wait,
                                      "last_loot": loot, "scout_fail_count": tries,
                                      "next_action": "spy"})
                    logger.info(lm("farm_sweep_incomplete",
                                   city=name, why=why, mins=lm_int(wait // 60)))
                continue
            # A clean scout clears the failure streak.
            if int(t.get("scout_fail_count", 0)) or int(t.get("scout_fail_rounds", 0) or 0):
                farm_update(tid, {"scout_fail_count": 0, "scout_fail_rounds": 0})
            # Seal the verified full sweep: only a completed garrison AND a completed movements
            # leg count. This is the ONLY writer of swept_at, and a direct raid requires it.
            if garrison_known and isinstance(m.get("movementsResult"), dict):
                first_sweep = _never_swept(t)
                t["swept_at"] = now
                farm_update(tid, {"swept_at": now})
                # Fleet-target demotion: count consecutive complete sweeps with a clean port
                # (no ship now, none due back); enough of them clear the flag.
                if int(t.get("is_fleet_target", 0) or 0) == 1:
                    port_clean = enemy_ships == 0 and not (m.get("movementsResult") or {}).get("enemyReturnAt")
                    streak = (int(t.get("clean_sweeps", 0) or 0) + 1) if port_clean else 0
                    need = _fleet_demote_after()
                    if port_clean and need and streak >= need:
                        t["is_fleet_target"] = 0
                        t["enemy_return_at"] = 0
                        t["clean_sweeps"] = 0
                        farm_update(tid, {"is_fleet_target": 0, "enemy_return_at": 0,
                                          "clean_sweeps": 0, "last_enemy_ships": 0})
                        logger.info(lm("farm_fleet_target_demoted",
                                       city=name, streak=lm_int(streak)))
                    else:
                        t["clean_sweeps"] = streak
                        farm_update(tid, {"clean_sweeps": streak})
                if first_sweep:
                    try:
                        from telegram_notifier import notify_target_swept
                        notify_target_swept(name, t.get("target_player", ""),
                                            bool(int(t.get("is_fleet_target", 0) or 0)))
                    except Exception:
                        pass

            # P11.9: the report is in hand and the target is ready to raid — but the attack slot
            # may be taken by a parallel raid (or this cycle's one launch is spent). Hold it with
            # its loot so it retries directly, no re-scout. (A clean scout already cleared above.)
            if not _can_launch_attack():
                _defer_parallel(t, *_attack_backoff(), last_loot=loot,
                                last_enemy_ships=enemy_ships)
                continue

            # Don't launch while the previous raid's ships are still returning — keep
            # the fresh intel and retry directly in a few minutes once they're back. Uses the
            # reserve-aware count (P11.10): only the wine reserve free → nothing for the farm.
            if enemy_ships == 0 and not _raid_ships_ready():
                eta = _deferred_retry_at(t, enemy_ships)
                farm_update(tid, {"state": "IDLE", "next_run_at": eta,
                                  "last_loot": loot, "last_enemy_ships": enemy_ships,
                                  "next_action": "attack"})
                logger.info(lm("farm_report_ready_no_ships",
                               city=name, mins=lm_int(max(0, (eta - now) // 60))))
                continue

            # Live inactivity check at the coordinates immediately before launching (user
            # rule). None → proceed: unlike the direct raid there IS a fresh spy report in
            # hand, so a failed island fetch doesn't force a blind decision.
            confirmed = _confirm_inactive(session, t)
            if confirmed is False:
                _disable_active_target(t)
                continue
            if confirmed == "vacation":
                _skip_vacation_target(t)
                continue
            if confirmed == "blocked":
                _skip_blocked_target(t)
                continue

            res = _enqueue_attack(t, loot, enemy_ships, combat_ships)
            if not res:
                # Report is fresh; we just lack free troops/ships now (returning) → retry when
                # they land and attack directly, no need to re-scout (a fleet target does
                # re-scout, so it waits longer).
                eta = _deferred_retry_at(t, enemy_ships)
                logger.info(lm("farm_report_ready_no_units",
                               city=name, mins=lm_int(max(0, (eta - now) // 60))))
                farm_update(tid, {"state": "IDLE", "next_run_at": eta, "last_loot": loot,
                                  "last_enemy_ships": enemy_ships, "next_action": "attack"})
                continue
            _spent_attack()
            farm_update(tid, {
                "state": "ATTACKING", "attack_return_at": res["return_at"], "last_attack_at": now,
                "last_loot": loot, "last_enemy_ships": enemy_ships,
                "last_transporters": res["transporters"],
                "total_raids": int(t.get("total_raids", 0)) + 1,
                "respy_launched_at": 0,
                "enemy_return_at": res["enemy_return_at"],
                "last_troop_journey": res["troop_journey"],
                "is_fleet_target": res["is_fleet_target"],
            })
            continue

        # ── ATTACKING → wait for the real return, then relaunch soon ────────
        if state == "ATTACKING":
            return_at = int(t.get("attack_return_at", 0))
            # Refresh movements (rate-limited) so the in-flight state is current before we
            # decide whether the raid is still out.
            if first_city_id and now - getattr(process_farm_targets, "_atk_mv_refresh", 0) > 90:
                process_farm_targets._atk_mv_refresh = now
                try:
                    from empire_collector import refresh_movements
                    refresh_movements(session, first_city_id)
                except Exception:
                    pass
            # The wave is still in the attack queue → the troops have not left. Keep waiting on
            # the attack manager; move the return estimate so we don't wake on a stale one.
            queued = _queued_raid(t)
            if queued:
                leaves = max(now, int(queued.get("dispatchAfter", 0) or 0))
                expected = leaves + _round_trip_secs(t) + 300
                if expected > return_at + 60:
                    farm_update(tid, {"attack_return_at": expected})
                    logger.info(lm("farm_wave_still_queued",
                                   city=name, mins=lm_int((expected - now) // 60)))
                continue
            mv_fresh = _movements_fresh(now)
            # Refine the wake from the actual fleet movement when available
            real = _real_return_eta(t)
            if real and abs(real - return_at) > 60:
                farm_update(tid, {"attack_return_at": real})
                return_at = real
            elif (not real and now < return_at and int(t.get("last_attack_at", 0)) > 0
                  and mv_fresh and not _raid_in_flight(t)
                  and now - int(t.get("last_attack_at", 0)) > _RAID_GRACE_SECS):
                # The estimate overshot: no movement to/from this target and grace has passed →
                # troops are already home and ships are free. Don't block the queue any longer.
                logger.info(lm("farm_troops_already_home", city=name))
                return_at = now

            # Pipelined re-spy: scout WHILE the troops are still on their way home (spies
            # use the safehouse, not ships) so a re-spy round is ready to attack the moment
            # they dock — no extra spy round-trip afterwards. Fired ~_EARLY_RESPY_LEAD before
            # arrival so the loot reading reflects the (re-accumulated) warehouse.
            if (now < return_at and early_respy_enabled()
                    and int(t.get("respy_launched_at", 0)) == 0
                    and _next_round_needs_spy(t)
                    and now >= return_at - _EARLY_RESPY_LEAD):
                # Safe targets pipeline a warehouse-only re-scout (+inactivity re-check); fleet
                # targets and unconfirmed-inactivity (P5.5) pipeline the full garrison scout.
                verdict = _safe_target_verdict(t)
                if verdict in ("disable", "skip"):
                    continue
                # P11.9: respect the one-dispatch-per-cycle cap. This early scout is opportunistic
                # within the lead window, so if the cycle's dispatch is spent it simply retries on
                # the next wake (still before the troops dock) — no reschedule needed.
                if not _can_dispatch():
                    continue
                need_garrison = (verdict == "garrison")
                spy = _launch_respy(t, need_garrison=need_garrison)
                if spy:
                    _spent_dispatch()
                    farm_update(tid, {"respy_launched_at": now,
                                      "spy_dispatched_at": now, "last_spy_at": now})
                    logger.info(lm("farm_early_respy",
                                   city=name, spy=spy,
                                   scope="" if need_garrison else lm("farm_scope_warehouse_only")))
                else:
                    # No city has a spy to send. Give the early scout up for this raid (-1):
                    # left at 0 the target stayed "due" for the whole lead window and the farm
                    # pass re-ran on every loop of the sleep; the normal scout follows the return.
                    farm_update(tid, {"respy_launched_at": -1})
                    logger.info(lm("farm_early_respy_no_spies", city=name))
                continue

            if now >= return_at:
                # What came home? Three different things used to be read as one "bounce":
                #   • a zero-loot return we actually SAW (recorded by the movements collector)
                #     → the raid turned back from a sea fight or found nothing: a real signal,
                #       the target becomes a fleet target and gets a full re-scout;
                #   • the wave never left (deferred, then dropped from the attack queue)
                #     → not a bounce, retry;
                #   • no return recorded at all → we simply did not see it (movements were not
                #     refreshed while it sailed home). That is missing data, not evidence: do
                #     NOT brand the target, but require a fresh full sweep before the next raid.
                recent = _recent_return_loot(t) if int(t.get("last_attack_at", 0) or 0) > 0 else -1
                if recent is None and not mv_fresh and now - return_at < 1800:
                    # can't see the movements right now — look again shortly before deciding
                    farm_update(tid, {"attack_return_at": now + random.randint(180, 360)})
                    continue
                if recent == 0:
                    # Every wave is sent on a scout that found the way clear. One empty return
                    # can be bad timing; several in a row mean something turns the troops back
                    # that the scouts do not show (seen 16/11: two waves, each after a clean
                    # full sweep, each back empty from a full warehouse). Another sweep would
                    # read "clean" again and cost another round trip — stop and say so.
                    strikes = _empty_return_strikes()
                    empties = _consecutive_empty_returns(t)
                    if strikes and empties >= strikes:
                        farm_update(tid, {"state": "IDLE", "enabled": 0, "next_action": "spy",
                                          "is_fleet_target": 1, "clean_sweeps": 0,
                                          "swept_at": 0, "respy_launched_at": 0})
                        logger.warning(lm("farm_empty_returns_paused",
                                          city=name, empties=lm_int(empties)))
                        try:
                            from telegram_notifier import notify_farm_empty_returns
                            notify_farm_empty_returns(name, t.get("target_player", ""), empties)
                        except Exception:
                            pass
                        continue
                    delay = random.randint(*_RELAUNCH_DELAY_RANGE) * 60
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + delay,
                                      "next_action": "spy", "is_fleet_target": 1,
                                      "clean_sweeps": 0, "respy_launched_at": 0})
                    logger.warning(lm("farm_empty_return", city=name, mins=lm_int(delay // 60)))
                    continue
                if recent is None and not _attack_was_sent(t):
                    # The raid never left port (deferred for lack of ships, then dropped from the
                    # attack queue). Not a bounce: keep the target's classification and intel,
                    # un-count the phantom raid and retry the attack.
                    delay = random.randint(*_RELAUNCH_DELAY_RANGE) * 60
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + delay,
                                      "next_action": "attack", "respy_launched_at": 0,
                                      "total_raids": max(0, int(t.get("total_raids", 0)) - 1)})
                    logger.warning(lm("farm_attack_never_left",
                                      city=name, mins=lm_int(delay // 60)))
                    continue
                if recent is None:
                    delay = random.randint(*_RELAUNCH_DELAY_RANGE) * 60
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + delay,
                                      "next_action": "spy", "swept_at": 0,
                                      "respy_launched_at": 0})
                    logger.warning(lm("farm_return_not_observed",
                                      city=name, mins=lm_int(delay // 60)))
                    continue
                if int(t.get("respy_launched_at", 0)) > 0:
                    # An early re-spy is already in flight/done — normally hand straight to
                    # the SPYING evaluator (attacks as soon as the report + ships are ready),
                    # skipping the IDLE backoff and a redundant second scout.
                    # FLEET-TARGET FRESHNESS GUARD: the early report is only trustworthy while
                    # the driven-off fleet is still dispersed. If the troops' return dragged on
                    # (overnight downtime) so the fleet has had time to come back
                    # (enemy_return_at in the past) or the scout is simply stale, that "clean
                    # port" reading is worthless — don't send troops blind into a re-garrisoned
                    # port (seen live at Braavos). Force a fresh full scout instead.
                    ret_at  = int(t.get("enemy_return_at", 0) or 0)
                    spy_age = now - int(t.get("last_spy_at", 0) or 0)
                    if int(t.get("is_fleet_target", 0)) == 1 and (
                            (ret_at and ret_at <= now)
                            or spy_age > _early_report_max_age_secs()):
                        farm_update(tid, {"state": "IDLE", "next_run_at": now,
                                          "next_action": "spy", "respy_launched_at": 0})
                        logger.info(lm("farm_early_report_stale",
                                       city=name, mins=lm_int(max(0, spy_age // 60))))
                        continue
                    farm_update(tid, {"state": "SPYING", "respy_launched_at": 0})
                    logger.info(lm("farm_evaluating_early_report", city=name))
                    continue
                # ── Loop mode (F12): hammer until dry ───────────────────────────
                # The troops are home with a REAL return recorded (bounce/None handled above).
                # Count consecutive returns below min_loot; once _LOOP_DRY_STRIKES in a row the
                # warehouse is empty → disable the target (one-shot drain) and hide it. A good
                # haul resets the counter. Otherwise relaunch in seconds (fleet still forces a
                # re-scout via next_action='spy').
                if str(t.get("mode", "farm")) == "loop":
                    recent = _recent_return_loot(t)
                    min_loot = int(t.get("min_loot", 50000))
                    if recent is not None and recent < min_loot:
                        low = int(t.get("low_raids", 0) or 0) + 1
                        if low >= _LOOP_DRY_STRIKES:
                            logger.info(lm("loop_target_dry",
                                           city=name, low=lm_int(low), min_loot=lm_int(min_loot)))
                            try:
                                from telegram_notifier import notify_farm_drained
                                notify_farm_drained(name, t.get("target_player", ""), recent)
                            except Exception:
                                pass
                            try:
                                from espionage_manager import _auto_mark_ignored
                                _auto_mark_ignored(tid, t.get("target_player", ""),
                                                   t.get("island_x", ""), t.get("island_y", ""),
                                                   f"Seco pelo loop — regresso {recent} < {min_loot}")
                            except Exception:
                                pass
                            farm_update(tid, {"state": "IDLE", "enabled": 0,
                                              "low_raids": low, "next_action": "attack"})
                            continue
                        farm_update(tid, {"low_raids": low})
                        logger.info(lm("loop_low_return",
                                       city=name, loot=lm_int(recent), min_loot=lm_int(min_loot),
                                       low=lm_int(low), strikes=lm_int(_LOOP_DRY_STRIKES)))
                    elif recent is not None and int(t.get("low_raids", 0) or 0) != 0:
                        farm_update(tid, {"low_raids": 0})   # good haul resets the dry counter

                    need_spy = _next_round_needs_spy(t)
                    delay = random.randint(*_LOOP_RELAUNCH_DELAY_RANGE)
                    farm_update(tid, {"state": "IDLE", "next_run_at": now + delay,
                                      "next_action": "spy" if need_spy else "attack"})
                    logger.info(lm("loop_next_wave",
                                   city=name, secs=lm_int(delay),
                                   action="spy" if need_spy else "attack"))
                    continue

                # Safe targets keep bombing until drained (no raid-count cadence); only a
                # present/known fleet forces a re-spy next round. Mirror the real gate.
                next_action = "spy" if _next_round_needs_spy(t) else "attack"
                delay = random.randint(*_RELAUNCH_DELAY_RANGE) * 60
                farm_update(tid, {"state": "IDLE", "next_run_at": now + delay,
                                  "next_action": next_action})
                logger.info(lm("farm_troops_returned",
                               city=name, mins=lm_int(delay // 60), action=next_action))
            continue

    _log_held()
