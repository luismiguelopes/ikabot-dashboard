"""
Tests for target farming (F4): db_manager farm CRUD + farm_manager state machine.
Run with: python -m pytest tests/ -v
"""
import json
import re
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Stub telegram for attack_manager import chain
if "telegram_notifier" not in sys.modules:
    _tg = types.ModuleType("telegram_notifier")
    _tg.notify_attack_dispatched = lambda *a, **k: None
    _tg.notify_attack_failed = lambda *a, **k: None
    sys.modules["telegram_notifier"] = _tg

import db_manager
import farm_manager as fm


def _setup_db(tmp_path):
    from conftest import setup_db
    setup_db(tmp_path, "farm.db")


# ── db CRUD ───────────────────────────────────────────────────────────────────

def test_farm_add_list_get(tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "AlvoCity",
                         "targetPlayer": "X", "islandId": "7", "islandX": 40, "islandY": 50,
                         "intervalHours": 6, "minLoot": 30000})
    lst = db_manager.farm_list()
    assert len(lst) == 1
    t = db_manager.farm_get("100")
    assert t["target_city_name"] == "AlvoCity"
    assert t["interval_hours"] == 6
    assert t["enabled"] is True
    assert t["state"] == "IDLE"


def test_farm_add_idempotent_keeps_stats(tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "A", "intervalHours": 6})
    db_manager.farm_update("100", {"total_raids": 5, "state": "ATTACKING"})
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "A2", "intervalHours": 9})
    t = db_manager.farm_get("100")
    assert t["target_city_name"] == "A2"      # identity/config refreshed
    assert t["interval_hours"] == 9
    assert t["total_raids"] == 5              # stats preserved
    assert t["state"] == "ATTACKING"          # runtime state preserved


def test_farm_remove(tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "A"})
    assert db_manager.farm_remove("100") == 1
    assert db_manager.farm_list() == []


# ── state machine ─────────────────────────────────────────────────────────────

def _common_patches(monkeypatch, tmp_path, missions=None):
    """Patch farm_manager's external data sources for a controlled run."""
    import espionage_manager as em
    import attack_manager as am
    monkeypatch.setattr(em, "OWN_CITIES_PATH", str(tmp_path / "own.json"))
    monkeypatch.setattr(em, "SPY_COUNTS_PATH", str(tmp_path / "spy.json"))
    monkeypatch.setattr(am, "OWN_CITIES_PATH", str(tmp_path / "own.json"))
    monkeypatch.setattr(am, "MILITARY_JSON_PATH", str(tmp_path / "mil.json"))
    with open(tmp_path / "own.json", "w") as f:
        json.dump([{"cityId": 1, "name": "Home", "x": 41, "y": 50,
                    "safehousePosition": 3, "islandId": "8"}], f)
    with open(tmp_path / "spy.json", "w") as f:
        json.dump({"byCityId": {"1": {"inDefense": 5}}}, f)
    with open(tmp_path / "mil.json", "w") as f:
        json.dump({"byCityName": {"Home": {"troops": {"s303": {"name": "Hoplite", "amount": 200}},
                                            "fleet": {}}}}, f)
    monkeypatch.setattr(em, "_load_missions", lambda: {"missions": missions or []})
    monkeypatch.setattr(em, "SPY_MISSIONS_PATH", str(tmp_path / "missions.json"))  # isolate saves
    monkeypatch.setattr(fm, "MOVEMENTS_PATH", str(tmp_path / "movements.json"))  # isolate
    with open(tmp_path / "movements.json", "w") as f:    # fresh read, nothing in flight
        json.dump([], f)
    monkeypatch.setattr(fm, "_free_ships", lambda s: 50)  # ships available by default
    # Wine ship reserve off by default here — tests that exercise the farm↔wine ship
    # interaction patch transport_manager.wine_ship_reserve themselves.
    import transport_manager as tm
    monkeypatch.setattr(tm, "wine_ship_reserve", lambda: 0, raising=False)
    # Real-time form fetches / movement refresh: stub so attacks don't hit the network or sleep
    monkeypatch.setattr(am, "fetch_troop_journey", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(am, "fetch_fleet_journey", lambda *a, **k: None, raising=False)
    import empire_collector
    monkeypatch.setattr(empire_collector, "refresh_movements", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(empire_collector, "refresh_city_military", lambda *a, **k: None, raising=False)
    import empire_utils
    monkeypatch.setattr(empire_utils, "is_paused", lambda: False)
    # No real anti-detection sleeps in tests; live-check memo must not leak between tests
    monkeypatch.setattr(fm.time, "sleep", lambda *a, **k: None)
    fm._inactive_memo.clear()
    fm._ship_cap_cache.clear()
    # capture queue_add into a list
    added = []
    monkeypatch.setattr(db_manager, "queue_add", lambda q, item: added.append((q, item)) or "id")
    # getShipCapacity stub
    import ikabot.helpers.pedirInfo as pedir
    monkeypatch.setattr(pedir, "getShipCapacity", lambda s: (5000, 25000), raising=False)
    return added


# ── pure queue (prioritise by loot/hour, drain one, then disable) ───────────────

def test_round_trip_and_priority():
    # real troop time known → round trip = ×2; loot/sec ranks targets
    rich_near = {"last_loot": 400000, "last_troop_journey": 2000}   # 400k / 4000s
    poor_far  = {"last_loot": 400000, "last_troop_journey": 8000}   # 400k / 16000s
    assert fm._round_trip_secs(rich_near) == 4000
    assert fm._priority_score(rich_near) > fm._priority_score(poor_far)
    # no journey yet → default round trip; no loot → score 0
    assert fm._round_trip_secs({}) == fm._DEFAULT_ROUND_TRIP
    assert fm._priority_score({"last_loot": 0}) == 0


def test_queue_head_picks_best_loot_per_hour():
    a = {"target_city_id": "1", "state": "IDLE", "last_loot": 100000, "last_troop_journey": 2000}
    b = {"target_city_id": "2", "state": "IDLE", "last_loot": 500000, "last_troop_journey": 2000}
    c = {"target_city_id": "3", "state": "IDLE", "last_loot": 90000,  "last_troop_journey": 2000}
    assert fm._queue_head([a, b, c])["target_city_id"] == "2"


def test_queue_head_prefers_active_target():
    a = {"target_city_id": "1", "state": "IDLE", "last_loot": 999999, "last_troop_journey": 2000}
    b = {"target_city_id": "2", "state": "ATTACKING", "last_loot": 1, "last_troop_journey": 2000}
    # b is mid-cycle (ships committed) → it stays the head even with lower priority
    assert fm._queue_head([a, b])["target_city_id"] == "2"


def test_queue_processes_only_head(monkeypatch, tmp_path):
    """Two IDLE targets due now: only the higher loot/hour one is worked this round."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Pobre", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_add({"targetCityId": "200", "targetCityName": "Rico", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("100", {"next_run_at": 0, "last_loot": 100000, "last_troop_journey": 2000})
    db_manager.farm_update("200", {"next_run_at": 0, "last_loot": 500000, "last_troop_journey": 2000})
    added = _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    # only the rich target was scouted; the poor one stays IDLE, untouched
    assert [q for q, _ in added] == ["spy_dispatch"]
    assert added[0][1]["targetCityId"] == "200"
    assert db_manager.farm_get("200")["state"] == "SPYING"
    assert db_manager.farm_get("100")["state"] == "IDLE"


def test_drained_target_is_disabled(monkeypatch, tmp_path):
    """A ready report below min_loot disables the target for good (and would alert),
    and hides it from the inactives list via an 'ignorar' mark."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 50000})
    now = int(time.time())
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": now - 60})
    report = [{"state": "DONE", "targetCityId": "100", "targetCityName": "Alvo",
               "result": {"resources": {"wood": 10000}}, "garrisonResult": {"troops": {}},
               "executedAt": now}]
    added = _common_patches(monkeypatch, tmp_path, missions=report)
    drained = []
    import telegram_notifier as tg
    tg.notify_farm_drained = lambda *a, **k: drained.append(a)
    ignored = []
    import espionage_manager as em
    monkeypatch.setattr(em, "_auto_mark_ignored", lambda *a, **k: ignored.append(a))

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["enabled"] is False          # disabled for good
    assert [q for q, _ in added] == []    # no attack
    assert len(drained) == 1              # alerted
    assert len(ignored) == 1              # hidden from the inactives list
    assert ignored[0][0] == "100" and "Drenado" in ignored[0][4]


def test_idle_enqueues_spy_when_due(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("100", {"next_run_at": 0})   # due now
    added = _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]
    assert added[0][1]["targetCityId"] == "100"
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_spy_dispatch_uses_configured_agent_count(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7"})
    db_manager.farm_update("100", {"next_run_at": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "get_farm_spy_agents", lambda: 4)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    spy = next(it for q, it in added if q == "spy_dispatch")
    assert spy["numAgents"] == 4


def test_idle_waits_until_due(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo"})
    db_manager.farm_update("100", {"next_run_at": int(time.time()) + 9999})
    added = _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert added == []
    assert db_manager.farm_get("100")["state"] == "IDLE"


def test_spying_with_good_loot_enqueues_attack(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 50000, "marble": 40000}, "reportedAt": 2000},
        "garrisonResult": {"troops": {}},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]
    item = added[0][1]
    assert item["missionType"] == "army" and item["targetType"] == "enemy"
    assert item["transporters"] >= 1
    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING"
    assert t["total_raids"] == 1
    assert t["last_loot"] == 90000


def test_fleet_target_respy_requests_movements(monkeypatch, tmp_path):
    """A known fleet target's re-scout chains a spy-on-movements leg (needMovements=True) so
    the enemy fleet's real return ETA is read instead of guessed."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Martelo", "islandX": 48, "islandY": 44,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 1})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]
    assert added[0][1]["needMovements"] is True
    assert added[0][1]["needGarrison"] is True


def test_movements_eta_feeds_enemy_return_at(monkeypatch, tmp_path):
    """A fleet target's DONE report carrying a real enemy-fleet return ETA (movements scout)
    updates enemy_return_at, so the troop-timing guard runs on real data, not disperse_min.
    With the fleet due back long after the troops land, the raid stays troops-only."""
    _setup_db(tmp_path)
    now = int(time.time())
    eta = now + 10000           # enemy fleet back in ~2.7h — troops land well before
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Martelo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1, "last_troop_journey": 600,
                                   "enemy_return_at": 0})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 50000, "marble": 40000}, "reportedAt": 2000},
        "garrisonResult": {"troops": {}},
        "movementsResult": {"enemyReturnAt": eta},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["enemy_return_at"] == eta       # real ETA stored, not the disperse_min guess
    army  = [it for q, it in added if q == "attack" and it["missionType"] == "army"]
    fleet = [it for q, it in added if q == "attack" and it["missionType"] == "fleet"]
    assert len(army) == 1 and len(fleet) == 0   # troops land before the fleet is back


def test_first_contact_scout_requests_movements(monkeypatch, tmp_path):
    """P12.2: the FIRST live scout of a target (last_spy_at=0) is a full sweep — garrison AND
    movements — not just a garrison snapshot, so a fleet out at sea is caught before the target
    is ever trusted as safe (the Target 3 bounce, 05/11)."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Novo", "islandX": 48, "islandY": 44,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0,
                                   "last_spy_at": 0, "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]
    assert added[0][1]["needGarrison"] is True
    assert added[0][1]["needMovements"] is True       # first contact → full sweep, not fleet-only


def test_clean_garrison_but_returning_fleet_marks_fleet_target(monkeypatch, tmp_path):
    """P12.2: the garrison snapshot reads 0 ships, but the movements leg shows an enemy fleet
    out at sea and due back → the target is reclassified is_fleet_target=1 so the direct-raid
    shortcut can never fire on it again, even when this raid (fleet back long after the troops
    are home) still goes ahead. This is exactly what a garrison-only first scout missed."""
    _setup_db(tmp_path)
    now = int(time.time())
    eta = now + 10000           # fleet back in ~2.7h — troops land & return well before
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Target X", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 0, "last_troop_journey": 600,
                                   "enemy_return_at": 0})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 50000, "marble": 40000}, "reportedAt": 2000},
        "garrisonResult": {"troops": {}},                 # harbour reads empty NOW
        "movementsResult": {"enemyReturnAt": eta},        # ...but a fleet is sailing home
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["is_fleet_target"] == 1          # reclassified → no future direct raid
    assert t["enemy_return_at"] == eta


def test_fleet_target_failed_garrison_not_attacked(monkeypatch, tmp_path):
    """Target 3 06/11: a FLEET target whose garrison report came back success=False with an
    empty troops {} must NOT be raided — a failed scout is not a confirmed clean port. The bot
    re-scouts instead of sending unescorted troops into the local fleet."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Target 3", "islandX": 41, "islandY": 43,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000, "is_fleet_target": 1})
    missions = [{
        "state": "DONE", "targetCityId": "100", "needMovements": True,
        "result": {"resources": {"wood": 4000000, "wine": 1500000}, "reportedAt": 2000},
        "garrisonResult": {"success": False, "troops": {}},   # FAILED scout, not a clean port
        "movementsResult": None,
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                        # no attack dispatched
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE"
    assert t["scout_fail_count"] == 1                         # queued for a fresh re-scout
    assert t["is_fleet_target"] == 1


def test_fleet_target_movements_not_run_not_attacked(monkeypatch, tmp_path):
    """A FLEET target with a CLEAN garrison but whose movements leg never ran (spy returned
    first → movementsResult=None) is NOT confirmed clean: a fleet could be out at sea. The bot
    re-scouts rather than raid on half a sweep (second Target 3 hole)."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Target 3", "islandX": 41, "islandY": 43,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000, "is_fleet_target": 1})
    missions = [{
        "state": "DONE", "targetCityId": "100", "needMovements": True,
        "result": {"resources": {"wood": 4000000, "wine": 1500000}, "reportedAt": 2000},
        "garrisonResult": {"success": True, "troops": {}},    # harbour clean NOW...
        "movementsResult": None,                              # ...but movements never confirmed
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    assert db_manager.farm_get("100")["state"] == "IDLE"


def test_first_contact_movements_not_run_not_attacked(monkeypatch, tmp_path):
    """A first-contact scout (needMovements=True even on a not-yet-fleet target) that comes back
    with a clean garrison but no movements reading is an incomplete sweep → re-scout, never a
    blind first raid. A target is only 'mega safe' after the full triple sweep comes back."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Novo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "spy_dispatched_at": 1000, "is_fleet_target": 0})
    missions = [{
        "state": "DONE", "targetCityId": "100", "needMovements": True,   # first contact → full sweep
        "result": {"resources": {"wood": 50000, "marble": 40000}, "reportedAt": 2000},
        "garrisonResult": {"success": True, "troops": {}},
        "movementsResult": None,
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    assert db_manager.farm_get("100")["state"] == "IDLE"


def test_full_clean_sweep_fleet_target_still_attacks(monkeypatch, tmp_path):
    """Positive guard: a FLEET target whose FULL sweep is clean — garrison success=True with no
    troops AND a completed movements report showing no returning fleet — IS raided directly.
    The guard blocks only incomplete sweeps, never a confirmed-clean one."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Target 3", "islandX": 41, "islandY": 43,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000, "is_fleet_target": 1,
                                   "enemy_return_at": 0})
    missions = [{
        "state": "DONE", "targetCityId": "100", "needMovements": True,
        "result": {"resources": {"wood": 4000000, "wine": 1500000}, "reportedAt": 2000},
        "garrisonResult": {"success": True, "troops": {}},    # clean harbour
        "movementsResult": {"enemyReturnAt": None},           # movements ran → no fleet returning
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]
    assert db_manager.farm_get("100")["state"] == "ATTACKING"


def test_farm_army_loadout_caps_to_available(monkeypatch, tmp_path):
    """With a configured loadout, send min(loadout, available) per unit — not all troops."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000})
    missions = [{"state": "DONE", "targetCityId": "100",
                 "result": {"resources": {"wood": 90000}, "reportedAt": 2000},
                 "garrisonResult": {"troops": {}}}]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    # loadout asks 50 hoplites (city has 200) and 5 of a unit it doesn't have
    monkeypatch.setattr(fm, "get_farm_army", lambda: {"s303": 50, "s999": 5})

    fm.process_farm_targets(session=object(), in_active_hours=True)

    army_items = [it for q, it in added if q == "attack" and it["missionType"] == "army"]
    assert len(army_items) == 1
    units = army_items[0]["units"]
    assert units == {"s303": 50}     # capped to loadout; missing unit dropped


def test_spying_low_loot_reschedules(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "minLoot": 100000})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000})
    missions = [{"state": "DONE", "targetCityId": "100",
                 "result": {"resources": {"wood": 5000}, "reportedAt": 2000},
                 "garrisonResult": {"troops": {}}}]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert added == []                                   # no attack
    assert db_manager.farm_get("100")["state"] == "IDLE"  # back to idle


def test_spying_stuck_head_released(monkeypatch, tmp_path):
    """P7.2: a SPYING head with no report, no failure and no in-flight mission (dispatch
    silently never took) is released to IDLE past the grace window — so the queue advances
    instead of blocking on it for the full 6h timeout."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "minLoot": 50000})
    # dispatched well past the stuck grace, and no missions at all for the target
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": now - fm._SPY_STUCK_GRACE - 60})
    added = _common_patches(monkeypatch, tmp_path, missions=[])

    fm.process_farm_targets(session=object(), in_active_hours=True)
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE"                 # head released
    assert t["next_run_at"] > now              # scheduled for a short retry
    assert added == []                          # no attack


def test_spying_live_mission_not_released(monkeypatch, tmp_path):
    """An in-flight spy (a live, non-terminal mission) must keep the head in SPYING even
    past the grace window — the stuck-release only fires when the mission is truly gone."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "minLoot": 50000})
    disp = now - fm._SPY_STUCK_GRACE - 60
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": disp})
    missions = [{"state": "TRAVELING", "targetCityId": "100", "dispatchedAt": disp}]
    _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["state"] == "SPYING"   # still waiting, not released


def test_next_farm_eta_schedules_spying_backstop(monkeypatch, tmp_path):
    """P7.2: next_farm_eta must return a wake for a SPYING head (grace deadline) instead of
    None, so smart_sleep re-evaluates a possibly-stuck head at a bounded time."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "minLoot": 50000})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": now})
    eta = fm.next_farm_eta()
    assert eta is not None
    assert eta == now + fm._SPY_STUCK_GRACE     # grace deadline while still within grace


def test_spying_live_mission_not_aborted_before_backstop(monkeypatch, tmp_path):
    """P7.1: a still-live/executing mission past the OLD 6h wall-clock (e.g. after downtime)
    must NOT be aborted — that used to orphan the in-flight report (the Polis case). It stays
    SPYING and waits for the espionage machine to finish it."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "minLoot": 50000})
    disp = now - 7 * 3600                                   # 7h: past old 6h, under 13h backstop
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": disp})
    missions = [{"state": "EXECUTING_WAREHOUSE", "targetCityId": "100", "dispatchedAt": disp}]
    _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["state"] == "SPYING"   # not aborted — report preserved


def test_spying_live_mission_released_by_backstop(monkeypatch, tmp_path):
    """P7.1: the 13h last-resort backstop still frees a head if a mission stays 'live' beyond
    the espionage machine's own 12h termination, so the queue can never freeze permanently."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "minLoot": 50000})
    disp = now - 14 * 3600                                  # 14h: past the 13h backstop
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": disp})
    missions = [{"state": "TRAVELING", "targetCityId": "100", "dispatchedAt": disp}]
    _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["state"] == "IDLE"     # backstop released the head


def test_attacking_returns_to_idle_after_return(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "intervalHours": 8})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": 1})  # already returned
    _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE"
    assert t["next_run_at"] > int(time.time())


def test_attacking_unblocks_when_troops_home_despite_estimate(monkeypatch, tmp_path):
    """An overshooting attack_return_at must not block the queue: with no movement in flight to
    the target and grace passed, the troops are home → transition out of ATTACKING."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "respyEvery": 3})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now + 9000,
                                   "last_attack_at": now - 1800, "raids_since_spy": 1,
                                   "last_enemy_ships": 0})
    _common_patches(monkeypatch, tmp_path)   # MOVEMENTS_PATH isolated → no raid in flight

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["state"] != "ATTACKING"   # unblocked


def test_attacking_waits_while_raid_in_flight(monkeypatch, tmp_path):
    """If a movement to the target is still in flight, keep waiting (don't false-unblock)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "respyEvery": 3})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now + 9000,
                                   "last_attack_at": now - 1800, "raids_since_spy": 1})
    _common_patches(monkeypatch, tmp_path)
    with open(tmp_path / "movements.json", "w") as f:
        json.dump([{"isOwn": True, "direction": "->", "destination": "Alvo", "origin": "Home"}], f)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["state"] == "ATTACKING"   # still out → keep waiting


def test_spying_success_sets_respy_baseline(monkeypatch, tmp_path):
    """A spy-based attack records the intel the following direct raids run on."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000})
    missions = [{"state": "DONE", "targetCityId": "100",
                 "result": {"resources": {"wood": 80000}, "reportedAt": 2000},
                 "garrisonResult": {"troops": {}}}]
    _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING"
    assert t["last_enemy_ships"] == 0
    assert t["last_transporters"] >= 1


def test_fleet_target_respies_not_direct(monkeypatch, tmp_path):
    """A fleet target (is_fleet_target=1, e.g. The Rock) NEVER direct-attacks: even when due,
    it re-spies first so troops are never sent into a fleet that flew off and returned."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "The Rock", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "next_action": "attack",
                                   "last_loot": 70000, "last_enemy_ships": 0, "raids_since_spy": 1,
                                   "last_spy_at": int(time.time()), "swept_at": 1, "is_fleet_target": 1})
    added = _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]   # re-spied, did NOT attack directly
    spy = added[0][1]
    assert spy["needGarrison"] is True                 # fleet target → full scout
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_first_contact_always_full_scout(monkeypatch, tmp_path):
    """A never-scouted target (last_spy_at=0) does a FULL scout — never a blind direct raid,
    never warehouse-only — so the first contact always learns the fleet/garrison state."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Novo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("100", {"next_run_at": 0, "last_loot": 70000})  # loot but never spied
    added = _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]
    assert added[0][1]["needGarrison"] is True
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_safe_target_attacks_directly(monkeypatch, tmp_path):
    """A safe target (is_fleet_target=0, already swept) raids directly without spending a scout."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]            # direct raid, no scout
    assert added[0][1]["missionType"] == "army"
    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING"
    assert t["total_raids"] == 1


def test_safe_target_ignores_raid_count_cadence(monkeypatch, tmp_path):
    """The raid-count re-spy cadence was removed for safe targets: even with raids_since_spy well
    past respy_every, an inactive no-fleet target raids DIRECTLY (no scout). An inactive owner
    never regenerates loot nor grows a fleet, and a reactivation is caught by the pre-attack live
    inactivity check — so there is nothing to re-scout between raids."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 9, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]            # direct raid despite cadence "due"
    assert added[0][1]["missionType"] == "army"
    assert db_manager.farm_get("100")["state"] == "ATTACKING"


def test_stale_scout_rescouts_before_direct_raid(monkeypatch, tmp_path):
    """P11.7 freshness guard: a safe target whose last scout is older than the freshness window
    (e.g. after a long bot downtime) re-scouts ONCE before the next direct raid, instead of
    risking a whole wave on a warehouse a co-plunderer may have emptied while we were offline."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Velho", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1,
                                   "last_spy_at": now - 30 * 3600, "swept_at": 1,   # 30h old > 24h default
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]      # re-spied, did NOT attack on stale intel
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_freshness_guard_disabled_attacks_directly(monkeypatch, tmp_path):
    """spyFreshnessHours=0 turns the P11.7 guard off: even a very old scout raids directly."""
    _setup_db(tmp_path)
    now = int(time.time())
    with open(tmp_path / "farm_settings.json", "w") as f:
        json.dump({"spyFreshnessHours": 0}, f)
    monkeypatch.setattr(fm, "FARM_SETTINGS_PATH", str(tmp_path / "farm_settings.json"))
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Velho", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1,
                                   "last_spy_at": now - 300 * 3600, "swept_at": 1,  # ancient, but guard is off
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]            # guard off → direct raid
    assert db_manager.farm_get("100")["state"] == "ATTACKING"


def test_spy_stale_predicate():
    """Unit coverage for _spy_stale: fresh → False, old → True, loop mode exempt, 0 → never."""
    now = int(time.time())
    fresh = {"last_spy_at": now - 60}
    old   = {"last_spy_at": now - 30 * 3600}
    assert fm._spy_stale(fresh, now) is False
    assert fm._spy_stale(old, now) is True
    assert fm._spy_stale(dict(old, mode="loop"), now) is False   # loop exempt
    assert fm._spy_stale({"last_spy_at": 0}, now) is False        # never scouted → not "stale"


def test_uncertain_inactivity_forces_full_scout(monkeypatch, tmp_path):
    """P5.5: if inactivity can't be confirmed (stale scan + island fetch failed → None),
    escalate to a full garrison scout instead of a blind warehouse-only re-scout."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 3, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: None)   # can't tell

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]
    assert added[0][1]["needGarrison"] is True       # escalated to full scout, not warehouse-only
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_drained_by_real_return_respies_not_direct(monkeypatch, tmp_path):
    """A safe target whose troops came back with < min_loot is re-spied to confirm drainage,
    not direct-attacked on the stale scouted last_loot (the 5k-return / 268k-last_loot bug)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Pais da Grama", "islandX": 40,
                         "islandY": 50, "islandId": "7", "minLoot": 50000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 268638,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0, "last_attack_at": now - 100})
    db_manager.log_loot({"ts": now - 10, "fromCity": "Pais da Grama", "fromPlayer": "Pacheco III",
                         "toCity": "Homeport", "resources": [3000, 2101, 0, 0, 0], "returnKey": "k1"})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]      # re-spied, did NOT attack directly
    assert added[0][1]["needGarrison"] is False           # between cadence scouts → warehouse-only
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_healthy_real_return_still_direct_attacks(monkeypatch, tmp_path):
    """A real return still above min_loot keeps the fast direct-attack path (no needless scout)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Pais da Grama", "islandX": 40,
                         "islandY": 50, "islandId": "7", "minLoot": 50000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 268638,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0, "last_attack_at": now - 100})
    db_manager.log_loot({"ts": now - 10, "fromCity": "Pais da Grama", "fromPlayer": "Pacheco III",
                         "toCity": "Homeport", "resources": [100000, 0, 0, 0, 0], "returnKey": "k1"})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]            # still direct — target still rich
    assert db_manager.farm_get("100")["state"] == "ATTACKING"


def test_no_free_troops_reschedules_not_doomed_attack(monkeypatch, tmp_path):
    """Origin with no free troops (still returning / cache lagging) → reschedule a short retry,
    not a doomed dispatch the server rejects with 'no units selected'."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40,
                         "islandY": 50, "islandId": "7", "minLoot": 50000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 200000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0, "last_attack_at": now - 100})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    with open(tmp_path / "mil.json", "w") as f:        # origin has no troops available now
        json.dump({"byCityName": {"Home": {"troops": {}, "fleet": {}}}}, f)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                  # neither attack nor scout enqueued
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_run_at"] > now   # rescheduled for a retry


def test_early_respy_full_garrison_for_fleet_target(monkeypatch, tmp_path):
    """The pipelined re-scout fired while troops return now only applies to FLEET targets (the
    one re-spy trigger that survives for a confirmed-inactive target). It takes the full garrison
    so the flee-and-return fleet is caught before the next raid. Safe targets never early-respy."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    now = int(time.time())
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now + 60,
                                   "respy_launched_at": 0, "raids_since_spy": 3, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "last_enemy_ships": 0, "is_fleet_target": 1})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]
    assert added[0][1]["needGarrison"] is True
    assert db_manager.farm_get("100")["respy_launched_at"] > 0


def test_direct_raid_blocked_when_owner_active(monkeypatch, tmp_path):
    """Live inactivity check runs immediately before EVERY direct raid: owner active again →
    target disabled + alert, no attack goes out even though all raid gates were green."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: False)
    alerted = []
    import telegram_notifier as tg
    monkeypatch.setattr(tg, "notify_farm_active", lambda *a, **k: alerted.append(a), raising=False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    assert db_manager.farm_get("100")["enabled"] is False
    assert len(alerted) == 1


def test_direct_raid_unconfirmed_escalates_to_scout(monkeypatch, tmp_path):
    """If the live check can't tell (island fetch + scan both failed → None), the direct raid
    is NOT sent blind — the round escalates to a full garrison scout instead."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: None)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]      # scout instead of blind attack
    assert added[0][1]["needGarrison"] is True
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_first_contact_checks_inactivity_too(monkeypatch, tmp_path):
    """The live inactivity check now also gates FIRST-contact scouts: an owner who is active
    at the coordinates disables the target before a single spy is spent."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Novo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_spy_at": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                    # no spy wasted on an active player
    assert db_manager.farm_get("100")["enabled"] is False


def test_report_attack_blocked_when_owner_active(monkeypatch, tmp_path):
    """Even with a fresh good report in hand, the launch is re-gated by the live check:
    owner active again → disable, no attack."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 50000, "marble": 40000}, "reportedAt": 2000},
        "garrisonResult": {"troops": {}},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    assert db_manager.farm_get("100")["enabled"] is False


def test_reactivated_target_is_disabled(monkeypatch, tmp_path):
    """If the inactivity re-check finds the owner active again, the target is disabled (no raid,
    no scout) and an alert fires — a safe target can only turn unsafe by reactivating."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 3, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: False)
    alerted = []
    import telegram_notifier as tg
    monkeypatch.setattr(tg, "notify_farm_active", lambda *a, **k: alerted.append(a), raising=False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                    # no scout, no attack
    assert db_manager.farm_get("100")["enabled"] is False
    assert len(alerted) == 1


def test_return_next_action_spy_only_for_fleet_not_cadence(monkeypatch, tmp_path):
    """After a return, a safe target's next_action is always 'attack' (the raid-count cadence was
    removed — it bombs until drained). Only a fleet target forces next_action 'spy'."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "respyEvery": 3})
    _common_patches(monkeypatch, tmp_path)

    # safe target, cadence "due" (rss=3) → still 'attack', no longer a scout round
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": 1,
                                   "raids_since_spy": 3, "last_enemy_ships": 0, "is_fleet_target": 0})
    fm.process_farm_targets(session=object(), in_active_hours=True)
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "attack"
    assert t["next_run_at"] > int(time.time())

    # fleet target → next_action 'spy' (must re-scout the flee-and-return port)
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": 1,
                                   "raids_since_spy": 1, "last_enemy_ships": 0, "is_fleet_target": 1})
    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["next_action"] == "spy"


def test_has_due_farm(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo"})
    import espionage_manager as em
    monkeypatch.setattr(em, "_load_missions", lambda: {"missions": []})

    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": int(time.time()) + 9999})
    assert fm.has_due_farm() is False
    db_manager.farm_update("100", {"next_run_at": 0})
    assert fm.has_due_farm() is True
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": int(time.time()) + 9999})
    assert fm.has_due_farm() is False


def test_cleanup_ghost_targets_prunes_only_dead_rows(monkeypatch, tmp_path):
    """A disabled farm row whose city vanished from a COVERED island of the world scan, and whose
    last activity predates the 60-day ignore window, is pruned. Enabled rows, rows still listed in
    the scan, rows on un-scanned islands, and freshly-drained rows are all kept."""
    _setup_db(tmp_path)
    monkeypatch.setattr(fm, "LOGS_DIR", str(tmp_path))
    fm._last_ghost_cleanup = 0
    now = int(time.time())
    old, fresh = now - 70 * 86400, now - 5 * 86400

    def add(cid, island, enabled, last_attack):
        db_manager.farm_add({"targetCityId": cid, "targetCityName": "C" + cid, "islandId": island,
                             "islandX": 40, "islandY": 50, "minLoot": 30000})
        db_manager.farm_update(cid, {"enabled": 1 if enabled else 0, "last_attack_at": last_attack})

    add("1", "7", False, old)     # gone from scan, island covered, old → REMOVE
    add("2", "7", False, old)     # still listed in scan players → KEEP
    add("3", "9", False, old)     # island NOT covered by the scan → KEEP
    add("4", "7", True,  old)     # enabled (active farm) → KEEP
    add("5", "7", False, fresh)   # drained recently (inside the window) → KEEP

    with open(tmp_path / "world_scan.json", "w") as f:
        json.dump({"islands": [{"islandId": "7"}], "players": [{"cityId": "2"}]}, f)

    fm.cleanup_ghost_targets()

    remaining = {t["target_city_id"] for t in db_manager.farm_list()}
    assert remaining == {"2", "3", "4", "5"}   # only the dead row (1) removed


def test_cleanup_ghost_targets_skips_when_scan_has_no_islands(monkeypatch, tmp_path):
    """No island coverage (empty/partial scan) → never judge anything 'gone', keep every row."""
    _setup_db(tmp_path)
    monkeypatch.setattr(fm, "LOGS_DIR", str(tmp_path))
    fm._last_ghost_cleanup = 0
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "C1", "islandId": "7",
                         "islandX": 40, "islandY": 50, "minLoot": 30000})
    db_manager.farm_update("1", {"enabled": 0, "last_attack_at": int(time.time()) - 70 * 86400})
    with open(tmp_path / "world_scan.json", "w") as f:
        json.dump({"islands": [], "players": []}, f)

    fm.cleanup_ghost_targets()

    assert {t["target_city_id"] for t in db_manager.farm_list()} == {"1"}


def test_reexecute_stationed_spy_resets_done(monkeypatch, tmp_path):
    import espionage_manager as em
    monkeypatch.setattr(em, "SPY_MISSIONS_PATH", str(tmp_path / "m.json"))
    em._save_missions({"missions": [{
        "targetCityId": "100", "originCityId": "1", "safehousePosition": 3, "state": "DONE",
        "result": {"resources": {"wood": 1}}, "garrisonResult": {"troops": {}}, "targetCityName": "Alvo",
    }]})
    assert em.reexecute_stationed_spy("100", fast=True) is True
    m = em._load_missions()["missions"][0]
    assert m["state"] == "WAITING_AT_CITY" and m["fast"] is True and m["result"] is None


def test_reexecute_stationed_spy_skips_synthetic(monkeypatch, tmp_path):
    import espionage_manager as em
    monkeypatch.setattr(em, "SPY_MISSIONS_PATH", str(tmp_path / "m.json"))
    em._save_missions({"missions": [{"targetCityId": "100", "originCityId": None, "state": "DONE"}]})
    assert em.reexecute_stationed_spy("100") is False   # imported report → no real spy


def test_reexecute_stationed_spy_active_no_dispatch(monkeypatch, tmp_path):
    import espionage_manager as em
    monkeypatch.setattr(em, "SPY_MISSIONS_PATH", str(tmp_path / "m.json"))
    em._save_missions({"missions": [{"targetCityId": "100", "originCityId": "1",
                                     "safehousePosition": 3, "state": "WAITING_FOR_GARRISON"}]})
    assert em.reexecute_stationed_spy("100") is True    # mid-mission → caller waits, no dispatch


def test_farm_reuses_stationed_spy_instead_of_dispatch(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40,
                         "islandY": 50, "islandId": "7"})
    db_manager.farm_update("100", {"next_run_at": 0, "next_action": "spy"})
    stationed = [{"targetCityId": "100", "originCityId": "1", "safehousePosition": 3,
                  "state": "DONE", "targetCityName": "Alvo"}]
    added = _common_patches(monkeypatch, tmp_path, missions=stationed)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == []   # no spy_dispatch — reused the stationed spy
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_no_ships_schedules_for_real_return(monkeypatch, tmp_path):
    """A ready report with 0 free ships schedules the next attempt for the fleet's real
    return (from movements), not a blind random delay (SPYING-eval path)."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Δ The Rock Δ",
                         "targetPlayer": "Cap Almighty", "islandX": 40, "islandY": 50, "islandId": "7"})
    now = int(time.time())
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": now - 60})
    report = [{"state": "DONE", "targetCityId": "100", "targetCityName": "Δ The Rock Δ",
               "result": {"resources": {"wood": 80000}}, "garrisonResult": {"troops": {}},
               "executedAt": now}]
    added = _common_patches(monkeypatch, tmp_path, missions=report)
    monkeypatch.setattr(fm, "_free_ships", lambda s: 0)               # ships out
    import empire_collector as ec
    monkeypatch.setattr(ec, "refresh_movements", lambda *a, **k: None)  # no real HTTP
    arrival = now + 3600
    with open(tmp_path / "movements.json", "w") as f:
        json.dump([{"isOwn": True, "direction": "<-", "arrivalTime": arrival,
                    "origin": "Homeport (PlayerOne)",
                    "destination": "Δ The Rock Δ (Cap Almighty)"}], f)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == []     # no attack enqueued (no ships)
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE"
    # scheduled around the real arrival (+ up to 90s buffer), not a 5-15min guess
    assert arrival <= t["next_run_at"] <= arrival + 120


def test_paused_does_nothing(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo"})
    db_manager.farm_update("100", {"next_run_at": 0})
    added = _common_patches(monkeypatch, tmp_path)
    import empire_utils
    monkeypatch.setattr(empire_utils, "is_paused", lambda: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert added == []
    assert db_manager.farm_get("100")["state"] == "IDLE"


def test_bounced_return_forces_garrison_respy(monkeypatch, tmp_path):
    """Troops home with NO registered loot → suspected naval bounce (a warship docked since
    the last scout) → full garrison re-scout, not another blind 6h raid (Vinhedo B case)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Vinhedo B"})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now - 10,
                                   "last_attack_at": now - 7200, "raids_since_spy": 1,
                                   "last_enemy_ships": 0, "is_fleet_target": 0})
    # The raid really left port (a successful dispatch is on record) but brought nothing home.
    db_manager.log_attack({"ts": now - 7100, "originCity": "Home", "targetCity": "Vinhedo B",
                           "targetPlayer": "J", "islandX": 40, "islandY": 50, "missionType": "army",
                           "source": "auto", "units": {"s303": 10}, "transporters": 20, "success": True})
    db_manager.farm_update("100", {"swept_at": now - 9000})
    # …and the movements collector SAW it come home with an empty hold.
    db_manager.log_loot({"ts": now - 20, "fromCity": "Vinhedo B", "fromCityId": "100",
                         "fromPlayer": "J", "resources": [0, 0, 0, 0, 0], "returnKey": "empty1"})
    _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "spy"
    assert t["is_fleet_target"]              # next scout reads the port (full garrison)


def test_unseen_return_forces_a_full_sweep_without_branding_the_target(monkeypatch, tmp_path):
    """P13.3: the raid left (dispatch on record) but NO return was recorded at all — neither
    loot nor an empty hold. That is missing data (movements were not refreshed while it sailed
    home), not evidence of a fleet: the target must not become a fleet target, but the next
    raid needs a fresh full sweep first."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Vinhedo B"})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now - 10,
                                   "last_attack_at": now - 7200, "raids_since_spy": 1,
                                   "last_enemy_ships": 0, "is_fleet_target": 0,
                                   "swept_at": now - 9000})
    db_manager.log_attack({"ts": now - 7100, "originCity": "Home", "targetCity": "Vinhedo B",
                           "targetCityId": "100", "missionType": "army", "source": "auto",
                           "units": {"s303": 10}, "transporters": 20, "success": True})
    _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "spy"
    assert not t["is_fleet_target"]          # not branded on missing data
    assert t["swept_at"] == 0                # …but must be swept again before any raid


def test_wave_still_in_the_attack_queue_is_not_declared_over(monkeypatch, tmp_path):
    """P13.3: the attack manager is deferring the army wave (no free ships). The farm used to
    see "no movement after 5 minutes", call the raid over and queue a SECOND one."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo"})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now - 10,
                                   "last_attack_at": now - 1800, "last_troop_journey": 1200,
                                   "total_raids": 3})
    db_manager.queue_add("attack", {"targetCityId": "100", "missionType": "army",
                                    "dispatchAfter": now + 600, "deferrals": 2})
    _common_patches(monkeypatch, tmp_path)     # (patches queue_add → seed the queue first)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING" and t["total_raids"] == 3
    assert t["attack_return_at"] >= now + 600 + 2400       # leaves at +600, 2×1200 round trip
    assert len(db_manager.queue_items("attack")) == 1      # nothing queued on top
    assert not fm.has_due_farm()                           # and the scheduler is not spinning


def test_stale_movements_do_not_decide_the_outcome(monkeypatch, tmp_path):
    """The movements read failed (old file kept). With no loot row the farm must look again
    shortly instead of concluding anything from a file that may predate the raid."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo"})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now - 10,
                                   "last_attack_at": now - 3600, "swept_at": now - 9000})
    db_manager.log_attack({"ts": now - 3500, "targetCity": "Alvo", "targetCityId": "100",
                           "missionType": "army", "success": True})
    _common_patches(monkeypatch, tmp_path)
    old = now - 3600
    os.utime(tmp_path / "movements.json", (old, old))

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING" and t["attack_return_at"] > now
    assert t["swept_at"] == now - 9000 and not t["is_fleet_target"]


def test_raid_that_never_left_is_not_a_bounce(monkeypatch, tmp_path):
    """Castle 07/11: the farm marked the target ATTACKING, but the attack manager deferred the raid
    for lack of ships and finally dropped it, so no dispatch was ever logged. Troops 'back with
    no loot' there is NOT a naval bounce — the target must keep its classification, the phantom
    raid must be un-counted, and the attack is simply retried (no forced full re-scout)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Castle-VII"})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now - 10,
                                   "last_attack_at": now - 3600, "raids_since_spy": 2,
                                   "total_raids": 3, "last_enemy_ships": 0, "is_fleet_target": 0,
                                   "last_spy_at": now - 7200})
    _common_patches(monkeypatch, tmp_path)    # no attack_log row, no loot_log row

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "attack"
    assert not t["is_fleet_target"]                       # NOT reclassified as a fleet target
    assert t["total_raids"] == 2                           # phantom raid un-counted


def test_dispatch_logged_for_another_target_does_not_count(monkeypatch, tmp_path):
    """A successful dispatch to a DIFFERENT city (or older than this raid) is not proof that this
    target's raid left."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Castle-VII"})
    t = {"target_city_name": "Castle-VII", "last_attack_at": now - 3600}
    db_manager.log_attack({"ts": now - 3000, "targetCity": "Castle-V", "targetPlayer": "RxDxR",
                           "success": True})                       # other target
    db_manager.log_attack({"ts": now - 9000, "targetCity": "Castle-VII", "targetPlayer": "RxDxR",
                           "success": True})                       # same target, but a past raid
    db_manager.log_attack({"ts": now - 3000, "targetCity": "Castle-VII", "targetPlayer": "RxDxR",
                           "success": False})                      # failed dispatch
    assert fm._attack_was_sent(t) is False
    db_manager.log_attack({"ts": now - 3500, "targetCity": "Castle-VII", "targetPlayer": "RxDxR",
                           "success": True})                       # this raid, really sent
    assert fm._attack_was_sent(t) is True


def test_direct_raid_deferred_when_ships_below_floor(monkeypatch, tmp_path):
    """Castle 07/11: a safe/loop target was raided directly with 4 ships free, so the attack
    manager deferred it 13 times and dropped it. With fewer usable ships than the floor, the farm
    must not queue a raid at all — it keeps the intel and waits for the fleet to return."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": now, "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_free_ships", lambda s: 4)            # fleet still out
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added if q == "attack"] == []            # nothing enqueued
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "attack"   # keeps its intel, retries
    assert t["next_run_at"] > now
    assert t["total_raids"] == 0                                    # no phantom raid counted


def test_wine_reserve_counts_against_the_ship_floor(monkeypatch, tmp_path):
    """The floor is on USABLE ships: 54 free minus a 5-ship wine reserve is 49 < 50 → defer."""
    import transport_manager as tm
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Seguro", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": now, "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(tm, "wine_ship_reserve", lambda: 5, raising=False)
    monkeypatch.setattr(fm, "_free_ships", lambda s: 54)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert [q for q, _ in added if q == "attack"] == []

    monkeypatch.setattr(fm, "_free_ships", lambda s: 55)           # exactly at the floor → launches
    db_manager.farm_update("100", {"next_run_at": 0, "state": "IDLE"})
    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert [q for q, _ in added if q == "attack"] == ["attack"]


def test_return_with_loot_relaunches_attack(monkeypatch, tmp_path):
    """A raid that actually brought loot home keeps the normal cadence (no bounce path)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Vinhedo B", "respyEvery": 3})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now - 10,
                                   "last_attack_at": now - 7200, "raids_since_spy": 1,
                                   "last_enemy_ships": 0, "is_fleet_target": 0})
    db_manager.log_loot({"ts": now - 60, "fromCity": "Vinhedo B", "fromPlayer": "J",
                         "toCity": "Home", "resources": [100000, 50000, 0, 0, 0],
                         "returnKey": "r1"})
    _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "attack"
    assert not t["is_fleet_target"]


def test_weak_combat_fleet_engaged_with_blockade(monkeypatch, tmp_path):
    """Combat ships within max_enemy_ships are ENGAGED — blockade wave first, troops delayed
    by a sea-battle margin — never ignored: unescorted transports lose any sea fight."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Vinhedo B", "islandX": 40,
                         "islandY": 50, "islandId": "7", "minLoot": 50000, "maxEnemyShips": 3})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000})
    missions = [{"state": "DONE", "targetCityId": "100",
                 "result": {"resources": {"wood": 288962}, "reportedAt": 2000},
                 "garrisonResult": {"troops": {"Cozinheiro": 10, "Médico": 10, "Trirreme": 2}}}]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    with open(tmp_path / "mil.json", "w") as f:
        json.dump({"byCityName": {"Home": {
            "troops": {"s303": {"name": "Hoplite", "amount": 200}},
            "fleet":  {"s216": {"name": "Aríete a vapor", "amount": 12}}}}}, f)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    fleet_items = [it for q, it in added if q == "attack" and it["missionType"] == "fleet"]
    army_items  = [it for q, it in added if q == "attack" and it["missionType"] == "army"]
    assert len(fleet_items) == 1 and len(army_items) == 1
    # troops launch late enough to land only after the blockade FOUGHT the combat ships
    assert (army_items[0]["dispatchAfter"] - fleet_items[0]["dispatchAfter"]
            >= fm._SEA_BATTLE_MARGIN_SECS)
    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING" and t["is_fleet_target"]


def test_vacation_target_skipped_not_attacked(monkeypatch, tmp_path):
    """A vacation-mode owner can't be attacked (game refuses): the raid is skipped, the
    target stays enabled but is pushed ~24h ahead so the queue advances."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Férias", "islandX": 40,
                         "islandY": 50, "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 70000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: "vacation")

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                    # no attack, no scout
    t = db_manager.farm_get("100")
    assert t["enabled"] is True                           # NOT disabled — vacation ends
    assert t["next_run_at"] >= now + 23 * 3600            # pushed ~24h


def test_queue_head_prefers_due_targets():
    """A rich target rescheduled into the future (vacation skip) must not block a due one."""
    future = int(time.time()) + 3600
    rich_skipped = {"target_city_id": "1", "state": "IDLE", "last_loot": 999999,
                    "last_troop_journey": 2000, "next_run_at": future}
    poor_due     = {"target_city_id": "2", "state": "IDLE", "last_loot": 50000,
                    "last_troop_journey": 2000, "next_run_at": 0}
    assert fm._queue_head([rich_skipped, poor_due])["target_city_id"] == "2"
    # nothing due → best score again (ETA scheduling picks the soonest wake)
    poor_due["next_run_at"] = future + 100
    assert fm._queue_head([rich_skipped, poor_due])["target_city_id"] == "1"


def test_attack_queue_vacation_fails_fast(monkeypatch, tmp_path):
    """The game's 'está de férias' rejection removes the item on the FIRST failure (no
    3-retry loop) and pushes the matching farm target 24h ahead."""
    import attack_manager as am
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "38319", "targetCityName": "Java", "islandX": 40,
                         "islandY": 50, "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("38319", {"state": "ATTACKING", "next_run_at": 0})
    item = {"id": "i1", "targetCityId": "38319", "targetPlayerName": "K", "dispatchAfter": 0}
    removed = []
    monkeypatch.setattr(am, "_attack_queue_items", lambda: [item])
    def _rejected_for_vacation(s, it):
        # the real sender stores the game's rejection text while handling the response
        am._last_feedback_text = "O jogador neste momento está de férias"
        return False
    monkeypatch.setattr(am, "_dispatch_attack", _rejected_for_vacation)
    monkeypatch.setattr(am, "_log_attack_attempt", lambda *a, **k: None)
    monkeypatch.setattr(db_manager, "queue_remove", lambda q, ids: removed.extend(ids))
    monkeypatch.setattr(db_manager, "queue_add", lambda q, it: (_ for _ in ()).throw(
        AssertionError("não devia reagendar — férias é falha definitiva")))
    import empire_utils
    monkeypatch.setattr(empire_utils, "is_paused", lambda: False)

    am.process_attack_queue(session=object(), in_active_hours=True)

    assert removed == ["i1"]                              # removed on 1st failure
    t = db_manager.farm_get("38319")
    assert t["state"] == "IDLE" and t["next_run_at"] >= now + 23 * 3600


def test_drained_by_estimate_respies_even_if_last_return_healthy(monkeypatch, tmp_path):
    """F1 cumulative path: the last raid still returned >= min_loot, but we've already taken
    most of the scouted warehouse, so the ESTIMATE is below the bar → re-spy, not one more
    wasteful raid (this is what the last-return-only check missed)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Pais da Grama", "islandX": 40,
                         "islandY": 50, "islandId": "7", "minLoot": 50000, "respyEvery": 5})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 268000,
                                   "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": now - 60, "swept_at": 1,
                                   "is_fleet_target": 0, "last_attack_at": now - 100})
    # four healthy returns since the scout summing to 260k → est = 8k (< 50k); newest is 60k (healthy)
    for i, amt in enumerate([70000, 70000, 60000, 60000]):
        db_manager.log_loot({"ts": now - 40 + i, "fromCity": "Pais da Grama", "fromPlayer": "P",
                             "toCity": "Homeport", "resources": [amt, 0, 0, 0, 0], "returnKey": "k%d" % i})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]      # re-spied, did NOT attack directly
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_fleet_target_rejected_garrison_rescouts_not_attacks(monkeypatch, tmp_path):
    """A fleet target whose garrison scout came back REJECTED carries no fleet intel, so the
    farm must re-scout instead of raiding on the guess — troops would bounce off the local
    fleet (Lançassolar 29/10). scout_fail_count bumps; nothing is queued."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 90000}, "reportedAt": 2000},
        "garrisonResult": {"error": "executeMission garrison rejeitado"},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                    # nothing attacked
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "spy"
    assert t["scout_fail_count"] == 1


def test_fleet_target_skips_round_after_max_scout_fails(monkeypatch, tmp_path):
    """Once the garrison scout has failed _MAX_SCOUT_FAILS times, skip the round (long
    backoff) and reset the counter rather than looping forever."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0, "intervalHours": 8})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1,
                                   "scout_fail_count": fm._MAX_SCOUT_FAILS - 1})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 90000}, "reportedAt": 2000},
        "garrisonResult": {"error": "rejeitado"},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "spy"
    assert t["scout_fail_count"] == 0                     # reset after the skip
    assert t["next_run_at"] > int(time.time()) + 3600     # long backoff (interval), not minutes


def test_fleet_target_clean_garrison_clears_scout_fails(monkeypatch, tmp_path):
    """A garrison scout that actually returns troops data (even empty) is trusted: the attack
    proceeds and any scout-failure streak is cleared."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1, "scout_fail_count": 2})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 90000}, "reportedAt": 2000},
        "garrisonResult": {"troops": {}},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]
    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING" and t["scout_fail_count"] == 0


def test_failed_scout_counts_toward_cap_and_retries_soon(monkeypatch, tmp_path):
    """A target whose spy mission FAILED (parked spies rejected / detected) retries soon but
    now counts the failure, so it cannot loop on the queue head forever (Jardim De Cima 30/10)."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "intervalHours": 8})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1})
    missions = [{"state": "FAILED", "targetCityId": "100", "dispatchedAt": 1000,
                 "error": "executeMission rejeitado"}]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "spy"
    assert t["scout_fail_count"] == 1
    assert t["force_fresh_spy"] == 0                      # not yet at the cap
    assert t["next_run_at"] < int(time.time()) + 3600     # short retry (minutes)


def test_failed_scout_at_cap_backs_off_and_forces_fresh(monkeypatch, tmp_path):
    """Once the spy has failed _MAX_SCOUT_FAILS times in a row, back off a full interval (the
    queue head advances to other targets) and flag a FRESH dispatch next time instead of
    re-arming the dead parked spies — the loop that starved Valíria/Braavos is broken."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "intervalHours": 8})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1,
                                   "scout_fail_count": fm._MAX_SCOUT_FAILS - 1})
    missions = [{"state": "FAILED", "targetCityId": "100", "dispatchedAt": 1000,
                 "error": "executeMission rejeitado"}]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "spy"
    assert t["scout_fail_count"] == 0                     # reset after the skip
    assert t["force_fresh_spy"] == 1                      # fresh spies next round
    assert t["next_run_at"] > int(time.time()) + 3600     # full interval, not minutes


def _clean_failed_mission():
    return [{"state": "FAILED", "targetCityId": "100", "dispatchedAt": 1000,
             "error": "Missão falhada no jogo — 0/1 agentes perdidos, espião continua estacionado",
             "result": {"failed": True, "lostAgents": 0, "sentAgents": 1}}]


def test_clean_failure_waits_for_the_risk_to_decay(monkeypatch, tmp_path):
    """P13.63: a mission that failed with every agent still parked is not re-run minutes later
    (same raised discovery risk) — the wait is longer and grows with each failure."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "intervalHours": 3})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1, "scout_fail_count": 1})
    added = _common_patches(monkeypatch, tmp_path, missions=_clean_failed_mission())

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["scout_fail_count"] == 2 and t["force_fresh_spy"] == 0
    lo, hi = fm._CLEAN_FAIL_RETRY_RANGE
    wait = t["next_run_at"] - int(time.time())
    assert lo * 60 * 2 - 5 <= wait <= hi * 60 * 2 + 5


def test_skipped_scout_rounds_back_off_exponentially(monkeypatch, tmp_path):
    """P13.63: every consecutive round skipped for failed scouts doubles the wait (capped),
    instead of three more attempts every interval forever (Target 3)."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "intervalHours": 3})
    expected = {0: 3, 1: 6, 2: 12, 3: 24, 6: 24}      # rounds already skipped → hours to wait
    for done, hours in expected.items():
        db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                       "is_fleet_target": 1, "scout_fail_rounds": done,
                                       "scout_fail_count": fm._MAX_SCOUT_FAILS - 1})
        _common_patches(monkeypatch, tmp_path, missions=_clean_failed_mission())
        fm.process_farm_targets(session=object(), in_active_hours=True)
        t = db_manager.farm_get("100")
        assert t["scout_fail_rounds"] == done + 1 and t["scout_fail_count"] == 0
        assert abs((t["next_run_at"] - int(time.time())) - hours * 3600) <= 5


def test_scout_round_backoff_bounds():
    assert fm._scout_round_backoff({"scout_fail_rounds": 0}, 8 * 3600) == (1, 8 * 3600)
    assert fm._scout_round_backoff({"scout_fail_rounds": 1}, 8 * 3600) == (2, 16 * 3600)
    assert fm._scout_round_backoff({"scout_fail_rounds": 2}, 8 * 3600) == (3, 24 * 3600)
    # an interval longer than the cap is never shortened
    assert fm._scout_round_backoff({"scout_fail_rounds": 5}, 48 * 3600) == (6, 48 * 3600)


def test_force_fresh_spy_dispatches_new_not_stationed(monkeypatch, tmp_path):
    """With force_fresh_spy set (parked spies proven dead), a due target dispatches FRESH spies
    instead of re-arming the stationed ones, and clears the flag. Mirror of
    test_farm_reuses_stationed_spy_instead_of_dispatch with the flag on."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40,
                         "islandY": 50, "islandId": "7"})
    db_manager.farm_update("100", {"next_run_at": 0, "next_action": "spy", "force_fresh_spy": 1})
    stationed = [{"targetCityId": "100", "originCityId": "1", "safehousePosition": 3,
                  "state": "DONE", "targetCityName": "Alvo"}]
    added = _common_patches(monkeypatch, tmp_path, missions=stationed)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]   # fresh dispatch, NOT stationed reuse
    t = db_manager.farm_get("100")
    assert t["state"] == "SPYING" and t["force_fresh_spy"] == 0


# ── P11.9 parallel farming (spy slot ≠ attack slot; ≥50 ships for 2nd raid; max 2) ──────────

def _add_safe_due(cid, name, loot=70000, journey=2000):
    """A confirmed-safe target, already scouted, IDLE and due → would raid directly."""
    db_manager.farm_add({"targetCityId": cid, "targetCityName": name, "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "respyEvery": 3})
    db_manager.farm_update(cid, {"state": "IDLE", "next_run_at": 0, "last_loot": loot,
                                 "last_enemy_ships": 0, "raids_since_spy": 1, "last_spy_at": int(time.time()), "swept_at": 1,
                                 "is_fleet_target": 0, "last_troop_journey": journey})


def test_spying_target_does_not_block_ready_raid(monkeypatch, tmp_path):
    """#1 case: a target still gathering a spy report (SPYING, spies in transit) must NOT hold
    the queue — spies use the safehouse, not ships. A ready safe target below it raids this cycle."""
    _setup_db(tmp_path)
    now = int(time.time())
    # A: spying, report not in yet (fresh dispatch → not stuck, no DONE/FAILED mission)
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "AEspiar", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("1", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": now, "last_loot": 900000})
    # B: safe, ready to raid now
    _add_safe_due("2", "BPronto")
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    import espionage_manager as em
    monkeypatch.setattr(em, "latest_failure_after", lambda *a, **k: None, raising=False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]              # B raided despite A occupying SPYING
    assert db_manager.farm_get("1")["state"] == "SPYING"    # A keeps waiting for its report
    assert db_manager.farm_get("2")["state"] == "ATTACKING"


def test_second_slot_opens_with_enough_ships(monkeypatch, tmp_path):
    """One raid already in flight (1 slot used). A second safe target opens the parallel slot
    because ≥ _PARALLEL_SHIP_FLOOR trade ships are free."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "EmVoo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("1", {"state": "ATTACKING", "attack_return_at": now + 9999,
                                 "last_attack_at": now})
    _add_safe_due("2", "Paralelo")
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_free_ships", lambda s: fm._PARALLEL_SHIP_FLOOR)   # exactly the floor
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]
    assert db_manager.farm_get("2")["state"] == "ATTACKING"   # 2nd concurrent raid opened


def test_second_slot_blocked_below_ship_floor(monkeypatch, tmp_path):
    """Same setup but one ship short of the floor → the 2nd raid is NOT launched; the target is
    held with a backoff (no busy-loop) instead of attacking with too few ships."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "EmVoo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("1", {"state": "ATTACKING", "attack_return_at": now + 9999,
                                 "last_attack_at": now})
    _add_safe_due("2", "Paralelo")
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_free_ships", lambda s: fm._PARALLEL_SHIP_FLOOR - 1)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                        # no parallel raid under the floor
    t = db_manager.farm_get("2")
    assert t["state"] == "IDLE"
    # held until the raid in flight brings its ships home, not re-polled every few minutes
    lo, hi = fm._SLOT_FREE_JITTER_RANGE
    assert now + 9999 + lo - 5 <= t["next_run_at"] <= now + 9999 + hi + 5


def _held_for_ships(monkeypatch, tmp_path, raid_back, movements):
    """One raid in flight returning at now+raid_back (0 = unknown), one safe target due, fewer
    free ships than the floor, and `movements` as movements.json. Returns (now, log lines)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "EmVoo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("1", {"state": "ATTACKING", "last_attack_at": now,
                                 "attack_return_at": now + raid_back if raid_back else 0})
    _add_safe_due("2", "Paralelo")
    _common_patches(monkeypatch, tmp_path)
    with open(tmp_path / "movements.json", "w") as f:
        json.dump([dict(m, arrivalTime=now + m["arrivalTime"]) for m in movements], f)
    monkeypatch.setattr(fm, "_free_ships", lambda s: 0)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    lines = _capture_farm_log(monkeypatch)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    return now, lines


def test_ship_floor_hold_waits_for_earlier_own_return(monkeypatch, tmp_path):
    """A transport of ours comes home before the raid: retry when it lands. Outgoing movements
    and other players' fleets do not count."""
    now, lines = _held_for_ships(monkeypatch, tmp_path, raid_back=9999, movements=[
        {"isOwn": True, "direction": "->", "arrivalTime": 600},
        {"isOwn": False, "direction": "<-", "arrivalTime": 900},
        {"isOwn": True, "direction": "<-", "arrivalTime": 3000},
    ])
    lo, hi = fm._SLOT_FREE_JITTER_RANGE
    t = db_manager.farm_get("2")
    assert t["state"] == "IDLE" and t["next_action"] == "attack"
    assert now + 3000 + lo - 5 <= t["next_run_at"] <= now + 3000 + hi + 5
    held = [line for line in lines if "Paralelo" in line]
    assert len(held) == 1
    mins = int(re.search(r"(\d+)\s*min", held[0]).group(1))  # the log says the real wait
    assert 50 <= mins <= 52


def test_ship_floor_hold_without_known_return_widens_window(monkeypatch, tmp_path):
    """No return known anywhere: a wide random wait instead of re-reading ships every 7 min."""
    now, _ = _held_for_ships(monkeypatch, tmp_path, raid_back=0, movements=[])
    lo, hi = fm._SHIPS_UNKNOWN_BACKOFF_RANGE
    t = db_manager.farm_get("2")
    assert now + lo - 5 <= t["next_run_at"] <= now + hi + 5


def test_wine_reserve_blocks_parallel_slot_at_floor(monkeypatch, tmp_path):
    """P11.10×P11.9: the parallel-slot decision must subtract the wine reserve FIRST. One raid in
    flight, exactly _PARALLEL_SHIP_FLOOR trade ships free, but 5 are reserved for wine → only 45
    usable < floor → the 2nd slot does NOT open (the farm must never open a parallel raid on the
    ships held for wine)."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "EmVoo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("1", {"state": "ATTACKING", "attack_return_at": now + 9999,
                                 "last_attack_at": now})
    _add_safe_due("2", "Paralelo")
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_free_ships", lambda s: fm._PARALLEL_SHIP_FLOOR)   # 50 raw
    import transport_manager as tm
    monkeypatch.setattr(tm, "wine_ship_reserve", lambda: 5)                     # 50 - 5 = 45 < 50
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []                                        # reserve kept the 2nd slot shut
    assert db_manager.farm_get("2")["state"] == "IDLE"


def test_wine_reserve_lets_parallel_open_above_floor(monkeypatch, tmp_path):
    """With floor + reserve free (55 raw, 5 reserved → 50 usable == floor), the 2nd slot opens:
    the reserve is honoured without starving parallel farming when there genuinely are spare ships."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "EmVoo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000})
    db_manager.farm_update("1", {"state": "ATTACKING", "attack_return_at": now + 9999,
                                 "last_attack_at": now})
    _add_safe_due("2", "Paralelo")
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_free_ships", lambda s: fm._PARALLEL_SHIP_FLOOR + 5)   # 55 raw
    import transport_manager as tm
    monkeypatch.setattr(tm, "wine_ship_reserve", lambda: 5)                         # 55 - 5 = 50
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]
    assert db_manager.farm_get("2")["state"] == "ATTACKING"


def test_max_two_concurrent_raids(monkeypatch, tmp_path):
    """Two raids already in flight (cap reached). A third ready target does NOT launch even with
    plenty of ships — the concurrency ceiling holds."""
    _setup_db(tmp_path)
    now = int(time.time())
    for cid in ("1", "2"):
        db_manager.farm_add({"targetCityId": cid, "targetCityName": "Voo" + cid, "islandX": 40,
                             "islandY": 50, "islandId": "7", "minLoot": 30000})
        db_manager.farm_update(cid, {"state": "ATTACKING", "attack_return_at": now + 9999,
                                     "last_attack_at": now})
    _add_safe_due("3", "Terceiro")
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_free_ships", lambda s: 5000)    # ships are not the limit here
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    assert db_manager.farm_get("3")["state"] == "IDLE"        # held, cap at 2


def _capture_farm_log(monkeypatch):
    lines = []
    monkeypatch.setattr(fm.logger, "info", lambda msg, *a, **k: lines.append(msg % a if a else msg))
    return lines


def test_slots_full_holds_raids_until_soonest_return(monkeypatch, tmp_path):
    """Both attack slots busy: a held raid is retried at the soonest raid return (plus jitter),
    not after a fixed 7 minutes — the scheduler does not wake for it before then anyway."""
    _setup_db(tmp_path)
    now = int(time.time())
    for cid, back in (("1", 3000), ("2", 9999)):
        db_manager.farm_add({"targetCityId": cid, "targetCityName": "Voo" + cid, "islandX": 40,
                             "islandY": 50, "islandId": "7", "minLoot": 30000})
        db_manager.farm_update(cid, {"state": "ATTACKING", "attack_return_at": now + back,
                                     "last_attack_at": now})
    _add_safe_due("3", "Terceiro")
    _add_safe_due("4", "Quarto")
    _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    lines = _capture_farm_log(monkeypatch)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    lo, hi = fm._SLOT_FREE_JITTER_RANGE
    for cid in ("3", "4"):
        t = db_manager.farm_get(cid)
        assert t["state"] == "IDLE" and t["next_action"] == "attack"
        assert now + 3000 + lo - 5 <= t["next_run_at"] <= now + 3000 + hi + 5
    held = [line for line in lines if "Terceiro" in line or "Quarto" in line]
    assert len(held) == 1                                  # one summary line, not one per target
    assert "Terceiro" in held[0] and "Quarto" in held[0] and "Voo1" in held[0]
    assert "2/2" in held[0]


def test_held_raids_log_names_duplicate_targets_by_id(monkeypatch, tmp_path):
    """Two targets with the same name are told apart by their city id in the summary line."""
    _setup_db(tmp_path)
    now = int(time.time())
    for cid in ("1", "2"):
        db_manager.farm_add({"targetCityId": cid, "targetCityName": "Voo" + cid, "islandX": 40,
                             "islandY": 50, "islandId": "7", "minLoot": 30000})
        db_manager.farm_update(cid, {"state": "ATTACKING", "attack_return_at": now + 9999,
                                     "last_attack_at": now})
    _add_safe_due("3", "Twin")
    _add_safe_due("4", "Twin")
    _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    lines = _capture_farm_log(monkeypatch)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    held = [line for line in lines if "Twin" in line]
    assert len(held) == 1
    assert "Twin (3)" in held[0] and "Twin (4)" in held[0]


def test_one_launch_per_cycle(monkeypatch, tmp_path):
    """Anti-detection: with two ready safe targets and no raid in flight, only ONE launches this
    cycle (the richer one by loot/hour); the other is held for the next wake."""
    _setup_db(tmp_path)
    _add_safe_due("1", "Rico", loot=500000)
    _add_safe_due("2", "Pobre", loot=60000)
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_free_ships", lambda s: 5000)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]                # exactly one dispatch this cycle
    assert db_manager.farm_get("1")["state"] == "ATTACKING"   # the richer target went first
    t2 = db_manager.farm_get("2")
    assert t2["state"] == "IDLE"
    # blocked only by the per-cycle cap (slot & ships are free) → short spacing, not the 7-min wait
    now = int(time.time())
    assert now < t2["next_run_at"] <= now + fm._DISPATCH_SPACING_RANGE[1] + 2


def test_scheduler_withholds_raid_wake_when_slots_full(monkeypatch, tmp_path):
    """has_due_farm: with both attack slots busy, a due IDLE target whose next move is a RAID does
    not wake the farm — but a due target whose next move is a SCOUT still does."""
    _setup_db(tmp_path)
    now = int(time.time())
    for cid in ("1", "2"):
        db_manager.farm_add({"targetCityId": cid, "targetCityName": "Voo" + cid, "islandX": 40,
                             "islandY": 50, "islandId": "7", "minLoot": 30000})
        db_manager.farm_update(cid, {"state": "ATTACKING", "attack_return_at": now + 9999})
    _add_safe_due("3", "RaidDue")                 # IDLE, due, would RAID → needs a slot
    monkeypatch.setattr(fm, "_enabled_targets", db_manager.farm_list)
    assert fm.has_due_farm() is False             # raid withheld: both slots busy

    # Turn #3 into a fleet target (next move is a scout, not a raid) → must wake
    db_manager.farm_update("3", {"is_fleet_target": 1})
    assert fm.has_due_farm() is True


def test_pick_spy_origin_ties_go_to_city_with_most_spies():
    """All own cities share one island (identical coordinates). The distance tie must go
    to the city with the most spies at home, not the first in the list — otherwise every
    scout leaves from a city holding a single spy and the rest are rejected."""
    own = [
        {"cityId": 1, "name": "First",  "x": 47, "y": 38, "safehousePosition": 8},
        {"cityId": 2, "name": "Rich",   "x": 47, "y": 38, "safehousePosition": 8},
        {"cityId": 3, "name": "NoHouse", "x": 47, "y": 38, "safehousePosition": None},
        {"cityId": 4, "name": "Empty",  "x": 47, "y": 38, "safehousePosition": 8},
    ]
    counts = {"byCityId": {"1": {"inDefense": 1}, "2": {"inDefense": 37},
                           "3": {"inDefense": 99}, "4": {"inDefense": 0}}}
    target = {"island_x": 47, "island_y": 38}
    assert fm._pick_spy_origin(own, counts, target)["name"] == "Rich"


def test_pick_spy_origin_still_prefers_closer_city():
    own = [
        {"cityId": 1, "name": "Far",  "x": 90, "y": 90, "safehousePosition": 8},
        {"cityId": 2, "name": "Near", "x": 11, "y": 11, "safehousePosition": 8},
    ]
    counts = {"byCityId": {"1": {"inDefense": 40}, "2": {"inDefense": 2}}}
    assert fm._pick_spy_origin(own, counts, {"island_x": 10, "island_y": 10})["name"] == "Near"
    assert fm._pick_spy_origin(own, {"byCityId": {}}, {"island_x": 10, "island_y": 10}) is None


# ── Reuse of a fresh, COMPLETE manual scout as the first contact ─────────────────

def _manual_sweep(now, **over):
    """A complete, fresh hand-run scout for target 100 (all three legs, ~1-2 min old)."""
    m = {
        "state": "DONE", "targetCityId": "100", "originCityId": "1", "needMovements": True,
        "result": {"resources": {"wood": 50000, "marble": 40000}, "reportedAt": now - 120},
        "garrisonResult": {"success": True, "troops": {}, "reportedAt": now - 90},
        "movementsResult": {"enemyReturnAt": None}, "movementsExecutedAt": now - 60,
    }
    m.update(over)
    return m


def test_recent_full_sweep_accepts_complete_fresh_scout(monkeypatch):
    now = int(time.time())
    got = fm._recent_full_sweep([_manual_sweep(now)], {"target_city_id": "100"}, now)
    assert got is not None
    assert got[1] == now - 120          # the OLDEST leg dates the scout


def test_recent_full_sweep_window_is_twenty_four_hours(monkeypatch):
    """For a NON-fleet target a complete sweep stays valid for 24h; past that it is re-scouted."""
    now = int(time.time())
    t = {"target_city_id": "100", "is_fleet_target": 0}
    def sweep(age):
        return _manual_sweep(now, result={"resources": {"wood": 5}, "reportedAt": now - age},
                             garrisonResult={"success": True, "troops": {}, "reportedAt": now - age + 20},
                             movementsExecutedAt=now - age + 40)
    assert fm._recent_full_sweep([sweep(20 * 60)], t, now) is not None
    assert fm._recent_full_sweep([sweep(6 * 3600)], t, now) is not None
    assert fm._recent_full_sweep([sweep(23 * 3600)], t, now) is not None
    assert fm._recent_full_sweep([sweep(25 * 3600)], t, now) is None


def test_fleet_target_never_reuses_an_earlier_sweep(monkeypatch):
    """07/11: a state reset zeroed last_spy_at, so a fleet target looked 'never scouted' and an
    8h-old complete sweep was reused — the raid went out blind. A fleet target is re-scouted live
    before every raid, however fresh the old sweep looks."""
    now = int(time.time())
    fresh = _manual_sweep(now)                                        # 1-2 min old, complete
    assert fm._recent_full_sweep([fresh], {"target_city_id": "100", "is_fleet_target": 1}, now) is None
    assert fm._recent_full_sweep([fresh], {"target_city_id": "100", "is_fleet_target": 0}, now) is not None
    old = _manual_sweep(now, result={"resources": {"wood": 5}, "reportedAt": now - 498 * 60},
                        garrisonResult={"success": True, "troops": {}, "reportedAt": now - 497 * 60},
                        movementsExecutedAt=now - 496 * 60)           # the actual Indiota sweep
    assert fm._recent_full_sweep([old], {"target_city_id": "100", "is_fleet_target": 1}, now) is None
    # a NON-fleet target may reuse it (8h < 24h) — only fleet targets must always be re-scouted
    assert fm._recent_full_sweep([old], {"target_city_id": "100", "is_fleet_target": 0}, now) is not None


def test_recent_full_sweep_rejects_anything_short_of_complete_and_fresh(monkeypatch):
    now = int(time.time())
    t = {"target_city_id": "100"}
    bad = {
        "no movements flag (classic manual scout)": {"needMovements": False},
        "movements leg never ran":     {"movementsResult": None},
        "garrison read failed":        {"garrisonResult": {"success": False, "troops": {},
                                                           "reportedAt": now - 90}},
        "garrison has no troops key":  {"garrisonResult": {"success": True, "reportedAt": now - 90}},
        "no warehouse resources":      {"result": {"reportedAt": now - 120}},
        "imported report":             {"importedFromReport": True},
        "no real spy origin":          {"originCityId": ""},
        "movements leg undated":       {"movementsExecutedAt": None},
        "warehouse leg too old":       {"result": {"resources": {"wood": 1}, "reportedAt": now - 90000}},
        "movements leg too old":       {"movementsExecutedAt": now - 90000},
    }
    for why, over in bad.items():
        assert fm._recent_full_sweep([_manual_sweep(now, **over)], t, now) is None, why


def test_recent_full_sweep_judges_the_newest_report_only(monkeypatch):
    """A newer warehouse-only DONE mission supersedes an older complete one: the farm would
    evaluate that newer, incomplete report, so it must not be vouched for by the older sweep."""
    now = int(time.time())
    newer = {"state": "DONE", "targetCityId": "100", "originCityId": "1",
             "result": {"resources": {"wood": 9}, "reportedAt": now - 20}}
    older_full = _manual_sweep(now)
    assert fm._recent_full_sweep([older_full, newer], {"target_city_id": "100"}, now) is None


def test_first_contact_reuses_fresh_full_manual_scout_and_attacks(monkeypatch, tmp_path):
    """The owner scouted by hand with all three legs a minute ago and then adds the target:
    no new spies go out; the normal SPYING gate evaluates that scout and the raid launches."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Castle", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    added = _common_patches(monkeypatch, tmp_path, missions=[_manual_sweep(now)])
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)      # IDLE → SPYING (reuse)
    t = db_manager.farm_get("100")
    assert t["state"] == "SPYING"
    assert t["spy_dispatched_at"] == now - 120 and t["last_spy_at"] == now - 120
    assert [q for q, _ in added if q == "spy_dispatch"] == []            # nothing re-spied

    fm.process_farm_targets(session=object(), in_active_hours=True)      # gate → attack
    assert [q for q, _ in added] == ["attack"]
    assert db_manager.farm_get("100")["state"] == "ATTACKING"


def test_first_contact_with_expired_manual_scout_still_scouts_live(monkeypatch, tmp_path):
    """Same scout but 25 hours old: too stale to vouch for the target → the farm does its own live
    scout instead of trusting it."""
    _setup_db(tmp_path)
    now = int(time.time())
    stale = _manual_sweep(now, result={"resources": {"wood": 50000}, "reportedAt": now - 90000},
                          garrisonResult={"success": True, "troops": {}, "reportedAt": now - 89990},
                          movementsExecutedAt=now - 89980)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Castle", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    added = _common_patches(monkeypatch, tmp_path, missions=[stale])
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert [q for q, _ in added if q == "attack"] == []                  # never raids on stale intel
    assert t["state"] == "SPYING" and t["spy_dispatched_at"] >= now - 5  # a NEW scout, dated now


def test_first_contact_with_incomplete_manual_scout_scouts_live(monkeypatch, tmp_path):
    """Fresh but the movements leg is missing (what a plain manual scout used to be): not a
    proof of safety → live scout, no raid."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Castle", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    added = _common_patches(monkeypatch, tmp_path,
                            missions=[_manual_sweep(now, needMovements=False, movementsResult=None)])
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert [q for q, _ in added if q == "attack"] == []
    assert t["state"] == "SPYING" and t["spy_dispatched_at"] >= now - 5


# ── Origin = the city with the most military units; minimum army (Castle 07/11) ──

def _cities_setup(tmp_path, cities):
    """Rewrite the harness files: one entry per city, all with the same coordinates (one island),
    ids 1..n in the given order. `cities` = {name: {unit_id: amount}} (the cached military)."""
    mk = lambda d: {u: {"name": u, "amount": n} for u, n in d.items()}
    with open(tmp_path / "own.json", "w") as f:
        json.dump([{"cityId": i + 1, "name": n, "x": 41, "y": 50, "safehousePosition": 3, "islandId": "8"}
                   for i, n in enumerate(cities)], f)
    with open(tmp_path / "mil.json", "w") as f:
        json.dump({"byCityName": {n: {"troops": mk(t), "fleet": {}} for n, t in cities.items()}}, f)


def _spying_target_with_clean_report(loot=90000):
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000})
    return [{"state": "DONE", "targetCityId": "100",
             "result": {"resources": {"wood": loot}, "reportedAt": 2000},
             "garrisonResult": {"success": True, "troops": {}}}]


def _army_items(added):
    return [it for q, it in added if q == "attack" and it["missionType"] == "army"]


def test_raid_leaves_from_the_city_with_most_units(monkeypatch, tmp_path):
    """The real case: a city with 15 mortars vs the city holding the hoplites. The army goes from
    the city with the most units — whichever it is — not 'the first/closest with any troops'."""
    _setup_db(tmp_path)
    added = _common_patches(monkeypatch, tmp_path, missions=_spying_target_with_clean_report())
    _cities_setup(tmp_path, {"DeathCrow": {"s305": 15}, "Polis": {"s303": 138, "s305": 25}, "Noct": {}})
    monkeypatch.setattr(fm, "get_farm_army", lambda: {"s303": 140, "s305": 22})
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    army = _army_items(added)
    assert len(army) == 1 and army[0]["originCityName"] == "Polis"
    assert army[0]["units"] == {"s303": 138, "s305": 22}


def test_not_hardcoded_to_one_city(monkeypatch, tmp_path):
    """Same rule, army elsewhere: when the units are in another city, THAT city is used."""
    _setup_db(tmp_path)
    added = _common_patches(monkeypatch, tmp_path, missions=_spying_target_with_clean_report())
    _cities_setup(tmp_path, {"Polis": {"s305": 3}, "Homeport": {"s303": 140, "s305": 22}})
    monkeypatch.setattr(fm, "get_farm_army", lambda: {"s303": 140, "s305": 22})
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert _army_items(added)[0]["originCityName"] == "Homeport"


def test_stale_cache_does_not_hide_the_army(monkeypatch, tmp_path):
    """The 8h cache was written while the army was out: Polis looks EMPTY there and five other
    cities look better. The city of the previous raid is always checked live, the live count
    shows the army is home, and Polis wins."""
    import empire_collector
    _setup_db(tmp_path)
    added = _common_patches(monkeypatch, tmp_path, missions=_spying_target_with_clean_report())
    _cities_setup(tmp_path, {"A": {"s305": 15}, "B": {"s305": 12}, "C": {"s305": 10},
                             "D": {"s305": 9}, "Polis": {}})
    monkeypatch.setattr(fm, "get_farm_army", lambda: {"s303": 140, "s305": 22})
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    db_manager.log_attack({"ts": int(time.time()) - 7200, "originCity": "Polis", "targetCity": "Antigo",
                           "missionType": "army", "units": {"s303": 140}, "success": True})
    live = {"A": {"s305": 15}, "B": {"s305": 12}, "C": {"s305": 10}, "D": {"s305": 9},
            "Polis": {"s303": 138, "s305": 25}}
    mk = lambda d: {u: {"name": u, "amount": n} for u, n in d.items()}
    monkeypatch.setattr(empire_collector, "refresh_city_military",
                        lambda sess, cid, name: {"cityId": str(cid), "troops": mk(live[name]), "fleet": {}},
                        raising=False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    army = _army_items(added)
    assert len(army) == 1 and army[0]["originCityName"] == "Polis"


def test_origin_search_stops_once_a_city_can_field_the_whole_loadout(monkeypatch, tmp_path):
    """No point fetching more cities live once one can send everything (fewer game requests)."""
    import empire_collector
    _setup_db(tmp_path)
    _common_patches(monkeypatch, tmp_path, missions=_spying_target_with_clean_report())
    _cities_setup(tmp_path, {"Polis": {"s303": 140, "s305": 22}, "B": {"s303": 50}, "C": {"s303": 40}})
    monkeypatch.setattr(fm, "get_farm_army", lambda: {"s303": 140, "s305": 22})
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    calls = []
    monkeypatch.setattr(empire_collector, "refresh_city_military",
                        lambda sess, cid, name: calls.append(name) or None, raising=False)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert calls == ["Polis"]


def test_token_force_is_refused_when_no_city_has_the_army(monkeypatch, tmp_path):
    """Every city is far below half the loadout (army still out): no raid, no wasted fleet."""
    _setup_db(tmp_path)
    added = _common_patches(monkeypatch, tmp_path, missions=_spying_target_with_clean_report())
    _cities_setup(tmp_path, {"DeathCrow": {"s305": 15}, "Polis": {"s303": 20}})
    monkeypatch.setattr(fm, "get_farm_army", lambda: {"s303": 140, "s305": 22})
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert _army_items(added) == []
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["next_action"] == "attack"        # retried when troops return


def test_half_the_loadout_is_enough_to_launch(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    added = _common_patches(monkeypatch, tmp_path, missions=_spying_target_with_clean_report())
    _cities_setup(tmp_path, {"Polis": {"s303": 90}})                 # 90 of 162 ≥ 50%
    monkeypatch.setattr(fm, "get_farm_army", lambda: {"s303": 140, "s305": 22})
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert _army_items(added)[0]["units"] == {"s303": 90}



def test_reset_fleet_target_with_old_complete_sweep_is_scouted_not_raided(monkeypatch, tmp_path):
    """The 07/11 incident end to end: a fleet target whose state was reset (last_spy_at=0) and
    that has a complete 8h-old sweep on file. It must go to a LIVE scout, never to a raid."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Indiota", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_spy_at": 0,
                                   "is_fleet_target": 1, "next_action": "spy"})
    old = _manual_sweep(now, result={"resources": {"wood": 134510}, "reportedAt": now - 498 * 60},
                        garrisonResult={"success": True, "troops": {}, "reportedAt": now - 497 * 60},
                        movementsExecutedAt=now - 496 * 60)
    added = _common_patches(monkeypatch, tmp_path, missions=[old])
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)
    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added if q == "attack"] == []
    t = db_manager.farm_get("100")
    assert t["state"] == "SPYING" and t["spy_dispatched_at"] >= now - 5     # a NEW scout, dated now


# ── Per-raid loot ceiling (09/11: every wave returned ~207k whatever the ship count) ──

def _loot(ts, total, key):
    db_manager.log_loot({"ts": ts, "fromCity": "C", "fromPlayer": "P", "toCity": "Polis",
                         "resources": [total, 0, 0, 0, 0], "returnKey": key})


def test_loot_cap_learned_from_clustered_returns(tmp_path, monkeypatch):
    _setup_db(tmp_path)
    monkeypatch.setattr(fm, "_load_farm_settings", lambda: {})
    now = int(time.time())
    for i, v in enumerate([206500, 207100, 206900, 1200, 81000]):
        _loot(now - 3600 * (i + 1), v, f"k{i}")
    assert fm.per_raid_loot_cap(now) == int(207100 * 1.25)


def test_loot_cap_none_without_a_ceiling(tmp_path, monkeypatch):
    _setup_db(tmp_path)
    monkeypatch.setattr(fm, "_load_farm_settings", lambda: {})
    now = int(time.time())
    for i, v in enumerate([900000, 400000, 207000]):
        _loot(now - 3600 * (i + 1), v, f"k{i}")
    assert fm.per_raid_loot_cap(now) is None


def test_loot_cap_ignores_old_returns_and_honours_manual(tmp_path, monkeypatch):
    _setup_db(tmp_path)
    now = int(time.time())
    for i in range(3):
        _loot(now - 10 * 86400 - i, 207000, f"old{i}")
    monkeypatch.setattr(fm, "_load_farm_settings", lambda: {})
    assert fm.per_raid_loot_cap(now) is None
    monkeypatch.setattr(fm, "_load_farm_settings", lambda: {"lootCapPerRaid": 300000})
    assert fm.per_raid_loot_cap(now) == 300000


# ── Esparta bounce (10/11): a FAILED first scout must not unlock the direct raid ──────────

def test_failed_first_scout_does_not_unlock_direct_raid(monkeypatch, tmp_path):
    """Esparta 10/11: the first scout was dispatched (last_spy_at stamped at dispatch), its
    warehouse leg was rejected 3x → FAILED, and the target went back to IDLE with last_spy_at
    non-zero. "First contact" was last_spy_at == 0, so the next pass took the DIRECT-RAID path
    on the seed's loot — unescorted troops bounced off the local fleet. First contact now means
    never swept (swept_at == 0): the next move must be a full scout with the movements leg."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Esparta", "islandX": 46, "islandY": 37,
                         "islandId": "7", "minLoot": 50000})
    # State right after the failed first scout: back in IDLE, seed loot, last_spy_at stamped.
    db_manager.farm_update("100", {"state": "IDLE", "next_run_at": 0, "last_loot": 134263,
                                   "last_spy_at": now - 1800, "spy_dispatched_at": now - 1800,
                                   "scout_fail_count": 1, "next_action": "spy",
                                   "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["spy_dispatch"]          # a scout, never an attack
    item = added[0][1]
    assert item["needGarrison"] is True and item["needMovements"] is True
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_unswept_target_is_not_a_raid_for_the_slot_scheduler():
    """The P11.9 scheduler mirrors the body: an unswept target's next move is a scout."""
    t = {"last_spy_at": 12345, "swept_at": 0, "is_fleet_target": 0,
         "raids_since_spy": 0, "respy_every": 3}
    assert fm._idle_needs_attack_slot(t, int(time.time())) is False


def test_unswept_report_without_movements_is_not_raided(monkeypatch, tmp_path):
    """Belt and braces: even a report that did NOT request movements (e.g. evaluated from an
    older/manual mission) cannot seal an unswept target — no movements reading, no raid."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Esparta", "islandX": 46, "islandY": 37,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "spy_dispatched_at": 1000, "is_fleet_target": 0})
    missions = [{
        "state": "DONE", "targetCityId": "100",
        "result": {"resources": {"wood": 90000, "marble": 50000}, "reportedAt": 2000},
        "garrisonResult": {"success": True, "troops": {"s210": 40}},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert added == []
    t = db_manager.farm_get("100")
    assert t["state"] == "IDLE" and t["swept_at"] == 0


def test_complete_sweep_seals_swept_at(monkeypatch, tmp_path):
    """A completed garrison + completed movements leg is the one thing that seals swept_at."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Novo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "spy_dispatched_at": 1000, "is_fleet_target": 0})
    missions = [{
        "state": "DONE", "targetCityId": "100", "needMovements": True,
        "result": {"resources": {"wood": 90000}, "reportedAt": 2000},
        "garrisonResult": {"success": True, "troops": {}},
        "movementsResult": {"enemyReturnAt": None},
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert [q for q, _ in added] == ["attack"]
    assert db_manager.farm_get("100")["swept_at"] > 0


def test_v16_backfill_keeps_gated_targets_raidable(tmp_path):
    """Migration: a target that already passed the SPYING gate (total_loot > 0) keeps a
    swept_at; one that was only ever raided blind (total_loot == 0) must re-sweep."""
    import sqlite3
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "1", "targetCityName": "Gated"})
    db_manager.farm_add({"targetCityId": "2", "targetCityName": "Blind"})
    db_manager.farm_update("1", {"last_spy_at": 500, "total_loot": 90000, "swept_at": 0})
    db_manager.farm_update("2", {"last_spy_at": 600, "total_loot": 0, "total_raids": 1, "swept_at": 0})
    # Roll the DB back to v15 (no swept_at column) and re-run the real migration.
    conn = sqlite3.connect(db_manager.DB_PATH)
    conn.execute("ALTER TABLE farm_targets DROP COLUMN swept_at")
    conn.execute("DELETE FROM schema_version WHERE version >= 16")
    conn.commit(); conn.close()
    _setup_db(tmp_path)          # same file, init flag reset → init_db re-runs the migrations
    db_manager.init_db()
    assert db_manager.farm_get("1")["swept_at"] == 500
    assert db_manager.farm_get("2")["swept_at"] == 0


def test_imported_report_is_never_the_farms_scout():
    """P13.5: an imported report (old page re-read now, reportedAt = import time) must not be
    evaluated as the fresh scout of a SPYING target."""
    now = int(fm.time.time())
    imported = {"state": "DONE", "targetCityId": "100", "importedFromReport": True,
                "originCityId": None, "result": {"resources": {}, "reportedAt": now}}
    real = {"state": "DONE", "targetCityId": "100", "originCityId": "1",
            "result": {"resources": {"wood": 90000}, "reportedAt": now - 30}}
    assert fm._latest_done_report([imported], "100", now - 600) is None
    assert fm._latest_done_report([imported, real], "100", now - 600) is real


# ── P13.4: a fleet target can earn its way back ─────────────────────────────────

def _fleet_target_sweep(monkeypatch, tmp_path, *, clean_sweeps, troops=None, enemy_return=None,
                        movements=True):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 41, "islandY": 43,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1, "enemy_return_at": 1500,
                                   "clean_sweeps": clean_sweeps})
    missions = [{"state": "DONE", "targetCityId": "100", "needMovements": True,
                 "result": {"resources": {"wood": 400000}, "reportedAt": 2000},
                 "garrisonResult": {"success": True, "troops": troops or {}},
                 "movementsResult": ({"enemyReturnAt": enemy_return} if movements else None)}]
    _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    return db_manager.farm_get("100")


def test_clean_full_sweep_counts_towards_demotion(monkeypatch, tmp_path):
    t = _fleet_target_sweep(monkeypatch, tmp_path, clean_sweeps=0)
    assert t["clean_sweeps"] == 1 and t["is_fleet_target"] == 1


def test_enough_clean_sweeps_clear_the_fleet_flag(monkeypatch, tmp_path):
    t = _fleet_target_sweep(monkeypatch, tmp_path, clean_sweeps=fm._FLEET_DEMOTE_AFTER_SWEEPS - 1)
    assert t["is_fleet_target"] == 0 and t["enemy_return_at"] == 0 and t["clean_sweeps"] == 0
    assert t["state"] == "ATTACKING"                       # and this very round still raids


def test_a_sighting_resets_the_streak(monkeypatch, tmp_path):
    t = _fleet_target_sweep(monkeypatch, tmp_path, clean_sweeps=2, troops={"Lancha rápida": 3})
    assert t["is_fleet_target"] == 1 and t["clean_sweeps"] == 0


def test_a_fleet_due_back_resets_the_streak(monkeypatch, tmp_path):
    t = _fleet_target_sweep(monkeypatch, tmp_path, clean_sweeps=2,
                            enemy_return=int(time.time()) + 7200)
    assert t["is_fleet_target"] == 1 and t["clean_sweeps"] == 0


def test_incomplete_sweep_does_not_count(monkeypatch, tmp_path):
    t = _fleet_target_sweep(monkeypatch, tmp_path, clean_sweeps=2, movements=False)
    assert t["is_fleet_target"] == 1 and t["clean_sweeps"] == 2


# ── P13.9: an unusable warehouse reading is a failed scout, never "drained" ─────

def _spying_with_result(monkeypatch, tmp_path, result):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 50000})
    now = int(time.time())
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": now - 60,
                                   "scout_fail_count": 0, "enabled": 1})
    report = [{"state": "DONE", "targetCityId": "100", "targetCityName": "Alvo", "originCityId": "1",
               "result": result, "garrisonResult": {"troops": {}}, "executedAt": now}]
    _common_patches(monkeypatch, tmp_path, missions=report)
    ignored = []
    import espionage_manager as em
    monkeypatch.setattr(em, "_auto_mark_ignored", lambda *a, **k: ignored.append(a))
    fm.process_farm_targets(session=object(), in_active_hours=True)
    return db_manager.farm_get("100"), ignored


def test_missing_resources_is_not_drained(monkeypatch, tmp_path):
    for bad in ({"resources": None}, {"resources": {}}, {}, None,
                {"resources": {"wood": 90000}, "success": False}):
        t, ignored = _spying_with_result(monkeypatch, tmp_path, bad)
        assert t["enabled"] is True and ignored == [], bad          # NOT disabled / ignored
        assert t["state"] == "IDLE" and t["next_action"] == "spy" and t["scout_fail_count"] == 1


def test_real_low_reading_still_drains(monkeypatch, tmp_path):
    t, ignored = _spying_with_result(monkeypatch, tmp_path, {"resources": {"wood": 1000}, "success": True})
    assert t["enabled"] is False and len(ignored) == 1


# ── P13.28: one definition of the idle decision ──────────────────────────────────

def _safe(**kw):
    t = {"swept_at": 1, "is_fleet_target": 0, "last_enemy_ships": 0, "min_loot": 50000,
         "last_spy_at": int(time.time()), "mode": "farm"}
    t.update(kw)
    return t


def test_idle_decision_table():
    now = int(time.time())
    assert fm.idle_decision(_safe(), now, 90000, None) == ("raid", "safe")
    assert fm.idle_decision(_safe(), now, 90000, 80000) == ("raid", "safe")
    assert fm.idle_decision(_safe(swept_at=0), now, 90000, None) == ("scout", "first")
    assert fm.idle_decision(_safe(is_fleet_target=1), now, 90000, None) == ("scout", "fleet")
    assert fm.idle_decision(_safe(last_enemy_ships=2), now, 90000, None) == ("scout", "fleet")
    assert fm.idle_decision(_safe(), now, 40000, None) == ("scout", "drained")       # estimate
    assert fm.idle_decision(_safe(), now, 90000, 5000) == ("scout", "drained")       # last return
    assert fm.idle_decision(_safe(), now, 90000, 0) == ("scout", "drained")
    old = now - 10 * 86400
    assert fm.idle_decision(_safe(last_spy_at=old), now, 90000, None) == ("scout", "stale")
    # first contact and fleet outrank drainage; drainage outranks staleness
    assert fm.idle_decision(_safe(swept_at=0, is_fleet_target=1), now, 0, 0) == ("scout", "first")
    assert fm.idle_decision(_safe(is_fleet_target=1), now, 0, 0) == ("scout", "fleet")
    assert fm.idle_decision(_safe(last_spy_at=old), now, 0, None) == ("scout", "drained")


def test_idle_decision_loop_mode_never_scouts_for_drainage_or_age():
    now = int(time.time())
    loop = _safe(mode="loop", last_spy_at=now - 10 * 86400)
    assert fm.idle_decision(loop, now, 0, 100) == ("raid", "safe")
    assert fm.idle_decision(_safe(mode="loop", is_fleet_target=1), now, 90000, None) == ("scout", "fleet")
    assert fm.idle_decision(_safe(mode="loop", swept_at=0), now, 90000, None) == ("scout", "first")


def test_scheduler_and_body_agree_on_a_drained_safe_target(monkeypatch, tmp_path):
    """The scheduler used to mirror the body by hand and missed drainage: a drained safe target
    was counted as a would-be raid (waits for an attack slot) while the body would scout it."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "intervalHours": 8})
    db_manager.farm_update("100", {"swept_at": now, "last_spy_at": now, "last_loot": 5000,
                                   "next_run_at": 0, "is_fleet_target": 0})
    added = _common_patches(monkeypatch, tmp_path)
    t = db_manager.farm_get("100")
    assert fm._idle_needs_attack_slot(t, now) is False        # a scout, not a raid
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["state"] == "SPYING"
    assert [q for q, _ in added] == ["spy_dispatch"]


# ── P13.26: requests the farm repeated for nothing ───────────────────────────────

def test_ship_capacity_is_asked_once_not_every_pass(monkeypatch):
    import ikabot.helpers.pedirInfo as pedir
    asked = []
    monkeypatch.setattr(pedir, "getShipCapacity", lambda s: (asked.append(1) or 5000, 25000),
                        raising=False)
    fm._ship_cap_cache.clear()
    assert [fm._ship_capacity(None) for _ in range(5)] == [5000] * 5
    assert len(asked) == 1
    # a failed read keeps the last known value instead of falling back to the 500 default
    fm._ship_cap_cache["at"] = 0
    monkeypatch.setattr(pedir, "getShipCapacity", lambda s: 1 / 0, raising=False)
    assert fm._ship_capacity(None) == 5000


def test_failed_live_inactivity_check_is_remembered(monkeypatch):
    fm._inactive_memo.clear()
    monkeypatch.setattr(fm.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(fm, "_scan_says_inactive", lambda tid: None)
    calls = []

    class _S:
        def get(self, url):
            calls.append(url)
            raise RuntimeError("island view down")
    t = {"target_city_id": "100", "island_id": "7", "target_city_name": "Alvo"}
    assert fm._confirm_inactive(_S(), t) is None
    assert fm._confirm_inactive(_S(), t) is None
    assert len(calls) == 1                      # the second call did not repeat the request


def test_early_respy_without_spies_does_not_keep_the_farm_due(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40, "islandY": 50,
                         "islandId": "7", "minLoot": 30000, "intervalHours": 8})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now + 120,
                                   "last_attack_at": now - 3600, "is_fleet_target": 1,
                                   "swept_at": now, "last_spy_at": now - 3600})
    _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    monkeypatch.setattr(fm, "_raid_in_flight", lambda t: True)
    monkeypatch.setattr(fm, "_pick_spy_origin", lambda *a, **k: None)      # nobody has a spy
    import espionage_manager as em
    monkeypatch.setattr(em, "reexecute_stationed_spy", lambda *a, **k: False)
    assert fm.has_due_farm() is True
    fm.process_farm_targets(session=object(), in_active_hours=True)
    assert db_manager.farm_get("100")["respy_launched_at"] == -1
    assert fm.has_due_farm() is False           # used to stay True for the whole lead window


# ── P13.29: total_loot is what came home, not what was scouted ───────────────────

def test_total_loot_comes_from_the_loot_log(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Castle-V", "targetPlayer": "Dono"})
    db_manager.farm_add({"targetCityId": "200", "targetCityName": "Castle-VII", "targetPlayer": "Dono"})
    db_manager.farm_update("100", {"total_loot": 8_300_000})          # the old fictitious sum
    base = {"toCity": "Home"}
    # by id (new rows) — the name on the row is irrelevant
    db_manager.log_loot(dict(base, ts=now - 30, returnKey="a", fromCity="Renamed", fromCityId="100",
                             fromPlayer="Dono", resources=[100000, 7000, 0, 0, 0]))
    # legacy row without id — exact name + player
    db_manager.log_loot(dict(base, ts=now - 20, returnKey="b", fromCity="Castle-V", fromPlayer="Dono",
                             resources=[0, 0, 50000, 0, 0]))
    # a sibling whose name merely CONTAINS the other must not be counted for it
    db_manager.log_loot(dict(base, ts=now - 10, returnKey="c", fromCity="Castle-VII", fromPlayer="Dono",
                             resources=[0, 0, 0, 0, 900]))
    v, vii = db_manager.farm_get("100"), db_manager.farm_get("200")
    assert (v["total_loot"], v["loot_returns"]) == (157000, 2)
    assert (vii["total_loot"], vii["loot_returns"]) == (900, 1)
    assert {t["target_city_id"]: t["total_loot"] for t in db_manager.farm_list()} == \
        {"100": 157000, "200": 900}


def test_waiting_on_spies_sent_earlier_is_not_a_stuck_round(monkeypatch):
    """Re-arming parked spies defers to a mission already in flight — one dispatched BEFORE
    this round began. That wait used to be read as "the spy never left" and the round was
    restarted every ~25 minutes (Target 3, 15/11)."""
    import espionage_manager as em
    now = int(time.time())
    missions = [{"state": "TRAVELING", "targetCityId": "100", "dispatchedAt": now - 2 * 3600}]
    monkeypatch.setattr(em, "_load_missions", lambda: {"missions": missions})
    t = {"target_city_id": "100", "spy_dispatched_at": now - fm._SPY_STUCK_GRACE - 60}
    assert fm._spy_is_stuck(t, now) is False
    missions[0]["state"] = "FAILED"
    assert fm._spy_is_stuck(t, now) is True


# ── Repeated empty returns: stop sending waves the scouts cannot explain ─────────

def _empty_return_setup(tmp_path, now, earlier_returns):
    """Target in ATTACKING whose wave just came home empty; `earlier_returns` are the totals
    of the previous returns, newest first."""
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "targetPlayer": "J"})
    db_manager.farm_update("100", {"state": "ATTACKING", "attack_return_at": now - 10,
                                   "last_attack_at": now - 7200, "is_fleet_target": 1,
                                   "swept_at": now - 7300})
    db_manager.log_attack({"ts": now - 7100, "originCity": "Home", "targetCity": "Alvo",
                           "targetCityId": "100", "missionType": "army", "source": "farm",
                           "units": {"s303": 10}, "transporters": 20, "success": True})
    for i, total in enumerate(reversed(earlier_returns)):
        db_manager.log_loot({"ts": now - 90000 + i * 10000, "fromCity": "Alvo", "fromCityId": "100",
                             "fromPlayer": "J", "resources": [total, 0, 0, 0, 0],
                             "returnKey": f"old{i}"})
    db_manager.log_loot({"ts": now - 20, "fromCity": "Alvo", "fromCityId": "100",
                         "fromPlayer": "J", "resources": [0, 0, 0, 0, 0], "returnKey": "last"})


def test_second_empty_return_in_a_row_pauses_the_target(monkeypatch, tmp_path):
    """Two waves in a row came home empty although each followed a clean full sweep (16/11):
    whatever turns the troops back is something the scouts do not see. Stop and tell the
    user instead of sending a third 4-hour wave."""
    now = int(time.time())
    _empty_return_setup(tmp_path, now, earlier_returns=[0, 150000])
    added = _common_patches(monkeypatch, tmp_path)
    paused = []
    import telegram_notifier
    monkeypatch.setattr(telegram_notifier, "notify_farm_empty_returns",
                        lambda *a, **k: paused.append(a), raising=False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["enabled"] == 0 and t["state"] == "IDLE"
    assert t["swept_at"] == 0 and t["next_action"] == "spy"     # nothing direct if re-enabled
    assert added == []
    assert len(paused) == 1


def test_first_empty_return_only_forces_a_full_sweep(monkeypatch, tmp_path):
    now = int(time.time())
    _empty_return_setup(tmp_path, now, earlier_returns=[150000, 0])   # last one before was good
    _common_patches(monkeypatch, tmp_path)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("100")
    assert t["enabled"] == 1 and t["is_fleet_target"] == 1 and t["next_action"] == "spy"


def test_empty_return_strikes_zero_never_pauses(monkeypatch, tmp_path):
    now = int(time.time())
    _empty_return_setup(tmp_path, now, earlier_returns=[0, 0, 0])
    _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_empty_return_strikes", lambda: 0)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    assert db_manager.farm_get("100")["enabled"] == 1


# ── Port held by another player's fleet (ATHLÉTICO 16/11) ───────────────────────
# City entry exactly as the island view returned it (names changed).
_BLOCKED_CITY = {
    "type": "city", "name": "PORTO ALVO", "id": 29717, "level": 34, "ownerId": "1",
    "ownerName": "DONO", "state": "inactive", "viewAble": 2,
    "infos": {"fleetAction": {"id": "100844", "name": "Terceiro[TAG]",
                              "tooltip": "Este porto de PORTO ALVO está bloqueado pelo jogador "
                                         "Terceiro[TAG]", "color": "foreignBlocker"}},
}


def _island_session(monkeypatch, city):
    import ikabot.helpers.getJson as gj
    monkeypatch.setattr(gj, "getIsland", lambda html: {"cities": [city]}, raising=False)

    class S:
        def get(self, url):
            return ""
    return S()


def test_foreign_port_blocker_read_from_island_city():
    assert fm._foreign_port_blocker(_BLOCKED_CITY) == "Terceiro[TAG]"
    assert fm._foreign_port_blocker({"id": 1, "state": "inactive"}) is None
    assert fm._foreign_port_blocker({"infos": {"armyAction": "fight"}}) is None
    own = {"infos": {"fleetAction": {"id": "9", "name": "Eu", "color": "ownBlocker"}}}
    assert fm._foreign_port_blocker(own) is None


def test_confirm_inactive_reports_blocked_port(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    _common_patches(monkeypatch, tmp_path)
    s = _island_session(monkeypatch, _BLOCKED_CITY)
    t = {"target_city_id": "29717", "island_id": "857", "target_city_name": "PORTO ALVO"}
    assert fm._confirm_inactive(s, t) == "blocked"
    assert fm._port_blockers["29717"] == "Terceiro[TAG]"
    # blockade lifted → farmable again, blocker forgotten
    fm._inactive_memo.clear()
    free = {k: v for k, v in _BLOCKED_CITY.items() if k != "infos"}
    assert fm._confirm_inactive(_island_session(monkeypatch, free), t) is True
    assert "29717" not in fm._port_blockers


def test_blocked_port_is_skipped_without_scout_or_raid(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "29717", "targetCityName": "PORTO ALVO", "islandX": 52,
                         "islandY": 30, "islandId": "857", "minLoot": 30000})
    db_manager.farm_update("29717", {"next_run_at": 0, "last_loot": 500000})
    added = _common_patches(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: "blocked")
    monkeypatch.setitem(fm._port_blockers, "29717", "Terceiro[TAG]")
    before = int(time.time())

    fm.process_farm_targets(session=object(), in_active_hours=True)

    t = db_manager.farm_get("29717")
    assert t["state"] == "IDLE"
    assert t["next_run_at"] >= before + fm._BLOCKED_SKIP_SECS
    assert added == []          # nothing queued: no spies, no waves


def test_blocked_port_is_recorded_for_the_dashboard(monkeypatch, tmp_path):
    _setup_db(tmp_path)
    _common_patches(monkeypatch, tmp_path)
    path = tmp_path / "farm_port_blocked.json"
    monkeypatch.setattr(fm, "_PORT_BLOCKED_PATH", str(path))
    t = {"target_city_id": "29717", "island_id": "857", "target_city_name": "PORTO ALVO"}
    fm._confirm_inactive(_island_session(monkeypatch, _BLOCKED_CITY), t)
    assert json.load(open(path))["29717"]["blocker"] == "Terceiro[TAG]"
    fm._inactive_memo.clear()
    free = {k: v for k, v in _BLOCKED_CITY.items() if k != "infos"}
    fm._confirm_inactive(_island_session(monkeypatch, free), t)
    assert json.load(open(path)) == {}


# ── Spy loadout / sweep economy (25/11) ─────────────────────────────────────────

def _fleet_t(**kw):
    t = {"target_city_id": "100", "is_fleet_target": 1, "swept_at": 1, "mode": "farm",
         "min_loot": 50000}
    t.update(kw)
    return t


def _wh_mission(age_secs, now):
    return [{"targetCityId": "100", "state": "DONE",
             "result": {"success": True, "resources": {"wood": 1}, "reportedAt": now - age_secs}}]


def test_warehouse_scout_needed_rules():
    now = int(time.time())
    fresh = _wh_mission(3600, now)
    # inactive fleet target, rich estimate, recent real reading → garrison only
    assert fm.warehouse_scout_needed(_fleet_t(), fresh, now, 3_000_000, 207_000, 207_000) is False
    # not a fleet target / never swept / loop mode → always read the warehouse
    assert fm.warehouse_scout_needed(_fleet_t(is_fleet_target=0), fresh, now, 3_000_000, None, 0)
    assert fm.warehouse_scout_needed(_fleet_t(swept_at=0), fresh, now, 3_000_000, None, 0)
    assert fm.warehouse_scout_needed(_fleet_t(mode="loop"), fresh, now, 3_000_000, None, 0)
    # estimate near the floor, or under two full waves
    assert fm.warehouse_scout_needed(_fleet_t(), fresh, now, 140_000, None, 0)
    assert fm.warehouse_scout_needed(_fleet_t(), fresh, now, 400_000, None, 207_000)
    # a short return (co-plunderer) or a stale/absent reading
    assert fm.warehouse_scout_needed(_fleet_t(), fresh, now, 3_000_000, 20_000, 207_000)
    assert fm.warehouse_scout_needed(_fleet_t(), _wh_mission(25 * 3600, now), now, 3_000_000, None, 0)
    assert fm.warehouse_scout_needed(_fleet_t(), [], now, 3_000_000, None, 0)


def test_learned_disperse_min_from_observed_return():
    now = int(time.time())
    landed = now - 3600
    t = {"enemy_return_at": landed + 240 * 60, "disperse_min": 240, "last_attack_at": landed - 7200}
    # fleet came back 20 min later than predicted → 260
    assert fm.learned_disperse_min(t, landed + 260 * 60, now) == 260
    # within 5 minutes: no change worth writing
    assert fm.learned_disperse_min(t, landed + 243 * 60, now) is None
    # far off: a different event, not a correction
    assert fm.learned_disperse_min(t, landed + 600 * 60, now) is None
    # no blockade of ours behind the prediction
    assert fm.learned_disperse_min(dict(t, last_attack_at=0), landed + 260 * 60, now) is None
    assert fm.learned_disperse_min(dict(t, enemy_return_at=0), landed + 260 * 60, now) is None


def test_pick_spy_origin_prefers_a_city_that_fields_the_whole_scout():
    own = [{"cityId": "1", "x": 40, "y": 50, "safehousePosition": 3},
           {"cityId": "2", "x": 45, "y": 55, "safehousePosition": 3}]
    counts = {"byCityId": {"1": {"inDefense": 4}, "2": {"inDefense": 30}}}
    target = {"island_x": 40, "island_y": 50}
    assert fm._pick_spy_origin(own, counts, target, want=10)["cityId"] == "2"
    assert fm._pick_spy_origin(own, counts, target, want=4)["cityId"] == "1"


def test_latest_done_report_dates_a_resumed_run_by_its_newest_leg():
    now = int(time.time())
    m = {"state": "DONE", "targetCityId": "100", "originCityId": "1",
         "result": {"resources": {"wood": 1}, "reportedAt": now - 3000},
         "garrisonResult": {"success": True, "troops": {}, "reportedAt": now - 60},
         "garrisonExecutedAt": now - 90}
    assert fm._latest_done_report([m], "100", now - 600) is m


def test_fleet_target_scouts_garrison_only_on_a_known_warehouse(monkeypatch, tmp_path):
    """Inactive fleet target with a rich estimate and a recent real reading: the re-scout skips
    the warehouse (needWarehouse False) and the estimate becomes the scouted value."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 40,
                         "islandY": 50, "islandId": "7"})
    db_manager.farm_update("100", {"next_run_at": 0, "next_action": "spy", "is_fleet_target": 1,
                                   "swept_at": 1, "last_loot": 3_000_000, "last_spy_at": now - 3600})
    missions = [{"targetCityId": "100", "state": "DONE", "originCityId": "9",
                 "result": {"success": True, "resources": {"wood": 3_000_000},
                            "reportedAt": now - 3600}}]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    import espionage_manager as em
    monkeypatch.setattr(em, "reexecute_stationed_spy", lambda *a, **k: False)

    fm.process_farm_targets(session=object(), in_active_hours=True)

    (q, item), = added
    assert q == "spy_dispatch" and item["needWarehouse"] is False and item["needGarrison"]
    assert db_manager.farm_get("100")["state"] == "SPYING"


def test_skipped_warehouse_raids_on_the_estimate(monkeypatch, tmp_path):
    """The SPYING gate takes a garrison-only sweep (warehouse skipped on purpose) with ships in
    port (movements dispensed) as complete, and sizes the raid on the estimate."""
    _setup_db(tmp_path)
    now = int(time.time())
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "islandX": 41,
                         "islandY": 43, "islandId": "7", "minLoot": 50000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": now - 300,
                                   "last_spy_at": now - 300, "is_fleet_target": 1,
                                   "last_loot": 2_500_000})
    missions = [{"state": "DONE", "targetCityId": "100", "originCityId": "1",
                 "needWarehouse": False, "needMovements": True, "result": None,
                 "garrisonResult": {"success": True, "troops": {}, "fleet": {"Navio Reparador": 3},
                                    "reportedAt": now - 60},
                 "garrisonExecutedAt": now - 90,
                 "movementsResult": {"enemyReturnAt": None, "skipped": "shipsInPort"}}]
    _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    t = db_manager.farm_get("100")
    assert t["last_loot"] == 2_500_000            # estimate used, not "0 loot / drained"
    assert t["enabled"] == 1
    assert int(t.get("scout_fail_count") or 0) == 0   # not an incomplete sweep
    assert int(t["swept_at"]) > 1                      # sealed as a complete sweep


def _low_odds_sweep(monkeypatch, tmp_path, decoys_ok):
    _setup_db(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Target 3", "islandX": 41, "islandY": 43,
                         "islandId": "7", "minLoot": 30000, "maxEnemyShips": 0})
    db_manager.farm_update("100", {"state": "SPYING", "swept_at": 1, "spy_dispatched_at": 1000,
                                   "is_fleet_target": 1})
    missions = [{
        "state": "DONE", "targetCityId": "100", "needMovements": True,
        "result": {"resources": {"wood": 4000000, "wine": 1500000}, "reportedAt": 2000},
        "garrisonResult": {"success": True, "troops": {}},
        "movementsResult": None, "movementsSkipped": "low_odds",
    }]
    added = _common_patches(monkeypatch, tmp_path, missions=missions)
    monkeypatch.setattr(fm, "_confirm_inactive", lambda s, t: True)
    monkeypatch.setattr(fm, "_movements_decoys_ok", lambda c: decoys_ok)
    fm.process_farm_targets(session=object(), in_active_hours=True)
    return added


def test_low_odds_movements_without_decoys_anywhere_skips_the_round(monkeypatch, tmp_path):
    """Movements held back on poor odds and no city can pay its decoys: re-scouting in minutes
    would roll the same odds — skip the round at once."""
    added = _low_odds_sweep(monkeypatch, tmp_path, decoys_ok=False)
    t = db_manager.farm_get("100")
    assert added == [] and t["state"] == "IDLE"
    assert t["scout_fail_count"] == 0 and t["scout_fail_rounds"] == 1


def test_low_odds_movements_rescouts_when_a_city_can_pay_decoys(monkeypatch, tmp_path):
    added = _low_odds_sweep(monkeypatch, tmp_path, decoys_ok=True)
    t = db_manager.farm_get("100")
    assert added == [] and t["state"] == "IDLE" and t["scout_fail_count"] == 1


def test_pick_spy_origin_prefers_a_city_that_pays_movement_decoys(monkeypatch):
    own = [{"cityId": "1", "name": "Near", "safehousePosition": 3, "x": 10, "y": 10},
           {"cityId": "2", "name": "Sulfur", "safehousePosition": 3, "x": 20, "y": 20}]
    counts = {"byCityId": {"1": {"inDefense": 20}, "2": {"inDefense": 20}}}
    monkeypatch.setattr(fm, "_movements_decoys_ok", lambda c: c["cityId"] == "2")
    target = {"island_x": 10, "island_y": 10}
    assert fm._pick_spy_origin(own, counts, target, want=10)["cityId"] == "1"
    assert fm._pick_spy_origin(own, counts, target, want=10, need_movements=True)["cityId"] == "2"
    # Fielding the whole scout still comes first.
    counts["byCityId"]["2"]["inDefense"] = 3
    assert fm._pick_spy_origin(own, counts, target, want=10, need_movements=True)["cityId"] == "1"
