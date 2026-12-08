#! /usr/bin/env python3
# -*- coding: utf-8 -*-

import contextlib
import json
import math
import os
import random
import signal
import sys
import time

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

from empire_utils import (
    LOGS_DIR, QUEUE_SETTINGS_PATH, UPDATE_INTERVAL, SCAN_NIGHT_INTERVAL,
    ACTIVE_HOURS_START, ACTIVE_HOURS_END,
    FORCE_EMPIRE_FLAG, FORCE_QUEUE_FLAG, FORCE_MOVEMENTS_FLAG,
    FORCE_IMPORT_REPORTS_FLAG, FORCE_MILITARY_FLAG, FORCE_COSTS_FLAG, FORCE_WINE_BUY_FLAG, lm, lm_int, logger,
)
from empire_utils import atomic_write_json
import settings_registry

from ikabot.helpers.getJson import getCity
from ikabot.config import actionRequest


_RESOURCES_ENG = ['Wood', 'Wine', 'Marble', 'Crystal', 'Sulfur']

# Wall-clock cap for a single building-upgrade step. The step used to go through the stock
# expandBuilding, which ends in waitForConstruction and blocked until the building finished
# (seen 2026-10-16: a 34-min freeze on a Polis warehouse step; #4: every successful start
# tripped this cap). The step now sends the upgrade POST itself, so the cap stays only as a
# safety net for a real hang (e.g. a stuck socket read): SIGALRM interrupts the block whatever
# its cause, the heartbeat resumes and the queue retries next cycle. 0 disables it.
BUILD_STEP_TIMEOUT_SECS = int(os.getenv("BUILD_STEP_TIMEOUT_SECS", "150"))


class _BuildStepTimeout(Exception):
    """Raised by the SIGALRM watchdog when an upgrade step outruns BUILD_STEP_TIMEOUT_SECS."""


@contextlib.contextmanager
def _build_step_watchdog(secs):
    """Interrupt the wrapped block after `secs` seconds via SIGALRM.

    Only arms when SIGALRM is available (Unix) and we're on the main thread — setitimer
    raises elsewhere. The previous handler/timer is saved and restored so we never clobber
    another alarm. A no-op (secs<=0 or unsupported) simply runs the block unguarded.
    """
    if secs <= 0 or not hasattr(signal, "SIGALRM"):
        yield
        return

    def _fire(signum, frame):
        raise _BuildStepTimeout()

    try:
        prev_handler = signal.signal(signal.SIGALRM, _fire)
    except (ValueError, OSError):
        # not the main thread → can't arm; run unguarded rather than crash the cycle
        yield
        return
    prev_timer = signal.setitimer(signal.ITIMER_REAL, secs)[0] if hasattr(signal, "setitimer") else 0
    try:
        yield
    finally:
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)  # disarm ours
        signal.signal(signal.SIGALRM, prev_handler)
        if prev_timer and hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, prev_timer)  # restore any pre-existing alarm


# ── Queue persistence ─────────────────────────────────────────────────────────

def _load_queue():
    try:
        from db_manager import load_queue
        return load_queue()
    except Exception:
        logger.warning(lm("queue_read_failed"), exc_info=True)
        # "_base" present → a later save merges (nothing to change) instead of treating this
        # empty placeholder as the whole queue and wiping the real one.
        return {"queues": {}, "inProgress": {}, "transportErrors": {}, "enabled": True,
                "_base": {"enabled": True, "items": {}, "order": {}, "inProgress": {},
                          "transportErrors": {}}}


def _save_queue(data):
    from db_manager import save_queue
    save_queue(data)


def has_building_queue(data=None):
    if data is None:
        data = _load_queue()
    if not data.get("enabled", True):
        return False
    if any(len(items) > 0 for items in data.get("queues", {}).values()):
        return True
    # Also return True for stale inProgress entries (past ETA, no queue items) so the
    # cleanup pass in process_building_queue gets a chance to remove them.
    now = time.time()
    queues = data.get("queues", {})
    for city_name, ip in data.get("inProgress", {}).items():
        if not queues.get(city_name) and ip.get("eta", 0) <= now:
            return True
    return False


# ── When does a queue-only wake need the building pass? (P13.24) ───────────────
# The pass opens the city view of every city with queued items (15-30s apart). It used to run
# on EVERY wake of the main loop — and most wakes are for a farm or spy ETA, with nothing to
# do for construction. Now it runs only when something of its own happened.
_BUILD_RETRY_SECS = 1800      # cities waiting on resources/citizens are re-checked this often
_build_pass = {"at": 0, "sig": None}


def _queue_signature(data):
    """What is queued, per city, in order — changes when the dashboard edits the queue."""
    return json.dumps({
        "enabled": bool(data.get("enabled", True)),
        "queues": {city: [[it.get("id"), it.get("building"), it.get("targetLevel")] for it in items]
                   for city, items in sorted((data.get("queues") or {}).items()) if items},
    }, sort_keys=True)


def _waiting_cities(data):
    """Cities with queued items and nothing under construction (waiting for resources,
    citizens or a transport) — the only ones a periodic retry can help."""
    in_progress = data.get("inProgress") or {}
    return [c for c, items in (data.get("queues") or {}).items() if items and c not in in_progress]


def building_pass_due(reason=None, data=None, now=None):
    """True if a queue-only wake should run the building pass:
      • the dashboard asked for it, or changed the queue since the last pass;
      • a tracked construction finished since the last pass (the next item can start);
      • a transport for a city waiting to build has arrived (the wake was for that);
      • a city is waiting with nothing building and the retry interval has passed.
    A wake for a farm/spy ETA with none of the above no longer touches the cities.
    Never outside the active hours: the pass can't start or move anything then, it only opened
    every city's view. The first pass after the window opens catches up on what finished."""
    if not _in_active_hours():
        return False
    if data is None:
        data = _load_queue()
    if not has_building_queue(data):
        return False
    if now is None:
        now = time.time()
    if reason in ("force_queue", "transport", "construction"):
        return True
    last = _build_pass["at"]
    if _build_pass["sig"] != _queue_signature(data):
        return True
    for ip in (data.get("inProgress") or {}).values():
        if last < ip.get("eta", 0) <= now:
            return True
    return bool(_waiting_cities(data)) and now - last >= _BUILD_RETRY_SECS


def run_building_pass(session, ids, cities):
    """process_building_queue + bookkeeping for building_pass_due. The time is noted BEFORE
    the pass so a pass that raises is not retried on every wake."""
    _build_pass["at"] = time.time()
    try:
        return process_building_queue(session, ids, cities)
    finally:
        try:
            _build_pass["sig"] = _queue_signature(_load_queue())
        except Exception:
            pass


def _run_step(subsystem, fn):
    """Run one smart_sleep work step. Returns True when it ran cleanly.

    These steps used to sit in `except Exception: pass`: a farm/attack/spy pass that blew up
    left no log line and no health record, and was retried every ≤60s in complete silence —
    and this loop is where almost all farm activity runs. Now a failure is logged with its
    traceback and counted in health.json (same streak/alert as the full-cycle health_guard).
    The caller only `continue`s on True, so a step that keeps failing falls through to the
    sleep below instead of spinning the loop hot."""
    from empire_utils import record_success, record_failure
    try:
        fn()
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as exc:
        logger.warning(lm("smart_sleep_step_failed", subsystem=subsystem), exc_info=True)
        try:
            record_failure(subsystem, "%s: %s" % (type(exc).__name__, exc))
        except Exception:
            pass
        return False
    try:
        record_success(subsystem)
    except Exception:
        pass
    return True


def _is_due(subsystem, check):
    """Evaluate a cheap 'is there work?' predicate; a failure is logged (throttled to one
    line per subsystem per 10 min) instead of silently meaning 'nothing to do'."""
    try:
        return bool(check())
    except Exception:
        last = _is_due._logged.get(subsystem, 0)
        if time.time() - last > 600:
            _is_due._logged[subsystem] = time.time()
            logger.warning(lm("smart_sleep_due_check_failed", subsystem=subsystem), exc_info=True)
        return False


_is_due._logged = {}


# ── Sleep scheduling ──────────────────────────────────────────────────────────

def _get_next_construction_eta(data=None):
    """Return the earliest construction completion timestamp across all in-progress cities, or None."""
    if data is None:
        data = _load_queue()
    etas = [
        entry["eta"]
        for entry in data.get("inProgress", {}).values()
        if entry.get("eta", 0) > time.time()
    ]
    return min(etas) if etas else None


def _get_next_transport_eta(data=None):
    """Earliest arrival of an own transport heading to a city WAITING to build (queued items
    and nothing under construction), or None. A city that is already building cannot start
    anything when resources arrive — its construction ETA wakes the pass. Counting those
    arrivals made every consolidation freighter landing in a busy city run the whole pass
    (one city view per queued city) for nothing."""
    if data is None:
        data = _load_queue()
    pending_cities = set(_waiting_cities(data))
    if not pending_cities:
        return None
    path = os.path.join(LOGS_DIR, "movements.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            movements = json.load(f)
    except Exception:
        return None
    now = time.time()
    etas = []
    for m in movements:
        if not m.get("isOwn") or m.get("direction") != "->":
            continue
        dest = m.get("destination", "")
        for city_name in pending_cities:
            if dest.startswith(city_name + " ("):
                arrival = m.get("arrivalTime", 0)
                if arrival > now:
                    etas.append(arrival)
                break
    return min(etas) if etas else None


def _load_queue_settings():
    """queue_settings.json through the shared registry (#16), read afresh on every call so a
    change saved in the dashboard applies on the next check. Never raises: a missing, corrupted
    or non-object file reads as "no settings" (it used to crash every active-hours check)."""
    return settings_registry.load("queue", QUEUE_SETTINGS_PATH)


def _get_active_hours():
    """(start, end) of the ONE window for everything the bot does in the game (P13.32): the
    dashboard setting, else the env window (QUEUE_ACTIVE_HOURS, else SCAN_ACTIVE_HOURS, else
    always). A missing half comes from the env window; an unusable window means the env one."""
    return settings_registry.resolve_hour_window(
        _load_queue_settings().get("activeHours"), (ACTIVE_HOURS_START, ACTIVE_HOURS_END))


def _get_resource_buffer():
    """Return [wood,wine,marble,glass,sulfur] minimum reserves from queue_settings.json."""
    buf = _load_queue_settings().get("resourceBuffer")
    return list(buf) if isinstance(buf, list) and len(buf) == 5 else [0, 0, 0, 0, 0]




def _in_active_hours():
    """Return True if current local hour is within the active hours window."""
    start, end = _get_active_hours()
    if start == 0 and end == 24:
        return True
    return start <= time.localtime().tm_hour < end


def _in_scan_hours():
    """Same window as _in_active_hours (P13.32): the two used to be configured separately and
    this one — which gates spies, raids, the farm, transports and scans — was unset, so those
    ran at any hour while the building queue kept to the dashboard's active hours."""
    return _in_active_hours()


def _secs_until_active():
    """Seconds until the active hours window opens. Returns 0 if already active."""
    if _in_active_hours():
        return 0
    start, _ = _get_active_hours()
    t = time.localtime()
    h, m, s = t.tm_hour, t.tm_min, t.tm_sec
    if h < start:
        return (start - h) * 3600 - m * 60 - s
    return (24 - h + start) * 3600 - m * 60 - s


def _get_next_spy_eta():
    """Earliest upcoming spy step ETA — execute AND collect states. Including the collect
    states (report pickup) means reports are fetched promptly instead of waiting for the
    next hourly cycle, which was stalling the spy pipeline ~1h between each step."""
    try:
        from espionage_manager import _load_missions
        from espionage_manager import _spy_step_due_times
        etas = []
        now = time.time()
        for m in _load_missions().get("missions", []):
            due = _spy_step_due_times(m)
            if due and due > now:
                etas.append(due)
        return min(etas) if etas else None
    except Exception:
        return None


def full_cycle_interval(in_active_hours, day_jitter, night_jitter):
    """Seconds between full empire cycles: UPDATE_INTERVAL inside the active hours,
    SCAN_NIGHT_INTERVAL outside them. The caller draws each jitter once per cycle — drawn
    again on every wake, the night cycle fired on the first lucky draw."""
    if in_active_hours:
        return UPDATE_INTERVAL + day_jitter
    return SCAN_NIGHT_INTERVAL + night_jitter


def smart_sleep(last_full_cycle_time, next_full_jitter, session=None, cycle_interval=None):
    """Sleep until the next full empire cycle, next construction ETA, or next transport arrival,
    whichever is soonest. Returns why it ended: "full", "construction", "transport", "spy",
    "farm", "retry", "hours" or "force_empire" / "force_queue" / "force_movements".

    cycle_interval is the main loop's own interval (full_cycle_interval, jitter included).
    Without it the next cycle is UPDATE_INTERVAL + next_full_jitter away — the day interval,
    which at night is long past: the loop then woke every 60 s until the night cycle."""
    if cycle_interval is None:
        cycle_interval = UPDATE_INTERVAL + next_full_jitter
    next_full_at = last_full_cycle_time + cycle_interval
    q = _load_queue()  # single load — reused by all helpers below
    construction_eta = _get_next_construction_eta(q)
    transport_eta = _get_next_transport_eta(q)
    spy_eta = _get_next_spy_eta()
    farm_eta = None
    try:
        from farm_manager import next_farm_eta
        farm_eta = next_farm_eta()
    except Exception:
        pass

    # A construction that finished since the last building pass (e.g. while that pass or a
    # farm step was running) has no future ETA any more — wake for it right away.
    if any(_build_pass["at"] < ip.get("eta", 0) <= time.time()
           for ip in (q.get("inProgress") or {}).values()):
        construction_eta = time.time()
    candidates = [(construction_eta, "construction"), (transport_eta, "transport"),
                  (spy_eta, "spy"), (farm_eta, "farm")]
    candidates = [c for c in candidates if c[0]]
    eta, eta_kind = min(candidates, key=lambda c: c[0]) if candidates else (None, None)
    # Why the sleep will end — the main loop uses it to skip the building pass on a wake that
    # is not about construction (P13.24).
    reason = "full"

    if eta and _in_active_hours():
        # Wake just after the ETA. The events themselves (spy executeAfter, farm
        # next_run_at, etc.) already carry their own randomised delay, so only a small
        # nudge is needed here — a large jitter would stack on top and make scheduled
        # actions (e.g. a spy due in 13 min) fire 20+ min late.
        wake_for_queue = eta + random.randint(20, 70)
        sleep_secs = max(30, min(next_full_at, wake_for_queue) - time.time())
        if wake_for_queue < next_full_at:
            reason = eta_kind
            eta_str = time.strftime('%H:%M:%S', time.localtime(eta))
            if eta_kind == "construction":
                logger.debug(lm("queue_sleep_until", eta=eta_str, mins=round(sleep_secs / 60)))
            else:
                logger.debug(lm("sleep_until_event", kind=lm("sleep_kind_" + eta_kind),
                                eta=eta_str, mins=round(sleep_secs / 60)))
    else:
        sleep_secs = max(60, next_full_at - time.time())

    # Cities waiting with nothing under construction have no ETA of their own: re-check them
    # every _BUILD_RETRY_SECS (it used to be "on whatever wakes the loop next").
    if has_building_queue(q) and _waiting_cities(q) and _in_active_hours():
        retry_in = max(60, _build_pass["at"] + _BUILD_RETRY_SECS - time.time())
        if retry_in < sleep_secs:
            sleep_secs = retry_in
            reason = "retry"

    if not _in_active_hours():
        secs_to_open = _secs_until_active()
        if 0 < secs_to_open < sleep_secs:
            sleep_secs = secs_to_open + random.randint(1, 5) * 60
            reason = "hours"
            logger.info(lm("queue_sleep_until_hours", mins=round(sleep_secs / 60),
                           start=_get_active_hours()[0]))

    logger.info(lm("cycle_sleep", mins=round(sleep_secs / 60)))
    wake_at = int(time.time() + sleep_secs)
    try:
        atomic_write_json(os.path.join(LOGS_DIR, "next_cycle.json"), {"nextCycleAt": wake_at})
    except Exception:
        pass
    end_time = time.time() + sleep_secs
    while time.time() < end_time:
        # Heartbeat for the container healthcheck + Flask offline watchdog. The per-cycle
        # write in empireFunction can be hours apart at night, so refresh it here (≤60s) so
        # liveness reflects the bot actually running, not the full-cycle cadence.
        try:
            atomic_write_json(os.path.join(LOGS_DIR, "last_alive.json"), {"lastAlive": int(time.time())})
        except Exception:
            pass
        # Notification digest (hourly/daily summary) — no game request, just Telegram/Discord.
        try:
            from telegram_notifier import maybe_send_digest
            maybe_send_digest()
        except Exception:
            pass
        if os.path.exists(FORCE_EMPIRE_FLAG):
            return "force_empire"
        if os.path.exists(FORCE_QUEUE_FLAG):
            try:
                os.remove(FORCE_QUEUE_FLAG)
            except Exception:
                pass
            return "force_queue"
        if os.path.exists(FORCE_MOVEMENTS_FLAG):
            return "force_movements"

        # F6 attack watch: periodically refresh movements so incoming-attack alerts are
        # timely (opt-in via alert_settings.checkMinutes; refresh_movements keeps the
        # anti-detection delay). Without it, alerts only fire on the hourly cycle.
        if session and _in_scan_hours():
            try:
                from empire_collector import _load_alert_settings, refresh_movements
                from ikabot.helpers.pedirInfo import getIdsOfCities
                check_min = 0
                try:
                    check_min = int(_load_alert_settings().get("checkMinutes", 0))
                except Exception:
                    check_min = 0
                if check_min > 0:
                    last_watch = getattr(smart_sleep, "_last_attack_watch", 0)
                    if time.time() - last_watch >= check_min * 60:
                        smart_sleep._last_attack_watch = time.time()
                        _ids, _ = getIdsOfCities(session)
                        refresh_movements(session, _ids[0])
                        continue
            except Exception:
                pass

        # Manual military refresh triggered by Flask UI (military.json has an 8h cache)
        if session and os.path.exists(FORCE_MILITARY_FLAG):
            try:
                os.remove(FORCE_MILITARY_FLAG)
            except Exception:
                pass
            try:
                from empire_collector import _collect_military_data
                _collect_military_data(session)
                logger.info(lm("force_military_done"))
            except Exception:
                logger.error(lm("force_military_failed"), exc_info=True)
            continue

        # Manual building-costs refresh triggered by Flask UI. Costs otherwise only run
        # inside the full empire cycle (3d cache), so without this the "Force" button
        # would wait for the next cycle — up to hours at night. Gated on scan hours
        # (one HTTP per city). should_update_building_costs() consumes the flag.
        if session and _in_scan_hours() and os.path.exists(FORCE_COSTS_FLAG):
            try:
                from ikabot.helpers.pedirInfo import getIdsOfCities
                from costs_collector import should_update_building_costs, collect_building_costs
                if should_update_building_costs():   # removes the flag
                    _ids, _ = getIdsOfCities(session)
                    collect_building_costs(session, _ids)
                    logger.info(lm("force_costs_done"))
            except Exception:
                logger.error(lm("force_costs_failed"), exc_info=True)
            continue

        # Wine-buy preview (dry-run) triggered by Flask UI — runs even when disabled
        if session and _in_scan_hours() and os.path.exists(FORCE_WINE_BUY_FLAG):
            try:
                os.remove(FORCE_WINE_BUY_FLAG)
            except Exception:
                pass
            try:
                from transport_manager import process_wine_buyer
                process_wine_buyer(session, in_active_hours=True, force_preview=True)
                logger.info(lm("force_wine_buy_done"))
            except Exception:
                logger.error(lm("force_wine_buy_failed"), exc_info=True)
            continue

        # Spy-training preview (F14) — plans from cached files only, no game request
        _spy_flag = os.path.join(LOGS_DIR, ".force_spy_build")
        if os.path.exists(_spy_flag):
            try:
                os.remove(_spy_flag)
            except Exception:
                pass
            try:
                from spy_builder import process_spy_builder
                process_spy_builder(session, force_preview=True)
                logger.info(lm("force_spy_build_done"))
            except Exception:
                logger.error(lm("force_spy_build_failed"), exc_info=True)
            continue

        # Import existing safehouse reports triggered by Flask UI
        if session and os.path.exists(FORCE_IMPORT_REPORTS_FLAG):
            try:
                os.remove(FORCE_IMPORT_REPORTS_FLAG)
            except Exception:
                pass
            try:
                from espionage_manager import import_existing_reports
                import_existing_reports(session)
            except Exception:
                logger.error(lm("force_import_reports_failed"), exc_info=True)
            continue

        # Mass recall of unused stationed spies triggered by Flask UI. Gated on active
        # hours: the sweep fetches every safehouse view (~14 GETs) — outside hours the
        # flag stays put and is picked up when they open.
        if session and _in_scan_hours():
            try:
                from espionage_manager import FORCE_RECALL_UNUSED_FLAG, process_recall_unused_flag
                if os.path.exists(FORCE_RECALL_UNUSED_FLAG):
                    process_recall_unused_flag(session)
                    continue
            except Exception:
                logger.error(lm("force_recall_unused_failed"), exc_info=True)

        # Pending spy dispatch or recalls queued by the Flask UI — process immediately.
        # has_due_recalls: recalls waiting for a spaced retry must not skip the sleep.
        if session:
            import espionage_manager as _esp
            if _is_due("espionage", _esp.has_due_recalls):
                if _run_step("espionage", lambda: _esp._process_recall_queue(session)):
                    continue
            elif _is_due("espionage", _esp.has_pending_dispatch):
                if _run_step("espionage", lambda: _esp.process_dispatch_queue(session)):
                    continue

        # Pending scheduled attacks — dispatch as soon as dispatchAfter is reached.
        # has_due_attacks (not has_pending_attacks): a future-scheduled attack must not
        # short-circuit the sleep below, or this loop spins hot until dispatch time.
        # is_paused() must gate the `continue` paths too: a due item the processor
        # refuses to handle while paused would otherwise spin this loop hot.
        from empire_utils import is_paused
        if session and _in_scan_hours() and not is_paused():
            import attack_manager as _atk
            if _is_due("attack", _atk.has_due_attacks) and _run_step(
                    "attack", lambda: _atk.process_attack_queue(session, in_active_hours=True)):
                continue

        # Target farm (F4) — event-driven: advance any target whose spy/attack/return
        # is due, within ~60s instead of waiting for the next full empire cycle.
        # Runs BEFORE scheduled transports so the income side claims a wake-up first;
        # internal transports below also yield trade ships via the farm reserve.
        if session and _in_scan_hours() and not is_paused():
            import farm_manager as _farm
            if _is_due("farm", _farm.has_due_farm) and _run_step(
                    "farm", lambda: _farm.process_farm_targets(session, in_active_hours=True)):
                continue

        # Spy pipeline steps that came due while asleep (execute warehouse/garrison/movements,
        # collect a report). The sleep length was fixed on entry from the ETAs known THEN, so
        # spies the farm re-armed mid-sleep would otherwise idle until it ended. Spaced ≥15s
        # apart so a step that cannot progress can never spin this loop hot.
        if session and _in_scan_hours() and not is_paused():
            import espionage_manager as _esp2
            if (_is_due("espionage", _esp2.has_due_spy_steps)
                    and time.time() - getattr(smart_sleep, "_last_spy_step", 0) >= 15):
                smart_sleep._last_spy_step = time.time()
                if _run_step("espionage", lambda: _esp2.process_spy_cycle(session)):
                    continue

        # Pending scheduled resource transports (same due-gating as attacks)
        if session and _in_scan_hours() and not is_paused():
            import transport_manager as _tr
            if _is_due("transport", _tr.has_due_transports) and _run_step(
                    "transport", lambda: _tr.process_transport_queue(session, in_active_hours=True)):
                continue

        # Opportunistic island scan during idle time — uses the natural sleep
        # variation as an organic source of randomness in batch size
        if session and _in_scan_hours() and (end_time - time.time()) > 50:
            import scan_collector as _scan
            if _is_due("scan", _scan.scan_has_pending) and _run_step(
                    "scan", lambda: _scan.scan_next_island(session)):
                continue  # re-check flags immediately after island scan

        # The loop body (spy/farm/attack processing, HTTP) can run past end_time, making
        # the remaining time negative — clamp so time.sleep never gets a negative value.
        remaining = end_time - time.time()
        if remaining <= 0:
            break
        time.sleep(min(60, remaining))
    return reason


# ── Cost helpers ──────────────────────────────────────────────────────────────

def _get_upgrade_cost_from_cache(city_name, building_name, current_level):
    """Return [wood,wine,marble,glass,sulfur] for the next level."""
    try:
        from db_manager import get_city_building_cost
        entry = get_city_building_cost(city_name, building_name, current_level + 1)
        if entry:
            return [entry.get(k, 0) for k in ("wood", "wine", "marble", "glass", "sulfur")]
    except Exception:
        pass
    return None


def _get_in_transit_to(city_name):
    """Return [wood,wine,marble,glass,sulfur] of own fleets already heading to city_name."""
    path = os.path.join(LOGS_DIR, "movements.json")
    if not os.path.exists(path):
        return [0, 0, 0, 0, 0]
    try:
        with open(path) as f:
            movements = json.load(f)
    except Exception:
        return [0, 0, 0, 0, 0]
    totals = [0, 0, 0, 0, 0]
    for m in movements:
        if not m.get("isOwn") or m.get("direction") != "->":
            continue
        if not m.get("destination", "").startswith(city_name + " ("):
            continue
        for r in m.get("resources", []):
            res_name = r.get("resource", "")
            if res_name not in _RESOURCES_ENG:
                continue
            try:
                amount = int(str(r.get("amount", "0")).replace(",", "").replace(".", ""))
            except ValueError:
                continue
            totals[_RESOURCES_ENG.index(res_name)] += amount
    return totals


# Cargo that left our own cities since resources.json was written. The snapshot is only
# refreshed by the full empire cycle, but the building queue, manual transports, the
# consolidation and the wine balancer all ship from it within the same cycle: without this
# ledger a later step saw stock that had already sailed (a city could be drained below its
# buffer and its own queue reservation, or the dispatch was refused). In memory only: a
# restart starts with a fresh empire cycle anyway.
_shipments = []   # [(at, origin_city_id, [wood, wine, marble, glass, sulfur]), ...]


def _record_shipment(origin_city_id, send_list, at=None):
    """Note cargo that left origin_city_id (called after a successful dispatch)."""
    if sum(int(v or 0) for v in send_list) <= 0:
        return
    _shipments.append((time.time() if at is None else at, str(origin_city_id),
                       [int(v or 0) for v in send_list]))


def _apply_shipments(resources, snapshot_at, own_cities):
    """Subtract the cargo shipped after snapshot_at from each origin's stock, in place.
    Entries older than the snapshot are already reflected in it and are dropped."""
    _shipments[:] = [s for s in _shipments if s[0] > snapshot_at]
    if not _shipments:
        return resources
    id_to_name = {str(c.get("cityId")): c.get("name", "") for c in own_cities or []}
    for _at, city_id, send_list in _shipments:
        city = resources.get(id_to_name.get(city_id, ""))
        if not isinstance(city, dict):
            continue
        for i, key in enumerate(_RESOURCES_ENG):
            if send_list[i] and key in city:
                city[key] = max(0, int(city.get(key, 0) or 0) - send_list[i])
    return resources


def _load_resources_json():
    """resources.json, minus what our own transports shipped since it was written."""
    path = os.path.join(LOGS_DIR, "resources.json")
    if not os.path.exists(path):
        return {}
    try:
        snapshot_at = os.path.getmtime(path)
        with open(path) as f:
            resources = json.load(f)
    except Exception:
        return {}
    if _shipments:
        try:
            with open(os.path.join(LOGS_DIR, "own_cities.json")) as f:
                own_cities = json.load(f)
        except Exception:
            own_cities = []
        _apply_shipments(resources, snapshot_at, own_cities)
    return resources


def _load_empire_json():
    path = os.path.join(LOGS_DIR, "empire.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _get_total_upgrade_cost(costs_cache, city_name, building_name, from_level, to_level):
    """Sum building_costs.json entries for all levels from_level+1 through to_level."""
    bdata = costs_cache.get("cities", {}).get(city_name, {}).get(building_name)
    if not bdata:
        return None
    total = [0, 0, 0, 0, 0]
    found = False
    for lv in range(from_level + 1, to_level + 1):
        entry = bdata.get("costs", {}).get(str(lv))
        if entry:
            found = True
            for j, k in enumerate(("wood", "wine", "marble", "glass", "sulfur")):
                total[j] += entry.get(k, 0)
    return total if found else None


def _calc_city_reserved(city_name, queues, empire, costs_cache):
    """Return [wood,wine,marble,glass,sulfur] reserved for ALL pending queue items of city_name."""
    reserved = [0, 0, 0, 0, 0]
    for item in queues.get(city_name, []):
        bname = item["building"]
        target_lv = item.get("targetLevel", 0)
        val = str(empire.get(city_name, {}).get(bname, "0")).replace("+", "")
        cur_lv = int(val) if val.isdigit() else 0
        if target_lv <= cur_lv:
            continue
        cost = _get_total_upgrade_cost(costs_cache, city_name, bname, cur_lv, target_lv)
        if cost:
            for i in range(5):
                reserved[i] += cost[i]
    return reserved


# ── Transport dispatch ────────────────────────────────────────────────────────


def _dispatch_transport(session, origin_city_id, dest_city_id, island_id, ships, send_list, use_freighters=False):
    """Fire one transport dispatch. Returns True on server success (type=10), False otherwise."""
    html = session.get()
    current_city = getCity(html)
    curr_id = current_city["id"]

    session.post(params={
        "action": "header",
        "function": "changeCurrentCity",
        "actionRequest": actionRequest,
        "oldView": "city",
        "cityId": str(origin_city_id),
        "backgroundView": "city",
        "currentCityId": str(curr_id),
        "ajax": "1",
    })
    time.sleep(random.randint(3, 7))

    data = {
        "action": "transportOperations",
        "function": "loadTransportersWithFreight",
        "destinationCityId": str(dest_city_id),
        "islandId": str(island_id),
        "oldView": "", "position": "", "avatar2Name": "", "city2Name": "",
        "type": "", "activeTab": "",
        "transportDisplayPrice": "0", "premiumTransporter": "0",
        "capacity": "5", "max_capacity": "5", "jetPropulsion": "0",
        "backgroundView": "city",
        "currentCityId": str(origin_city_id),
        "templateView": "transport",
        "currentTab": "tabSendTransporter",
        "actionRequest": actionRequest,
        "ajax": "1",
    }
    if use_freighters:
        data["usedFreightersShips"] = str(ships)
        data["transporters"] = "0"
    else:
        data["transporters"] = str(ships)

    for i, amount in enumerate(send_list):
        if amount > 0:
            key = "cargo_resource" if i == 0 else "cargo_tradegood{:d}".format(i)
            data[key] = str(amount)

    resp = session.post(params=data)
    try:
        ok = json.loads(resp, strict=False)[3][1][0]["type"] == 10
    except Exception:
        return False
    if ok:
        _record_shipment(origin_city_id, send_list)
    return ok


def _build_send_list(surplus, remaining, ship_cap, ships_available):
    """Build a send_list (5 resources) and ships_to_use from surplus and remaining need.
    Returns (send_list, ships_to_use) where send_list sums to 0 if nothing can be sent."""
    send_list = [0, 0, 0, 0, 0]
    for i in range(5):
        if remaining[i] == 0 or surplus[i] == 0:
            continue
        to_send = min(surplus[i], remaining[i])
        to_send = math.ceil(to_send / 1000) * 1000
        to_send = min(to_send, surplus[i])
        if to_send > 0:
            send_list[i] = to_send

    total = sum(send_list)
    if total == 0:
        return send_list, 0

    ships_needed = math.ceil(total / ship_cap)
    ships_to_use = min(ships_available, ships_needed)

    if ships_to_use < ships_needed:
        # Capacity-constrained: fill available capacity across resources in order
        capacity = ships_to_use * ship_cap
        scaled = [0, 0, 0, 0, 0]
        for i in range(5):
            if send_list[i] == 0 or capacity <= 0:
                continue
            fits = min(send_list[i], capacity)
            fits = (fits // 1000) * 1000
            scaled[i] = fits
            capacity -= fits
        send_list = scaled
        total = sum(scaled)

    return send_list, ships_to_use


def _try_transport(session, city_name, city_id, city_data, next_item, target_b, queues, name_to_id, transport_errors=None):
    """Dispatch missing resources from surplus cities toward city_name.
    One bundled fleet per source city (all resources in one dispatch).
    Trade ships go first (faster); freighters then carry any remaining need — including
    when no trade ships are free. Returns True if at least one transport was dispatched."""
    from ikabot.helpers.naval import getAvailableShips, getAvailableFreighters
    from ikabot.helpers.pedirInfo import getShipCapacity

    building_name = next_item["building"]
    current_level = target_b["level"]

    costs_cache = {}
    try:
        from db_manager import get_building_costs
        costs_cache = get_building_costs()
    except Exception:
        pass

    cost = _get_total_upgrade_cost(costs_cache, city_name, building_name,
                                   current_level, current_level + 1)
    if cost is None:
        logger.warning(lm("queue_no_cost_data", city=city_name, building=building_name))
        try:
            from ikabot.function.constructionList import getResourcesNeeded
            cost = getResourcesNeeded(session, city_data, target_b, current_level, current_level + 1)
        except Exception:
            import traceback
            print(traceback.format_exc())
            return False
        if cost is None or cost == [-1, -1, -1, -1, -1]:
            return False

    available = city_data.get("availableResources", [0] * 5)
    buf = _get_resource_buffer()
    missing = [max(0, cost[i] + (buf[i] if cost[i] > 0 else 0) - available[i]) for i in range(5)]
    if all(m == 0 for m in missing):
        return False

    in_transit = _get_in_transit_to(city_name)
    net_missing = [max(0, missing[i] - in_transit[i]) for i in range(5)]

    missing_desc = ", ".join(
        "{} {}".format(net_missing[i], _RESOURCES_ENG[i])
        for i in range(5) if net_missing[i] > 0
    )
    logger.info(lm("queue_transport_missing", city=city_name, building=building_name,
                   missing=missing_desc or "0"))

    if all(m == 0 for m in net_missing):
        logger.info(lm("queue_transport_waiting", city=city_name))
        return False

    # No early bail when trade ships are 0 — freighters can still carry the load below.
    ships_available = getAvailableShips(session)
    ship_cap, freighter_cap = getShipCapacity(session)

    # Leave trade ships for imminent farm raids; the freighter pass below picks up the
    # slack, so construction is delayed (at worst) but the farm is never starved.
    try:
        from farm_manager import apply_ship_reserve
        ships_available = apply_ship_reserve(ships_available, "queue")
    except Exception:
        pass

    all_resources = _load_resources_json()
    empire = _load_empire_json()

    sources = []
    for src_name, src_id in name_to_id.items():
        if src_name == city_name:
            continue
        src_res = all_resources.get(src_name, {})
        src_avail = [src_res.get(_RESOURCES_ENG[i], 0) for i in range(5)]
        reserved = _calc_city_reserved(src_name, queues, empire, costs_cache)
        surplus = [max(0, src_avail[i] - reserved[i] - buf[i]) for i in range(5)]
        if any(s > 0 for s in surplus):
            sources.append((src_name, src_id, surplus))

    sources.sort(key=lambda x: sum(x[2]), reverse=True)

    if not sources:
        logger.warning(lm("queue_no_surplus", city=city_name))
        return False

    island_id = city_data.get("islandId", "")
    first_route = True
    dispatched = False
    remaining = list(net_missing)
    used_sources = set()

    # ── Transporter pass: one bundled fleet per source city ───────────────────
    for src_name, src_id, surplus in sources:
        if ships_available == 0 or all(r == 0 for r in remaining):
            break

        send_list, ships_to_use = _build_send_list(surplus, remaining, ship_cap, ships_available)
        if sum(send_list) == 0:
            continue

        if not first_route:
            time.sleep(random.randint(12, 30))
        first_route = False

        success = _dispatch_transport(session, src_id, city_id, island_id,
                                      ships_to_use, send_list)
        if success:
            dispatched = True
            used_sources.add(src_name)
            for i in range(5):
                remaining[i] = max(0, remaining[i] - send_list[i])
                surplus[i] = max(0, surplus[i] - send_list[i])
            ships_available -= ships_to_use
            if transport_errors is not None:
                transport_errors.pop(city_name, None)
            sent_desc = ", ".join(
                "{} {}".format(send_list[i], _RESOURCES_ENG[i])
                for i in range(5) if send_list[i] > 0
            )
            logger.info(lm("queue_transport_sent_bundle", city=city_name, resources=sent_desc,
                           origin=src_name, ships=ships_to_use))
        else:
            failed_resource = next((_RESOURCES_ENG[i] for i in range(5) if send_list[i] > 0), "?")
            if transport_errors is not None:
                transport_errors[city_name] = {
                    "failedAt": int(time.time()),
                    "origin": src_name,
                    "resource": failed_resource,
                }
            try:
                from telegram_notifier import notify_transport_error
                notify_transport_error(city_name, failed_resource, src_name)
            except Exception:
                pass
            logger.warning(lm("queue_transport_failed", city=city_name, origin=src_name))

    # ── Freighter pass: fill whatever the (fast) trade ships couldn't carry ────
    # Trade ships go first (faster); freighters then pick up the remaining need —
    # including when no trade ships were free at all, instead of waiting a whole cycle.
    if sum(remaining) > 0:
        try:
            freighters_available = getAvailableFreighters(session)
        except Exception:
            freighters_available = 0

        if freighters_available > 0 and freighter_cap > 0:
            # Prefer source cities that haven't dispatched transporters this cycle (avoid port queue)
            freighter_sources = [s for s in sources if s[0] not in used_sources]
            # One bundled freighter fleet per source city — fill the need from as many
            # cities as it takes (highest-surplus first), instead of dribbling one fleet.
            for src_name, src_id, surplus in freighter_sources:
                if freighters_available <= 0 or all(r == 0 for r in remaining):
                    break

                send_list, freighters_to_use = _build_send_list(
                    surplus, remaining, freighter_cap, freighters_available
                )
                if sum(send_list) == 0:
                    continue

                if not first_route:
                    time.sleep(random.randint(12, 30))
                first_route = False

                success = _dispatch_transport(session, src_id, city_id, island_id,
                                              freighters_to_use, send_list, use_freighters=True)
                if success:
                    dispatched = True
                    freighters_available -= freighters_to_use
                    for i in range(5):
                        remaining[i] = max(0, remaining[i] - send_list[i])
                    sent_desc = ", ".join(
                        "{} {}".format(send_list[i], _RESOURCES_ENG[i])
                        for i in range(5) if send_list[i] > 0
                    )
                    logger.info(lm("queue_freighter_sent", city=city_name, resources=sent_desc,
                                   origin=src_name, ships=freighters_to_use))
                else:
                    logger.warning(lm("queue_freighter_failed", city=city_name, origin=src_name))

    return dispatched


# ── Main queue processor ──────────────────────────────────────────────────────

def _needs_transport_for_buffer(city_name, item, target_b, city_data):
    """True if doing this upgrade now would push some resource below the configured
    buffer — i.e. a top-up transport is warranted even though the server would allow it."""
    buf = _get_resource_buffer()
    if not any(b > 0 for b in buf):
        return False
    cost_check = _get_upgrade_cost_from_cache(city_name, item["building"], target_b["level"])
    if cost_check is None:
        return False
    avail_check = city_data.get("availableResources", [0] * 5)
    return any(cost_check[i] > 0 and avail_check[i] - cost_check[i] < buf[i] for i in range(5))


def _upgrade_params(city_id, building):
    """Parameters of the UpgradeExistingBuilding POST for one building (the stock
    expandBuilding request). actionRequest is ikabot's placeholder, which the session swaps
    for the live token — passing params (not a URL string) keeps a spent token out of the
    request cache."""
    return {
        "action":         "UpgradeExistingBuilding",
        "actionRequest":  actionRequest,
        "cityId":         city_id,
        "position":       building["position"],
        "level":          building["level"],
        "currentCityId":  city_id,
        "backgroundView": "city",
        "templateView":   building["building"],
        "ajax":           1,
    }


def _count_failed_attempt(items, item, city_name):
    """One more failed start for the head item; after 5 in a row it leaves the queue."""
    item["failedAttempts"] = item.get("failedAttempts", 0) + 1
    if item["failedAttempts"] >= 5:
        logger.warning(lm("queue_item_dropped", n=item["failedAttempts"], building=item["building"]))
        items.pop(0)
        try:
            from telegram_notifier import notify_queue_item_dropped
            notify_queue_item_dropped("build", "%s — %s" % (city_name, item["building"]), lm("queue_dropped_reason", n=lm_int(item["failedAttempts"])))
        except Exception:
            pass


def process_building_queue(session, ids, cities):
    """Process one queue cycle. Returns True if any transport was dispatched."""
    from empire_utils import is_paused
    if is_paused():
        logger.info(lm("queue_paused"))
        return False
    logger.debug(lm("queue_cycle_start", ts=time.strftime('%H:%M:%S')))
    data = _load_queue()
    if not data.get("enabled", True):
        return False
    queues = data.get("queues", {})
    in_progress = data.get("inProgress", {})
    transport_errors = data.setdefault("transportErrors", {})
    transport_errors_snapshot = dict(transport_errors)
    changed = False
    dispatched_any = False

    name_to_id = {cities[cid]["name"]: cid for cid in ids if cid in cities}

    first_city = True
    for city_name in random.sample(list(queues.keys()), len(queues)):
        items = queues[city_name]
        if not items:
            continue

        city_id = name_to_id.get(city_name)
        if not city_id:
            logger.warning(lm("queue_city_not_found", city=city_name))
            continue

        if not first_city:
            time.sleep(random.randint(15, 30))
        first_city = False

        html = session.get("view=city&cityId={}".format(city_id))
        city_data = getCity(html)

        # ── Check if tracked in-progress construction has completed ──────────
        ip = in_progress.get(city_name)
        if ip:
            ip_pos = ip.get("position")
            if ip_pos is not None and ip_pos < len(city_data["position"]):
                still_busy = bool(city_data["position"][ip_pos].get("isBusy"))
            else:
                still_busy = any(
                    b.get("isBusy") and b["name"] == ip["building"]
                    for b in city_data["position"]
                )
            if not still_busy:
                logger.info(lm("queue_construction_done", city=city_name, building=ip["building"]))
                try:
                    from telegram_notifier import notify_construction_done
                    notify_construction_done(city_name, ip["building"], ip.get("toLevel", ip.get("fromLevel", 0) + 1))
                except Exception:
                    pass
                if items and items[0]["building"] == ip["building"]:
                    still_below = any(
                        b["name"] == items[0]["building"] and b["level"] < items[0]["targetLevel"]
                        for b in city_data["position"]
                    )
                    if not still_below:
                        items.pop(0)
                del in_progress[city_name]
                changed = True

        if not items:
            continue

        # ── Skip if any construction is already running ──────────────────────
        if any(b.get("isBusy") for b in city_data["position"]):
            if city_name not in in_progress:
                busy_b = next((b for b in city_data["position"] if b.get("isBusy")), None)
                if busy_b and items:
                    in_progress[city_name] = {
                        "building": busy_b.get("name") or items[0]["building"],
                        "position": busy_b["position"],
                        "fromLevel": busy_b.get("level", 0),
                        "toLevel": busy_b.get("level", 0) + 1,
                        "startedAt": int(time.time()),
                        "eta": int(busy_b.get("completed", 0)),
                    }
                    changed = True
            logger.debug(lm("queue_city_busy", city=city_name))

            # ── F8.b: pre-stage the NEXT queued item while this one builds ──────
            # Construction takes hours during which no resources are moved otherwise.
            # Move what the next item needs now so it can start the moment a slot frees.
            if _in_active_hours():
                busy_names = {b["name"] for b in city_data["position"] if b.get("isBusy")}
                pre_item = next(
                    (it for it in items
                     if it["building"] not in busy_names
                     and any(b["name"] == it["building"] and not b.get("isMaxLevel")
                             and b["level"] < it["targetLevel"]
                             for b in city_data["position"])),
                    None,
                )
                if pre_item:
                    pre_cands = [
                        b for b in city_data["position"]
                        if b["name"] == pre_item["building"]
                        and not b.get("isMaxLevel") and b["level"] < pre_item["targetLevel"]
                    ]
                    pre_target = min(pre_cands, key=lambda b: b["level"])
                    if pre_target.get("canUpgrade") is False or _needs_transport_for_buffer(
                            city_name, pre_item, pre_target, city_data):
                        logger.info(lm("queue_prestage", city=city_name, building=pre_item["building"]))
                        if _try_transport(session, city_name, city_id, city_data, pre_item,
                                          pre_target, queues, name_to_id, transport_errors):
                            dispatched_any = True
            continue

        # ── Try to start the next item ────────────────────────────────────────
        next_item = items[0]
        candidates = [
            b for b in city_data["position"]
            if b["name"] == next_item["building"]
            and not b.get("isMaxLevel")
            and b["level"] < next_item["targetLevel"]
        ]
        target_b = min(candidates, key=lambda b: b["level"]) if candidates else None

        if target_b is None:
            # No candidate: building absent, already at/above target, or all instances at max level
            all_instances = [b for b in city_data["position"] if b["name"] == next_item["building"]]
            if not all_instances:
                logger.warning(lm("queue_building_not_found", city=city_name, building=next_item["building"]))
            elif all(b.get("isMaxLevel") for b in all_instances):
                logger.info(lm("queue_max_level", city=city_name, building=next_item["building"]))
            else:
                logger.info(lm("queue_target_reached", city=city_name, building=next_item["building"], level=next_item["targetLevel"]))
            items.pop(0)
            changed = True
            continue

        # ── Determine if transport is needed (server + buffer check) ─────────
        need_transport = (target_b.get("canUpgrade") is False
                          or _needs_transport_for_buffer(city_name, next_item, target_b, city_data))

        if need_transport:
            if _in_active_hours():
                if _try_transport(session, city_name, city_id, city_data, next_item,
                                  target_b, queues, name_to_id, transport_errors):
                    dispatched_any = True
            else:
                _ah_s, _ah_e = _get_active_hours()
                logger.debug(lm("queue_outside_hours", start=_ah_s, end=_ah_e))
            continue

        if city_data.get("freeCitizens", 1) == 0:
            logger.warning(lm("queue_no_citizens", city=city_name, building=next_item["building"]))
            continue

        if not _in_active_hours():
            _ah_s, _ah_e = _get_active_hours()
            logger.debug(lm("queue_outside_hours", start=_ah_s, end=_ah_e))
            continue

        # ── Fire the upgrade POST ─────────────────────────────────────────────
        logger.debug(lm("queue_attempting", city=city_name, building=next_item["building"],
                       lv=target_b["level"], btype=target_b["building"], pos=target_b["position"],
                       can=target_b.get("canUpgrade"), cit=city_data.get("freeCitizens")))

        # The upgrade POST is sent here instead of through the stock expandBuilding, which ends
        # in waitForConstruction and blocks until the building finishes — every successful start
        # tripped the watchdog and counted as a failure (#4). Same 5-15 s pause as the stock
        # path, and no other request between the view=city read above and the POST.
        from transport_manager import _post_feedback
        resp = ""
        try:
            with _build_step_watchdog(BUILD_STEP_TIMEOUT_SECS):
                time.sleep(random.randint(5, 15))
                resp = session.post(params=_upgrade_params(city_id, target_b))
        except _BuildStepTimeout:
            # A real hang (e.g. a stuck socket read). Bail out so the heartbeat resumes and
            # autoheal doesn't restart us; the queue retries next cycle.
            logger.warning(lm("queue_step_timeout", city=city_name, secs=BUILD_STEP_TIMEOUT_SECS))
            _count_failed_attempt(items, next_item, city_name)
            changed = True
            continue
        fb_type, fb_text = _post_feedback(resp or "")
        if fb_type == 11:
            logger.warning(lm("queue_game_feedback", city=city_name, text=fb_text))

        time.sleep(random.randint(1, 4))
        html2 = session.get("view=city&cityId={}".format(city_id))
        city2 = getCity(html2)
        pos_idx = target_b["position"]
        started = False
        if pos_idx < len(city2["position"]):
            b = city2["position"][pos_idx]
            if b.get("isBusy"):
                in_progress[city_name] = {
                    "building": next_item["building"],
                    "position": pos_idx,
                    "fromLevel": target_b["level"],
                    "toLevel": target_b["level"] + 1,
                    "startedAt": int(time.time()),
                    "eta": int(b.get("completed", 0)),
                }
                started = True
                changed = True
                next_item["failedAttempts"] = 0  # "5 in a row" must mean 5 consecutive failures
                logger.info(lm("queue_started", city=city_name, building=next_item["building"],
                               from_lv=target_b["level"], to_lv=target_b["level"] + 1))

        if not started:
            logger.warning(lm("queue_start_failed", city=city_name, building=next_item["building"]))
            b_diag = city2["position"][pos_idx] if pos_idx < len(city2["position"]) else {}
            logger.warning("      -> [diag] pos=%s level=%s canUpgrade=%s isMaxLevel=%s isBusy=%s building=%s",
                           pos_idx, b_diag.get("level"), b_diag.get("canUpgrade"),
                           b_diag.get("isMaxLevel"), b_diag.get("isBusy"), b_diag.get("building"))
            _count_failed_attempt(items, next_item, city_name)
            changed = True

    # Clean up inProgress entries whose ETA has passed but have no matching queue items.
    # This happens when the user clears/removes queue items while a build is running,
    # leaving an inProgress entry that can never be resolved by the main loop above
    # (because `if not items: continue` skips cities with empty queues).
    now = time.time()
    for city_name in list(in_progress.keys()):
        if queues.get(city_name):
            continue  # non-empty queue — main loop already handles this city
        ip = in_progress[city_name]
        if ip.get("eta", 0) <= now:
            logger.info(lm("queue_stale_cleanup", city=city_name, building=ip.get("building", "?")))
            del in_progress[city_name]
            changed = True

    if changed or transport_errors != transport_errors_snapshot:
        data["queues"] = queues
        data["inProgress"] = in_progress
        _save_queue(data)

    logger.debug(lm("queue_done"))
    return dispatched_any
