"""
A farm target whose owner is active again is paused, not dropped: every idle target of the
same player is paused at once (no extra island views), and the farm switches them back on by
itself once a world scan READ the owner as inactive after the pause — as a first contact.
"""
import json
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if "telegram_notifier" not in sys.modules:
    sys.modules["telegram_notifier"] = types.ModuleType("telegram_notifier")

import pytest

import db_manager
import farm_manager as fm


@pytest.fixture
def env(tmp_path, monkeypatch):
    from conftest import setup_db
    setup_db(tmp_path, "farm.db")
    monkeypatch.setattr(fm, "LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(fm, "_PLAYER_ACTIVE_PATH", str(tmp_path / "farm_player_active.json"))
    monkeypatch.setattr(fm, "_paused_active", set())
    monkeypatch.setattr(fm, "_inactive_memo", {})
    sent = []
    tg = sys.modules["telegram_notifier"]
    monkeypatch.setattr(tg, "notify_farm_active",
                        lambda target, player: sent.append(("active", target, player)), raising=False)
    monkeypatch.setattr(tg, "notify_farm_reactivated",
                        lambda target, player: sent.append(("back", target, player)), raising=False)
    for cid, name, player in [("101", "Town-A", "PlayerOne"), ("102", "Town-B", "PlayerOne"),
                              ("103", "Town-C", "PlayerOne"), ("201", "Other", "PlayerTwo")]:
        db_manager.farm_add({"targetCityId": cid, "targetCityName": name, "targetPlayer": player,
                             "islandId": "7", "islandX": 40, "islandY": 50})
    db_manager.farm_update("101", {"swept_at": 1000, "clean_sweeps": 2})
    return types.SimpleNamespace(path=tmp_path, sent=sent)


def _paused_file(env):
    return json.loads((env.path / "farm_player_active.json").read_text())


def _write_scan(env, players):
    (env.path / "world_scan.json").write_text(json.dumps({"lastUpdated": int(time.time()),
                                                         "players": players}))


def test_pauses_every_idle_target_of_the_player(env):
    db_manager.farm_update("103", {"state": "ATTACKING"})     # raid out: left alone

    fm._disable_active_target(db_manager.farm_get("101"))

    t = {x["target_city_id"]: x for x in db_manager.farm_list()}
    assert not t["101"]["enabled"] and not t["102"]["enabled"]
    assert t["103"]["enabled"] and t["103"]["state"] == "ATTACKING"
    assert t["201"]["enabled"]                                # other player untouched
    assert t["101"]["swept_at"] == 0                          # first contact when back
    assert set(_paused_file(env)) == {"101", "102"}
    assert env.sent == [("active", "Town-A, Town-B", "PlayerOne")]   # one alert per player


def test_sibling_paused_this_pass_needs_no_island_view(env):
    fm._disable_active_target(db_manager.farm_get("101"))

    class NoRequests:
        def get(self, *a, **k):
            raise AssertionError("no island view for a target already paused")

    stale_row = dict(db_manager.farm_get("102"), enabled=True)
    assert fm._confirm_inactive(NoRequests(), stale_row) is False
    fm._disable_active_target(stale_row)                      # no second alert / log
    assert len(env.sent) == 1


def test_reactivated_when_scan_reads_owner_inactive_after_pause(env):
    fm._disable_active_target(db_manager.farm_get("101"))
    since = _paused_file(env)["101"]["since"]
    _write_scan(env, [{"cityId": "101", "state": "inactive", "seenAt": since + 60},
                      {"cityId": "102", "state": "inactive", "seenAt": since + 60}])

    fm._reactivate_returned_targets()

    t = db_manager.farm_get("101")
    assert t["enabled"] and t["state"] == "IDLE" and t["swept_at"] == 0
    assert t["next_action"] == "spy"
    assert set(_paused_file(env)) == {"103"}                  # not re-read yet: stays paused
    assert not db_manager.farm_get("103")["enabled"]
    assert ("back", "Town-A, Town-B", "PlayerOne") in env.sent


@pytest.mark.parametrize("entry", [
    {"cityId": "101", "state": "inactive"},                    # carried forward, never re-read
    {"cityId": "101", "state": "inactive", "seenAt": 1},       # read before the pause
    {"cityId": "101", "state": "vacation", "seenAt": 2 ** 31},  # vacation: still not farmable
])
def test_stays_paused_without_a_fresh_inactive_read(env, entry):
    fm._disable_active_target(db_manager.farm_get("101"))
    _write_scan(env, [entry])

    fm._reactivate_returned_targets()

    assert not db_manager.farm_get("101")["enabled"]
    assert "101" in _paused_file(env)


def test_manual_switch_on_or_removal_clears_the_entry(env):
    fm._disable_active_target(db_manager.farm_get("101"))
    db_manager.farm_update("101", {"enabled": 1})             # switched back on by hand
    db_manager.farm_remove("102")                             # removed from the farm

    fm._reactivate_returned_targets()

    assert set(_paused_file(env)) == {"103"}
    assert db_manager.farm_get("101")["enabled"]


def test_scan_entries_carry_the_read_time():
    import scan_collector as sc

    class FakeSession:
        def get(self, *a, **k):
            return ""

    island = {"name": "Isle", "cities": [
        {"type": "city", "state": "inactive", "ownerName": "PlayerOne", "ownerId": "5",
         "id": "101", "name": "Town-A"}]}
    orig = sc.getIsland
    sc.getIsland = lambda html: island
    try:
        before = int(time.time())
        _, players = sc._scan_one_island(FakeSession(), "7", 40, 50, [], 0)
    finally:
        sc.getIsland = orig
    assert players[0]["seenAt"] >= before
