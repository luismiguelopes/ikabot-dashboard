"""
Tests for the farm ship reservation: internal logistics must leave enough trade ships
free for any imminent farm raid. Run with: python -m pytest tests/ -v
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import farm_manager as fm


def _setup(monkeypatch, tmp_path, targets, queue=None, settings=None):
    settings = settings if settings is not None else {}
    path = tmp_path / "farm_settings.json"
    with open(path, "w") as f:
        json.dump(settings, f)
    monkeypatch.setattr(fm, "FARM_SETTINGS_PATH", str(path))
    # _enabled_targets / _pending_plunder_transporters import db_manager lazily
    import db_manager
    monkeypatch.setattr(db_manager, "farm_list", lambda: targets)
    monkeypatch.setattr(db_manager, "queue_items", lambda q: (queue or []) if q == "attack" else [])


def test_no_targets_no_queue(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, [])
    assert fm.farm_ship_reserve() == 0


def test_due_target_reserves_its_transporters(monkeypatch, tmp_path):
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [
        {"enabled": True, "state": "IDLE", "next_run_at": now - 10, "last_transporters": 7},
    ])
    assert fm.farm_ship_reserve(now) == 7


def test_attacking_target_not_reserved(monkeypatch, tmp_path):
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [
        {"enabled": True, "state": "ATTACKING", "next_run_at": now - 10, "last_transporters": 9},
    ])
    assert fm.farm_ship_reserve(now) == 0   # ships already out on the raid


def test_future_target_beyond_horizon_not_reserved(monkeypatch, tmp_path):
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [
        {"enabled": True, "state": "IDLE",
         "next_run_at": now + 3 * 3600, "last_transporters": 5},
    ])
    assert fm.farm_ship_reserve(now) == 0   # due in 3h, horizon is 45 min


def test_unknown_transporters_uses_floor(monkeypatch, tmp_path):
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [
        {"enabled": True, "state": "IDLE", "next_run_at": now - 10, "last_transporters": 0},
    ])
    assert fm.farm_ship_reserve(now) == fm._MIN_RESERVE_PER_TARGET


def test_pending_plunder_counted(monkeypatch, tmp_path):
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [], queue=[
        {"missionType": "army", "transporters": 4, "dispatchAfter": now},
        {"missionType": "fleet", "transporters": 0, "dispatchAfter": now},   # no ships
        {"missionType": "army", "transporters": 6, "dispatchAfter": now + 10 * 3600},  # too far
    ])
    assert fm.farm_ship_reserve(now) == 4


def test_disabled_setting_returns_zero(monkeypatch, tmp_path):
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [
        {"enabled": True, "state": "IDLE", "next_run_at": now - 10, "last_transporters": 7},
    ], settings={"shipReserveEnabled": False})
    assert fm.farm_ship_reserve(now) == 0


def test_apply_ship_reserve_caps_and_floors(monkeypatch, tmp_path):
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [
        {"enabled": True, "state": "IDLE", "next_run_at": now - 10, "last_transporters": 5},
    ])
    # 8 available, 5 reserved → 3 usable
    assert fm.apply_ship_reserve(8, "test", now) == 3
    # reserve exceeds availability → never negative
    assert fm.apply_ship_reserve(3, "test", now) == 0


def test_reserve_is_bounded_by_free_attack_slots(monkeypatch, tmp_path):
    """P13.19: only as many raids as there are free slots can leave. One raid is out, so one
    slot is free → reserve the largest single need, not the sum of everything waiting."""
    now = int(time.time())
    _setup(monkeypatch, tmp_path, [
        {"enabled": True, "state": "IDLE", "next_run_at": now - 10, "last_transporters": 3},
        {"enabled": True, "state": "IDLE", "next_run_at": now + 20 * 60, "last_transporters": 2},
        {"enabled": True, "state": "ATTACKING", "next_run_at": now, "last_transporters": 9},
    ])
    assert fm.farm_ship_reserve(now) == 3


def test_queue_of_overdue_targets_does_not_reserve_the_whole_fleet(monkeypatch, tmp_path):
    now = int(time.time())
    waiting = [{"enabled": True, "state": "IDLE", "next_run_at": now - 3600 * i,
                "last_transporters": 400 + i} for i in range(1, 9)]
    _setup(monkeypatch, tmp_path, waiting)
    assert fm.farm_ship_reserve(now) == 408 + 407          # the two largest, not all eight
    # both slots busy → nothing more can leave; only queued waves still hold ships
    busy = waiting + [{"enabled": True, "state": "ATTACKING", "next_run_at": now,
                       "last_transporters": 9}] * fm._MAX_CONCURRENT_FARM
    _setup(monkeypatch, tmp_path, busy,
           queue=[{"missionType": "army", "transporters": 50, "dispatchAfter": now}])
    assert fm.farm_ship_reserve(now) == 50


# ── Raids starved of ships by the wine buyer (27/12) ─────────────────────────

def _fleet(monkeypatch, tmp_path, targets, movements=(), total=323, capacity=620):
    _setup(monkeypatch, tmp_path, targets)
    (tmp_path / "statusSummary.json").write_text(
        json.dumps({"ships": {"available": 145, "total": total}, "shipCapacity": capacity}))
    (tmp_path / "movements.json").write_text(json.dumps(list(movements)))
    monkeypatch.setattr(fm, "LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(fm, "MOVEMENTS_PATH", str(tmp_path / "movements.json"))
    monkeypatch.setattr(fm, "per_raid_loot_cap", lambda now=None: 300_000)
    monkeypatch.setattr(fm, "_returned_since_scout", lambda t: 0)


def _held(now, **over):
    return dict({"enabled": True, "state": "IDLE", "next_action": "attack", "next_run_at": now - 10,
                 "last_transporters": 2, "last_loot": 900_000, "target_city_id": "1",
                 "target_city_name": "target A", "target_player": "PlayerOne"}, **over)


def test_reserve_covers_what_the_raid_needs_to_leave(monkeypatch, tmp_path):
    now = int(time.time())
    _fleet(monkeypatch, tmp_path, [_held(now)])
    assert fm.farm_ship_reserve(now) == 162          # half of 323, not the 2 of the last raid
    assert fm.apply_ship_reserve(145, "wine-buy", now) == 0


def test_a_held_raid_keeps_its_ships_until_the_fleet_is_back(monkeypatch, tmp_path):
    now = int(time.time())
    later = now + 3 * 3600                           # far beyond the reserve horizon
    _fleet(monkeypatch, tmp_path, [_held(now, next_run_at=later)])
    assert fm.farm_ship_reserve(now) == 162
    # a held raid asks only for what lets it leave, not for the last raid's whole convoy
    _fleet(monkeypatch, tmp_path, [_held(now, next_run_at=later, last_transporters=300)])
    assert fm.farm_ship_reserve(now) == 162
    # waiting for a scout, hours away: nothing is ready to leave
    _fleet(monkeypatch, tmp_path, [_held(now, next_run_at=later, next_action="spy")])
    assert fm.farm_ship_reserve(now) == 0


def test_small_warehouse_reserves_little(monkeypatch, tmp_path):
    now = int(time.time())
    _fleet(monkeypatch, tmp_path, [_held(now, last_loot=62_000)])
    assert fm.farm_ship_reserve(now) == 50           # 100 ships wanted, half may leave


def test_reserve_falls_back_when_fleet_or_capacity_is_unknown(monkeypatch, tmp_path):
    now = int(time.time())
    _fleet(monkeypatch, tmp_path, [_held(now)], total=0)
    assert fm.farm_ship_reserve(now) == 2
    _fleet(monkeypatch, tmp_path, [_held(now)], capacity=0)
    assert fm.farm_ship_reserve(now) == 2


def _own(direction, secs, now, cls="trade", own=True):
    return {"isOwn": own, "direction": direction, "arrivalTime": now + secs, "missionClass": cls,
            "origin": "Homeport (PlayerTwo)", "destination": "Dryport (PlayerThree)",
            "originCityId": "50", "targetCityId": "60"}


def test_retry_waits_for_any_own_fleet_coming_home(monkeypatch, tmp_path):
    now = int(time.time())
    _fleet(monkeypatch, tmp_path, [], [_own("->", 60, now), _own("<-", 5, now, own=False),
                                       _own("<-", 10_000, now), _own("<-", 7_000, now)])
    assert now + 7_030 <= fm._ships_back_eta(_held(now), now) <= now + 7_090


def test_own_raid_on_the_target_still_comes_first(monkeypatch, tmp_path):
    now = int(time.time())
    raid = dict(_own("<-", 9_000, now, cls="plunder"), targetCityId="1",
                destination="target A (PlayerOne)")
    _fleet(monkeypatch, tmp_path, [], [_own("<-", 7_000, now), raid])
    assert now + 9_030 <= fm._ships_back_eta(_held(now), now) <= now + 9_090


def test_retry_with_no_known_return_uses_the_wide_window(monkeypatch, tmp_path):
    now = int(time.time())
    _fleet(monkeypatch, tmp_path, [], [_own("->", 60, now)])
    low, high = fm._SHIPS_UNKNOWN_BACKOFF_RANGE
    for _ in range(50):
        assert now + low <= fm._ships_back_eta(_held(now), now) <= now + high
