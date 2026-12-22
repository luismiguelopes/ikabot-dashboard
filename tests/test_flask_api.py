"""
P6.12: tests for the Flask API (ikabot_gui/app.py) — the endpoints whose logic lives in
the Flask layer itself (thresholds, settings merge, marks, activity aggregation, farm
unignore, SPA serving). Uses app.test_client() with every file path pointed at tmp.
"""
import json
import os
import sys
import time
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

# Stub telegram_notifier before anything imports it
_tg_stub = types.ModuleType("telegram_notifier")
sys.modules.setdefault("telegram_notifier", _tg_stub)

# Import the REAL shared modules (bot/) before ikabot_gui/ goes first on sys.path: that dir
# holds 0-byte db_manager.py / telegram_notifier.py / settings_registry.py files (docker
# bind-mount targets — the compose file mounts bot/<module>.py over them in the dashboard
# container), and the sys.modules cache is what keeps app.py's own imports bound to the real
# modules. Without settings_registry here, this file failed when run on its own (#49): only
# the full suite, where another test imports it first, hid the empty placeholder.
import db_manager
import settings_registry
from conftest import setup_db

sys.path.insert(0, os.path.join(_ROOT, "ikabot_gui"))
import app as flask_app

# A placeholder slipping through again would fail every test below with an unrelated error.
assert hasattr(settings_registry, "SPECS"), "test_flask_api imported an empty placeholder module"


def _client(monkeypatch, tmp_path):
    """Point every path constant the tested endpoints use at tmp, plus a fresh DB."""
    setup_db(tmp_path)
    monkeypatch.setattr(flask_app, "_db", db_manager)
    monkeypatch.setattr(flask_app, "LOGS_DIR", str(tmp_path))
    for const in ("ALERT_THRESHOLDS_PATH", "ESPIONAGE_SETTINGS_PATH",
                  "WORLD_SCAN_JSON_PATH", "WORLD_SCAN_SETTINGS_PATH",
                  "TRAVEL_CALIBRATION_PATH", "SPY_MISSIONS_PATH"):
        monkeypatch.setattr(flask_app, const,
                            str(tmp_path / os.path.basename(getattr(flask_app, const))))
    flask_app.app.config["TESTING"] = True
    return flask_app.app.test_client()


# ── /api/alert-thresholds (P6.4) ─────────────────────────────────────────────

def test_alert_thresholds_defaults_then_roundtrip(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    d = c.get("/api/alert-thresholds").get_json()
    assert d["configured"] is False and d["wineWarning"] == 8

    c.post("/api/alert-thresholds", json={"wineWarning": 15, "wineCritical": 3,
                                          "storageWarning": 90})
    d = c.get("/api/alert-thresholds").get_json()
    assert d["configured"] is True
    assert (d["wineWarning"], d["wineCritical"], d["storageWarning"]) == (15, 3, 90)


def test_alert_thresholds_bad_values_fall_back(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    c.post("/api/alert-thresholds", json={"wineWarning": "abc", "storageWarning": -5})
    d = c.get("/api/alert-thresholds").get_json()
    assert d["wineWarning"] == 8        # unparsable → default
    assert d["storageWarning"] == 0     # negative → clamped


# ── /api/espionage/settings (minLootTotal moved here on auto-attack retirement) ──

def test_espionage_settings_roundtrip_with_min_loot(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    d = c.get("/api/espionage/settings").get_json()
    assert d["minLootTotal"] == 50000   # default present even without a file

    c.post("/api/espionage/settings", json={"garrisonThresholdTotal": 12000,
                                            "minLootTotal": 60000})
    d = c.get("/api/espionage/settings").get_json()
    assert d["garrisonThresholdTotal"] == 12000 and d["minLootTotal"] == 60000

    # partial POST must not clobber the other key
    c.post("/api/espionage/settings", json={"garrisonThresholdTotal": 15000})
    d = c.get("/api/espionage/settings").get_json()
    assert d["garrisonThresholdTotal"] == 15000 and d["minLootTotal"] == 60000


def test_espionage_loadout_settings_saved_apart_and_clamped(monkeypatch, tmp_path):
    """The decoy card posts only its own keys; the thresholds card's values stay, and the
    registry limits apply (success 50-99, decoys 0-10)."""
    c = _client(monkeypatch, tmp_path)
    d = c.get("/api/espionage/settings").get_json()
    assert d["spyTargetSuccess"] == 90 and d["spyMaxDecoys"] == 2
    c.post("/api/espionage/settings", json={"garrisonThresholdTotal": 15000})
    r = c.post("/api/espionage/settings", json={"spyTargetSuccess": 95, "spyMaxDecoys": 0}).get_json()
    assert r["settings"]["spyTargetSuccess"] == 95 and r["settings"]["spyMaxDecoys"] == 0
    assert r["settings"]["garrisonThresholdTotal"] == 15000
    d = c.post("/api/espionage/settings", json={"spyTargetSuccess": 150,
                                                "spyMaxDecoys": 50}).get_json()["settings"]
    assert d["spyTargetSuccess"] <= 99 and d["spyMaxDecoys"] <= 10


# ── /api/travel-calibration (P6.7) ───────────────────────────────────────────

def test_travel_calibration_empty_then_served(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    assert c.get("/api/travel-calibration").get_json() == {}
    (tmp_path / "travel_calibration.json").write_text(
        json.dumps({"troop": {"ratio": 0.85, "samples": 4}}))
    d = c.get("/api/travel-calibration").get_json()
    assert d["troop"]["ratio"] == 0.85


# ── /api/activity (P6.8) ─────────────────────────────────────────────────────

def test_activity_aggregates_queues_flags_and_log(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    db_manager.queue_add("attack", {"targetCityName": "Alvo", "queuedAt": 111,
                                    "dispatchAfter": int(time.time()) + 600})
    (tmp_path / ".force_world_scan").touch()
    db_manager.log_attack({"originCity": "Base", "targetCity": "Alvo",
                           "targetPlayer": "X", "missionType": "army",
                           "source": "manual", "units": {}, "success": True})
    d = c.get("/api/activity").get_json()
    assert [p["label"] for p in d["pending"]] == ["Alvo"]
    assert [f["kind"] for f in d["flags"]] == ["world_scan"]
    assert d["recent"][0]["target_city"] == "Alvo" and d["recent"][0]["success"] is True


# ── /api/world-scan/mark + farm re-enable unignore ───────────────────────────

def _seed_scan(tmp_path, city_id="100", player_id="77", x=40, y=50):
    scan = {"players": [{"playerId": player_id, "cityId": city_id, "playerName": "P",
                         "cityName": "C", "islandX": x, "islandY": y,
                         "state": "inactive"}]}
    (tmp_path / "world_scan.json").write_text(json.dumps(scan))


def test_mark_post_saves_to_db(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    r = c.post("/api/world-scan/mark", json={"playerId": "77", "islandX": 40,
                                             "islandY": 50, "status": "ignorar",
                                             "note": "teste"})
    assert r.get_json()["ok"] is True
    assert db_manager.get_all_marks()["77_40_50"]["status"] == "ignorar"


def _scan_two_cities(tmp_path):
    """One owner with two cities on the same island."""
    (tmp_path / "world_scan.json").write_text(json.dumps({"players": [
        {"playerId": "77", "cityId": cid, "playerName": "P", "cityName": name,
         "islandX": 40, "islandY": 50, "state": "inactive"}
        for cid, name in (("100", "Poor"), ("101", "Rich"))]}))


def _marks(c):
    return {p["cityId"]: p["mark"] for p in c.get("/api/world-scan").get_json()["players"]}


def test_ignoring_a_city_leaves_its_neighbours_alone(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _scan_two_cities(tmp_path)
    body = {"playerId": "77", "cityId": "100", "islandX": 40, "islandY": 50}
    assert c.post("/api/world-scan/mark", json={**body, "status": "ignorar"}).get_json()["count"] == 1
    assert _marks(c) == {"100": "ignorar", "101": "novo"}
    # each city counts its own strikes
    assert c.post("/api/world-scan/mark", json={**body, "cityId": "101",
                                                "status": "ignorar"}).get_json()["count"] == 1
    c.post("/api/world-scan/mark", json={**body, "status": "novo"})
    assert _marks(c) == {"100": "novo", "101": "ignorar"}


def test_old_island_ignore_only_counts_for_a_lone_city(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    db_manager.save_mark("77_40_50", "77", "40", "50", "ignorar", "below the threshold")
    _scan_two_cities(tmp_path)
    assert _marks(c) == {"100": "novo", "101": "novo"}      # which one was it? ask again
    _seed_scan(tmp_path)
    assert _marks(c) == {"100": "ignorar"}
    c.post("/api/world-scan/mark", json={"playerId": "77", "cityId": "100", "islandX": 40,
                                         "islandY": 50, "status": "novo"})
    assert _marks(c) == {"100": "novo"}
    assert db_manager.get_all_marks()["77_40_50"]["status"] == "novo"


def test_island_target_mark_and_notes_still_reach_every_city(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _scan_two_cities(tmp_path)
    db_manager.save_mark("77_40_50", "77", "40", "50", "alvo", "")
    c.post("/api/world-scan/action", json={"playerId": "77", "islandX": 40, "islandY": 50, "text": "hi"})
    c.post("/api/world-scan/mark", json={"playerId": "77", "cityId": "100", "islandX": 40,
                                         "islandY": 50, "status": "visto"})
    assert _marks(c) == {"100": "visto", "101": "alvo"}
    players = c.get("/api/world-scan").get_json()["players"]
    assert [[a["text"] for a in p["markActions"]] for p in players] == [["hi"], ["hi"]]


def test_farm_reenable_clears_ignore_mark(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _seed_scan(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "C",
                         "islandX": 40, "islandY": 50, "islandId": "7"})
    db_manager.farm_update("100", {"enabled": 0})
    db_manager.save_mark("77_40_50", "77", "40", "50", "ignorar", "Drenado pelo farm")

    r = c.post("/api/farm/update", json={"targetCityId": "100", "enabled": True})
    assert r.get_json()["ok"] is True
    assert db_manager.get_all_marks()["77_40_50"]["status"] == "novo"
    assert db_manager.farm_get("100")["enabled"] is True


def test_farm_reenable_keeps_other_marks(monkeypatch, tmp_path):
    """Only 'ignorar' marks are cleared — an 'alvo' mark must survive a re-enable."""
    c = _client(monkeypatch, tmp_path)
    _seed_scan(tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "C",
                         "islandX": 40, "islandY": 50, "islandId": "7"})
    db_manager.save_mark("77_40_50", "77", "40", "50", "alvo", "importante")
    c.post("/api/farm/update", json={"targetCityId": "100", "enabled": True})
    assert db_manager.get_all_marks()["77_40_50"]["status"] == "alvo"


# ── SPA serving (P6.11) ──────────────────────────────────────────────────────

def test_spa_serving_and_fallback(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>SPA</html>")
    (dist / "app.js").write_text("js")
    monkeypatch.setattr(flask_app, "FRONTEND_DIST", str(dist))

    assert b"SPA" in c.get("/").data
    assert c.get("/app.js").data == b"js"
    assert b"SPA" in c.get("/mundo").data            # SPA route → index fallback
    assert c.get("/api/nao-existe").status_code == 404


# ── /api/farm/add: seed intel from existing MundoPage report (ranking fix) ───────

def test_farm_add_seeds_intel_from_existing_report(monkeypatch, tmp_path):
    """A new farm target inherits last_loot from its newest DONE spy report and a
    coordinate-based troop-journey estimate, so the queue ranks it immediately."""
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "spy_missions.json").write_text(json.dumps({"missions": [
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 120000, "marble": 80000}, "reportedAt": 100}},
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 50000}, "reportedAt": 200}},
        {"targetCityId": "901", "state": "DONE",
         "result": {"resources": {"wood": 999999}, "reportedAt": 300}},
    ]}))
    (tmp_path / "own_cities.json").write_text(json.dumps([
        {"cityId": 1, "name": "Home", "x": 50, "y": 50},
        {"cityId": 2, "name": "Far",  "x": 10, "y": 10},
    ]))
    r = c.post("/api/farm/add", json={"targetCityId": "900", "targetCityName": "Rico",
                                      "islandX": 53, "islandY": 46})
    assert r.get_json()["ok"] is True
    t = db_manager.farm_get("900")
    assert t["last_loot"] == 50000                       # newest report for THIS city wins
    assert t["last_troop_journey"] == 6000               # closest city (50,50), dist 5 × 1200


def test_farm_readd_keeps_measured_stats(monkeypatch, tmp_path):
    """Re-adding an existing target never overwrites real measured loot/journey."""
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "spy_missions.json").write_text(json.dumps({"missions": [
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 11111}, "reportedAt": 100}},
    ]}))
    (tmp_path / "own_cities.json").write_text(json.dumps([{"cityId": 1, "x": 50, "y": 50}]))
    c.post("/api/farm/add", json={"targetCityId": "900", "islandX": 53, "islandY": 46})
    db_manager.farm_update("900", {"last_loot": 777777, "last_troop_journey": 1234})

    c.post("/api/farm/add", json={"targetCityId": "900", "islandX": 53, "islandY": 46})
    t = db_manager.farm_get("900")
    assert t["last_loot"] == 777777
    assert t["last_troop_journey"] == 1234


def _add_with_reports(c, tmp_path, missions):
    (tmp_path / "spy_missions.json").write_text(json.dumps({"missions": missions}))
    (tmp_path / "own_cities.json").write_text(json.dumps([{"cityId": 1, "x": 50, "y": 50}]))
    return c.post("/api/farm/add", json={"targetCityId": "900", "targetCityName": "T",
                                         "islandX": 53, "islandY": 46})


def test_farm_add_seeds_loot_but_never_seals_clean_port(monkeypatch, tmp_path):
    """P12.2: a successful garrison read with NO troops + a known loot figure seeds the loot
    (for ranking) but must NOT seal the target clean. An old garrison snapshot can read 0 ships
    while a fleet is out at sea and due back, so last_spy_at stays 0 — the farm runs its own
    first live full sweep (garrison + movements) before ever raiding a brand-new target."""
    c = _client(monkeypatch, tmp_path)
    _add_with_reports(c, tmp_path, [
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 300000}, "reportedAt": 100}},
        {"targetCityId": "900", "garrisonExecutedAt": 200,
         "garrisonResult": {"success": True, "troops": {}, "reportedAt": 200}},
    ])
    t = db_manager.farm_get("900")
    assert t["last_loot"] == 300000           # loot IS seeded (ranking)
    assert t["last_spy_at"] == 0              # but NOT sealed → farm does its own live sweep


def test_farm_add_land_only_garrison_not_sealed(monkeypatch, tmp_path):
    """Land units alone are not a fleet, but the seed still never seals clean (P12.2): loot is
    seeded, last_spy_at stays 0 so the farm's own first live sweep decides safety."""
    c = _client(monkeypatch, tmp_path)
    _add_with_reports(c, tmp_path, [
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 90000}, "reportedAt": 100}},
        {"targetCityId": "900", "garrisonExecutedAt": 150,
         "garrisonResult": {"success": True,
                            "troops": {"Hoplita": 300, "Lanceiro": 500}, "reportedAt": 150}},
    ])
    t = db_manager.farm_get("900")
    assert t["last_loot"] == 90000 and t["last_spy_at"] == 0


def test_farm_add_garrison_with_ship_stays_fleet_target(monkeypatch, tmp_path):
    """Any ship in the garrison (even a flee-only lancha) leaves the target to the farm's own
    scout — last_spy_at stays 0 so it is treated as first contact and re-scouted."""
    c = _client(monkeypatch, tmp_path)
    _add_with_reports(c, tmp_path, [
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 90000}, "reportedAt": 100}},
        {"targetCityId": "900", "garrisonExecutedAt": 150,
         "garrisonResult": {"success": True,
                            "troops": {"Lancha rápida": 2}, "reportedAt": 150}},
    ])
    assert db_manager.farm_get("900")["last_spy_at"] == 0


def test_farm_add_combat_ship_not_seeded(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _add_with_reports(c, tmp_path, [
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 90000}, "reportedAt": 100}},
        {"targetCityId": "900", "garrisonExecutedAt": 150,
         "garrisonResult": {"success": True,
                            "troops": {"Trirreme": 3, "Hoplita": 10}, "reportedAt": 150}},
    ])
    assert db_manager.farm_get("900")["last_spy_at"] == 0


def test_farm_add_failed_garrison_not_seeded(monkeypatch, tmp_path):
    """A rejected garrison scout (success=False) carries no fleet intel → not sealed clean."""
    c = _client(monkeypatch, tmp_path)
    _add_with_reports(c, tmp_path, [
        {"targetCityId": "900", "state": "DONE",
         "result": {"resources": {"wood": 90000}, "reportedAt": 100}},
        {"targetCityId": "900", "garrisonExecutedAt": 150,
         "garrisonResult": {"success": False, "troops": {}, "reportedAt": 150}},
    ])
    assert db_manager.farm_get("900")["last_spy_at"] == 0


def test_farm_add_clean_garrison_without_loot_not_seeded(monkeypatch, tmp_path):
    """No loot figure yet → the farm still needs a warehouse scout, so it is not sealed."""
    c = _client(monkeypatch, tmp_path)
    _add_with_reports(c, tmp_path, [
        {"targetCityId": "900", "garrisonExecutedAt": 150,
         "garrisonResult": {"success": True, "troops": {}, "reportedAt": 150}},
    ])
    assert db_manager.farm_get("900")["last_spy_at"] == 0


def test_seed_naval_keywords_mirror_attack_manager():
    """The gui-side naval keyword list must stay identical to attack_manager's source of
    truth (it cannot import that bot module), so parse the set straight from the source."""
    import ast
    src = os.path.join(_ROOT, "bot", "attack_manager.py")
    with open(src) as f:
        tree = ast.parse(f.read())
    naval = None
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "_NAVAL_UNIT_NAMES" for t in node.targets)):
            naval = ast.literal_eval(node.value)
    assert naval is not None, "_NAVAL_UNIT_NAMES not found in attack_manager.py"
    assert set(flask_app._SEED_NAVAL_KEYWORDS) == set(naval)


# ── Dashboard authentication (B1) ─────────────────────────────────────────────
def test_auth_disabled_is_open(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "AUTH_ENABLED", False)
    assert c.get("/api/auth-status").get_json() == {"enabled": False, "authed": True}
    assert c.get("/api/transport/wine").status_code == 200   # reachable without login


def test_auth_required_blocks_without_login(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "AUTH_ENABLED", True)
    monkeypatch.setattr(flask_app, "DASHBOARD_PASSWORD", "s3cret")
    assert c.get("/api/transport/wine").status_code == 401
    assert c.get("/api/auth-status").get_json() == {"enabled": True, "authed": False}


def test_login_logout_flow(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "AUTH_ENABLED", True)
    monkeypatch.setattr(flask_app, "DASHBOARD_PASSWORD", "s3cret")
    assert c.post("/api/login", json={"password": "nope"}).status_code == 401
    assert c.get("/api/transport/wine").status_code == 401
    assert c.post("/api/login", json={"password": "s3cret"}).status_code == 200
    assert c.get("/api/auth-status").get_json()["authed"] is True
    assert c.get("/api/transport/wine").status_code == 200     # session carried
    assert c.post("/api/logout").status_code == 200
    assert c.get("/api/transport/wine").status_code == 401


# ── /api/world-scan/settings: editable scan radius ───────────────────────────

def test_world_scan_settings_default_radius_from_env(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setenv("WORLD_SCAN_RADIUS", "14")
    d = c.get("/api/world-scan/settings").get_json()
    assert d == {"enabled": True, "radius": 14}


def test_world_scan_settings_radius_roundtrip_and_partial_update(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    assert c.post("/api/world-scan/settings", json={"radius": 18}).status_code == 200
    assert c.get("/api/world-scan/settings").get_json() == {"enabled": True, "radius": 18}
    # Toggling `enabled` must not reset the radius, nor setting the radius re-enable.
    c.post("/api/world-scan/settings", json={"enabled": False})
    d = c.get("/api/world-scan/settings").get_json()
    assert d == {"enabled": False, "radius": 18}
    c.post("/api/world-scan/settings", json={"radius": 7})
    assert c.get("/api/world-scan/settings").get_json() == {"enabled": False, "radius": 7}


def test_world_scan_settings_rejects_bad_radius(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    for bad in (0, -3, 61, "abc", None):
        r = c.post("/api/world-scan/settings", json={"radius": bad})
        assert r.status_code == 400, bad
    assert c.get("/api/world-scan/settings").get_json()["radius"] == flask_app._world_scan_default_radius()


# ── /api/espionage/dispatch: manual scouts read all three legs by default ────

_SPY_BODY = {"originCityId": "1", "targetCityId": "100", "islandId": "7",
             "targetPlayerName": "P", "targetCityName": "Castle", "islandX": 40, "islandY": 50}


def test_manual_spy_dispatch_requests_the_full_sweep_by_default(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    assert c.post("/api/espionage/dispatch", json=_SPY_BODY).status_code == 200
    item = db_manager.queue_items("spy_dispatch")[-1]
    assert item["needGarrison"] is True and item["needMovements"] is True


def test_manual_spy_dispatch_can_opt_out_of_movements(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    c.post("/api/espionage/dispatch", json={**_SPY_BODY, "needMovements": False})
    item = db_manager.queue_items("spy_dispatch")[-1]
    assert item["needMovements"] is False and item["needGarrison"] is True


# ── /api/loot-stats: per player by default, per city with ?by=city ─────────────

def test_loot_stats_endpoint_per_player_and_per_city(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    db_manager.log_loot({"ts": 1, "fromCity": "Castle-V", "fromPlayer": "RxDxR", "resources": [200000, 0, 0, 0, 0], "returnKey": "a"})
    db_manager.log_loot({"ts": 2, "fromCity": "Castle-VIII", "fromPlayer": "RxDxR", "resources": [50000, 0, 0, 0, 0], "returnKey": "b"})
    per_player = c.get("/api/loot-stats").get_json()
    assert len(per_player) == 1 and per_player[0]["total"] == 250000
    per_city = {r["from_city"]: r["total"] for r in c.get("/api/loot-stats?by=city").get_json()}
    assert per_city == {"Castle-V": 200000, "Castle-VIII": 50000}


# ── /api/telegram-settings (F15: Discord webhook) ───────────────────────────

def _tg_client(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "TELEGRAM_SETTINGS_PATH", str(tmp_path / "telegram_settings.json"))
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DISCORD_WEBHOOK_URL"):
        monkeypatch.delenv(k, raising=False)
    return c


def test_notify_settings_roundtrip_with_discord(monkeypatch, tmp_path):
    c = _tg_client(monkeypatch, tmp_path)
    hook = "https://discord.com/api/webhooks/123456/abc-DEF_9"
    r = c.post("/api/telegram-settings", json={"botToken": "T", "chatId": "1",
                                               "discordWebhook": f" {hook} "})
    assert r.get_json()["ok"] is True
    d = c.get("/api/telegram-settings").get_json()
    # P13.51: the secrets never travel to the browser — only "is it set" and a short hint
    assert d["botToken"] == "" and d["discordWebhook"] == ""
    assert d["botTokenSet"] is True and d["discordWebhookSet"] is True
    assert d["discordWebhookHint"] == "…EF_9" and d["discordWebhookSource"] == "file"
    assert d["chatId"] == "1" and d["telegramMinLevel"] == "info" and d["digestHour"] == 21
    stored = json.load(open(flask_app.TELEGRAM_SETTINGS_PATH))
    assert stored["botToken"] == "T" and stored["discordWebhook"] == hook
    c.post("/api/telegram-settings", json={"discordWebhook": hook, "telegramMinLevel": "warning",
                                           "discordMinLevel": "bogus"})
    d = c.get("/api/telegram-settings").get_json()
    assert (d["telegramMinLevel"], d["discordMinLevel"]) == ("warning", "activity")


def test_notify_settings_rejects_non_discord_webhook(monkeypatch, tmp_path):
    c = _tg_client(monkeypatch, tmp_path)
    r = c.post("/api/telegram-settings", json={"discordWebhook": "https://evil.example/hook"})
    assert r.status_code == 400
    assert not (tmp_path / "telegram_settings.json").exists()


def test_notify_test_reports_each_channel(monkeypatch, tmp_path):
    c = _tg_client(monkeypatch, tmp_path)
    tg = sys.modules["telegram_notifier"]   # whichever stub another test module registered
    monkeypatch.setattr(tg, "_t", lambda key, **kw: key, raising=False)
    monkeypatch.setattr(tg, "_send",
                        lambda text, level="info", **kw: {"telegram": None, "discord": True},
                        raising=False)
    d = c.post("/api/telegram-settings/test").get_json()
    assert d == {"ok": True, "channels": {"telegram": None, "discord": True}}
    monkeypatch.setattr(tg, "_send",
                        lambda text, level="info", **kw: {"telegram": False, "discord": True})
    assert c.post("/api/telegram-settings/test").get_json()["ok"] is False


def test_notify_settings_sanitises_mutes_and_digest(monkeypatch, tmp_path):
    c = _tg_client(monkeypatch, tmp_path)
    c.post("/api/telegram-settings", json={"telegramMuted": ["spy", "bogus", "farm"],
                                           "discordMuted": "spy", "digest": "weekly",
                                           "digestHour": 99})
    d = c.get("/api/telegram-settings").get_json()
    assert d["telegramMuted"] == ["farm", "spy"] and d["discordMuted"] == []
    assert d["digest"] == "daily" and d["digestHour"] == 23
    c.post("/api/telegram-settings", json={"digest": "off", "digestHour": 0})
    d = c.get("/api/telegram-settings").get_json()
    assert (d["digest"], d["digestHour"]) == ("off", 0)


# ── /api/espionage/spy-build (F14) ──────────────────────────────────────────

def test_spy_build_settings_defaults_roundtrip_and_clamps(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "SPY_BUILD_SETTINGS_PATH", str(tmp_path / "sb.json"))
    d = c.get("/api/espionage/spy-build").get_json()
    assert d["enabled"] is True and d["dryRun"] is True and d["targetPerCity"] == 0
    c.post("/api/espionage/spy-build", json={"dryRun": False, "targetPerCity": 25,
                                             "intervalMinutes": 1, "goldFloor": "x"})
    d = c.get("/api/espionage/spy-build").get_json()
    assert d["dryRun"] is False and d["targetPerCity"] == 25
    assert d["intervalMinutes"] == 15 and d["goldFloor"] == 200000


def test_spy_build_preview_drops_flag(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    assert c.post("/api/espionage/spy-build/preview").get_json()["ok"] is True
    assert (tmp_path / ".force_spy_build").exists()


# ── P13.12 / P13.47: queue actions by item id ───────────────────────────────────

def _queue_with(c, *buildings):
    for b in buildings:
        c.post("/api/building-queue/add", json={"cityName": "Lisboa", "buildingName": b, "targetLevel": 5})
    return c.get("/api/building-queue").get_json()["queues"]["Lisboa"]


def test_queue_items_expose_ids_and_no_internal_snapshot(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    items = _queue_with(c, "Academia", "Porto")
    assert all(isinstance(i["id"], int) for i in items)
    assert "_base" not in c.get("/api/building-queue").get_json()


def test_remove_by_id_hits_the_right_item_on_a_stale_list(monkeypatch, tmp_path):
    """The user sees [Academia, Porto, Museu]; the bot starts Academia and pops it. Clicking
    remove on "Porto" (index 1 on screen) must remove Porto — by index it removed Museu."""
    c = _client(monkeypatch, tmp_path)
    items = _queue_with(c, "Academia", "Porto", "Museu")
    porto = items[1]
    q = db_manager.load_queue()                 # the bot pops the head
    q["queues"]["Lisboa"].pop(0)
    db_manager.save_queue(q)
    r = c.post("/api/building-queue/remove", json={"cityName": "Lisboa", "id": porto["id"]})
    assert r.status_code == 200
    assert [i["building"] for i in r.get_json()["queue"]] == ["Museu"]


def test_action_on_an_item_that_is_gone_is_a_409(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    items = _queue_with(c, "Academia", "Porto")
    c.post("/api/building-queue/remove", json={"cityName": "Lisboa", "id": items[0]["id"]})
    again = c.post("/api/building-queue/remove", json={"cityName": "Lisboa", "id": items[0]["id"]})
    assert again.status_code == 409 and again.get_json()["stale"] is True
    move = c.post("/api/building-queue/reorder", json={"cityName": "Lisboa", "id": items[0]["id"], "delta": 1})
    assert move.status_code == 409


def test_reorder_by_id_and_delta(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    items = _queue_with(c, "Academia", "Porto", "Museu")
    r = c.post("/api/building-queue/reorder", json={"cityName": "Lisboa", "id": items[2]["id"], "delta": -1})
    assert [i["building"] for i in r.get_json()["queue"]] == ["Academia", "Museu", "Porto"]
    assert [i["building"] for i in c.get("/api/building-queue").get_json()["queues"]["Lisboa"]] \
        == ["Academia", "Museu", "Porto"]


# ── P13.11: dashboard spy actions go through the mission store ──────────────────

def test_force_warehouse_rearms_in_the_store_and_keeps_bot_changes(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    db_manager.missions_save({"missions": [
        {"targetCityId": "100", "originCityId": "1", "state": "DONE", "dispatchedAt": 10},
        {"targetCityId": "200", "originCityId": "1", "state": "TRAVELING", "dispatchedAt": 20}]})
    bot = db_manager.missions_load()            # bot holds the list…
    assert c.post("/api/espionage/force-warehouse", json={"cityId": "100"}).status_code == 200
    bot["missions"][1]["state"] = "WAITING_AT_CITY"
    db_manager.missions_save(bot)               # …and saves its stale copy of mission 100
    got = {m["targetCityId"]: m for m in c.get("/api/espionage/missions").get_json()["missions"]}
    assert got["100"]["state"] == "WAITING_AT_CITY"     # the click survived
    assert got["200"]["state"] == "WAITING_AT_CITY"


def test_farm_run_now_is_refused_while_a_raid_is_out(monkeypatch, tmp_path):
    """P13.31: runNow used to force IDLE with troops still sailing."""
    c = _client(monkeypatch, tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "C",
                         "islandX": 40, "islandY": 50, "islandId": "7"})
    db_manager.farm_update("100", {"state": "ATTACKING", "next_run_at": 999})
    r = c.post("/api/farm/update", json={"targetCityId": "100", "runNow": True})
    assert r.status_code == 409
    t = db_manager.farm_get("100")
    assert t["state"] == "ATTACKING" and t["next_run_at"] == 999
    # other edits still go through while the raid is out
    assert c.post("/api/farm/update", json={"targetCityId": "100", "minLoot": 70000}).status_code == 200
    db_manager.farm_update("100", {"state": "SPYING"})
    assert c.post("/api/farm/update", json={"targetCityId": "100", "runNow": True}).status_code == 200
    assert db_manager.farm_get("100")["state"] == "IDLE"


# ── P13.30: one registry for the settings the bot and the dashboard share ────────

def _settings_paths(monkeypatch, tmp_path):
    for const in ("CONSOLIDATE_SETTINGS_PATH", "CONSOLIDATE_STATE_PATH", "WINE_SETTINGS_PATH",
                  "WINE_BUY_SETTINGS_PATH", "SPY_BUILD_SETTINGS_PATH"):
        monkeypatch.setattr(flask_app, const,
                            str(tmp_path / os.path.basename(getattr(flask_app, const))))


def test_saving_consolidation_keeps_the_keys_the_form_does_not_send(monkeypatch, tmp_path):
    """The dashboard's own default dict lacked skipResources / respectDestCap, and every save
    rebuilt the file from it — one click on Save silently re-enabled wine consolidation."""
    c = _client(monkeypatch, tmp_path)
    _settings_paths(monkeypatch, tmp_path)
    with open(flask_app.CONSOLIDATE_SETTINGS_PATH, "w") as f:
        json.dump({"enabled": True, "destCityId": "9", "destCityName": "Polis",
                   "skipResources": ["Wine"], "respectDestCap": False, "intervalHours": 6}, f)
    r = c.post("/api/transport/consolidate",
               json={"enabled": True, "destCityId": "9", "destCityName": "Polis",
                     "intervalHours": 999, "minSendTotal": 2000, "shipType": "both",
                     "ignoreCityIds": [5]})
    assert r.status_code == 200
    saved = json.load(open(flask_app.CONSOLIDATE_SETTINGS_PATH))
    assert saved["skipResources"] == ["Wine"] and saved["respectDestCap"] is False
    assert saved["intervalHours"] == 48 and saved["shipType"] == "both"
    assert saved["ignoreCityIds"] == ["5"]
    # what the bot reads is the same thing
    import transport_manager as tm
    monkeypatch.setattr(tm, "CONSOLIDATE_SETTINGS_PATH", flask_app.CONSOLIDATE_SETTINGS_PATH)
    assert tm.get_consolidate_settings() == saved
    # enabling without a destination is still refused, and nothing is written
    with open(flask_app.CONSOLIDATE_SETTINGS_PATH, "w") as f:
        json.dump({}, f)
    assert c.post("/api/transport/consolidate", json={"enabled": True}).status_code == 400
    assert json.load(open(flask_app.CONSOLIDATE_SETTINGS_PATH)) == {}


def test_partial_save_does_not_reset_the_other_fields(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _settings_paths(monkeypatch, tmp_path)
    c.post("/api/transport/wine-buy", json={"enabled": True, "dryRun": False, "goldFloor": 500000,
                                            "targetHours": 80, "refillBelowHours": 60})
    # a later save of one field (used to rebuild from defaults: dryRun back on, floor reset)
    d = c.post("/api/transport/wine-buy", json={"maxPricePerUnit": 12}).get_json()["settings"]
    assert d["enabled"] is True and d["dryRun"] is False and d["goldFloor"] == 500000
    assert d["maxPricePerUnit"] == 12
    # cross-field rules and unreadable values
    d = c.post("/api/transport/wine-buy",
               json={"targetHours": 24, "criticalHours": "abc"}).get_json()["settings"]
    assert d["targetHours"] == 24 and d["refillBelowHours"] == 24 and d["criticalHours"] == 6
    d = c.post("/api/transport/wine", json={"thresholdHours": 30, "targetHours": 10}).get_json()["settings"]
    assert d["targetHours"] == 30 and d["donorReserveHours"] >= 30 and d["enabled"] is True


def test_registry_feeds_the_config_validation():
    import empire_utils
    import settings_registry
    for name, spec in settings_registry.SPECS.items():
        assert empire_utils._CONFIG_SCHEMAS[spec["file"]] == settings_registry.schema(name)
    assert settings_registry.defaults("consolidate")["respectDestCap"] is True
    d = settings_registry.defaults("wine_buy")
    d["ignoreCityIds"].append("x")                       # defaults are not shared objects
    assert settings_registry.defaults("wine_buy")["ignoreCityIds"] == []


# ── P13.33: the backend decides "garrison known / ships in port" ─────────────────

def test_missions_carry_the_garrison_verdict(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    missions = [
        {"id": "ok", "garrisonResult": {"success": True, "troops": {"Hoplita": 30, "Trirreme": 2,
                                                                     "Catapulta": 4},
                                        "fleet": {"Trirreme": 2}}},
        {"id": "clean", "garrisonResult": {"success": True, "troops": {}, "fleet": {}}},
        {"id": "old", "garrisonResult": {"troops": {"Lancha rápida": 3, "Catapulta": 1}}},
        {"id": "failed", "garrisonResult": {"success": False, "troops": {}}},
        {"id": "errored", "garrisonResult": {"error": "rejeitado"}},
        {"id": "none"},
    ]
    monkeypatch.setattr(flask_app, "_spy_missions", lambda: missions)
    got = {m["id"]: m for m in c.get("/api/espionage/missions").get_json()["missions"]}
    assert (got["ok"]["garrisonOk"], got["ok"]["enemyShips"], got["ok"]["enemyTroops"]) == (True, 2, 34)
    assert (got["clean"]["garrisonOk"], got["clean"]["enemyShips"], got["clean"]["enemyTroops"]) == (True, 0, 0)
    # report stored before the fleet section was kept: by unit name — the land Catapulta is not a ship
    assert (got["old"]["enemyShips"], got["old"]["enemyTroops"]) == (3, 1)
    for bad in ("failed", "errored", "none"):         # unknown, never "clean port"
        assert got[bad]["garrisonOk"] is False and got[bad]["enemyShips"] is None
    assert "garrisonOk" not in missions[0]             # stored missions are not touched


# ── P13.34: queue position in the order the bot really works the targets ─────────

def test_farm_queue_positions_follow_the_bots_order():
    now = 10_000
    t = lambda cid, **kw: dict({"target_city_id": cid, "enabled": True, "state": "IDLE",
                                "next_run_at": 0, "last_loot": 0, "created_at": 1}, **kw)
    targets = [
        t("rich_later", last_loot=900000, next_run_at=now + 3600),     # rich but not due
        t("due_poor", last_loot=50000),
        t("due_rich", last_loot=300000),
        t("loop", last_loot=10, mode="loop"),                           # loop jumps the due queue
        t("spying", state="SPYING"),
        t("off", enabled=False, last_loot=999999),
    ]
    flask_app._farm_queue_positions(targets, now=now)
    order = [x["target_city_id"] for x in sorted((x for x in targets if "queue_pos" in x),
                                                 key=lambda x: x["queue_pos"])]
    assert order == ["spying", "loop", "due_rich", "due_poor", "rich_later"]
    assert "queue_pos" not in targets[-1]


def test_farm_settings_save_only_touches_the_keys_sent(monkeypatch, tmp_path):
    """P13.37: toggling the ship reserve used to send (and store) the half-typed army draft,
    and any save without spyAgents reset it to 1."""
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "FARM_SETTINGS_PATH", str(tmp_path / "farm_settings.json"))
    c.post("/api/farm/army", json={"army": {"303": 200, "308": 0}, "spyAgents": 4})
    d = c.post("/api/farm/army", json={"shipReserveEnabled": False}).get_json()
    assert d["army"] == {"303": 200} and d["spyAgents"] == 4 and d["shipReserveEnabled"] is False
    assert c.post("/api/farm/army", json={"army": {"303": "x"}}).status_code == 400
    saved = json.load(open(flask_app.FARM_SETTINGS_PATH))
    assert saved["army"] == {"303": 200}


# ── P13.31: legacy files are merged once and retired ─────────────────────────────

def test_legacy_marks_file_is_merged_into_the_database_and_retired(monkeypatch, tmp_path):
    """player_marks.json was not dead: marks written to it after the first migration never
    reached the database, and the dashboard still merged the file over the database."""
    setup_db(tmp_path)
    db_manager.save_mark("1_10_20", "1", "10", "20", "novo", "")            # in both, file newer
    db_manager.save_mark("2_10_20", "2", "10", "20", "alvo", "na base")     # in both, db newer
    future, past = int(time.time()) + 100, 1000
    legacy = {
        "1_10_20": {"status": "ignorar", "note": "ficheiro", "updatedAt": future},
        "2_10_20": {"status": "ignorar", "note": "velho", "updatedAt": past},
        "3_30_40": {"status": "ignorar", "note": "só no ficheiro", "updatedAt": past,
                    "actions": [{"ts": 5, "text": "nota"}]},
    }
    path = tmp_path / "player_marks.json"
    path.write_text(json.dumps(legacy))
    db_manager._migrate_marks()
    marks = db_manager.get_all_marks()
    assert marks["1_10_20"]["status"] == "ignorar"               # newer file entry wins
    assert marks["2_10_20"]["status"] == "alvo"                  # newer database entry stays
    assert marks["3_30_40"]["status"] == "ignorar" and marks["3_30_40"]["ignoreCount"] == 1
    assert marks["3_30_40"]["actions"] == [{"ts": 5, "text": "nota"}]
    assert not path.exists() and (tmp_path / "player_marks.json.migrated").exists()
    db_manager._migrate_marks()                                   # nothing left to do
    assert len(db_manager.get_all_marks()) == 3


def test_stale_queue_file_is_retired_not_reimported(monkeypatch, tmp_path):
    setup_db(tmp_path)
    db_manager.init_db()
    (tmp_path / "building_queue.json").write_text(json.dumps(
        {"enabled": True, "queues": {"Polis": [{"building": "Museu", "targetLevel": 17}]}}))
    data = db_manager.load_queue()
    data["enabled"] = True
    db_manager.save_queue(data)                                   # the tables are in use
    db_manager._migrate_queue()
    assert not (tmp_path / "building_queue.json").exists()
    assert db_manager.load_queue().get("queues", {}).get("Polis") in (None, [])


def test_marks_need_the_database(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "_db", None)
    r = c.post("/api/world-scan/mark", json={"playerId": "1", "islandX": 1, "islandY": 2,
                                             "status": "visto"})
    assert r.status_code == 503                                   # no silent JSON write
    assert not (tmp_path / "player_marks.json").exists()


def test_logs_endpoint_reads_the_tail(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    log = tmp_path / "bot.log"
    lines = []
    for i in range(5000):
        lines.append("2026-11-15 10:00:00 %s [x] linha %d" % ("DEBUG" if i % 10 else "INFO", i))
    log.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(flask_app, "BOT_LOG_PATH", str(log))
    got = c.get("/api/logs?lines=50").get_json()["lines"]
    assert len(got) == 50 and got[-1].endswith("linha 4990") and all(" INFO " in g for g in got)
    dbg = c.get("/api/logs?lines=30&debug=1").get_json()["lines"]
    assert len(dbg) == 30 and dbg[-1].endswith("linha 4999")
    assert len(c.get("/api/logs?lines=2000").get_json()["lines"]) == 500      # all the INFO there is


# ── P13.46: direct bugs ──────────────────────────────────────────────────────────

def test_ignore_settings_are_actually_saved(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    r = c.post("/api/espionage/settings", json={"ignoreExpiryDays": 45, "ignorePermanentAfter": 99})
    assert r.get_json()["ok"] is True
    saved = json.load(open(flask_app.ESPIONAGE_SETTINGS_PATH))
    assert saved["ignoreExpiryDays"] == 45 and saved["ignorePermanentAfter"] == 20


def test_inverted_active_hours_are_refused(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "QUEUE_SETTINGS_JSON_PATH", str(tmp_path / "queue_settings.json"))
    assert c.post("/api/building-queue/settings",
                  json={"activeHours": {"start": 7, "end": 23}}).status_code == 200
    r = c.post("/api/building-queue/settings", json={"activeHours": {"start": 22, "end": 6}})
    assert r.status_code == 400 and "error" in r.get_json()
    saved = json.load(open(flask_app.QUEUE_SETTINGS_JSON_PATH))
    assert saved["activeHours"] == {"start": 7, "end": 23}


def test_notify_secrets_survive_a_save_and_env_values_are_not_copied(monkeypatch, tmp_path):
    c = _tg_client(monkeypatch, tmp_path)
    hook = "https://discord.com/api/webhooks/123456/abc-DEF_9"
    c.post("/api/telegram-settings", json={"botToken": "123456:SECRET-token", "discordWebhook": hook})
    # the form comes back with empty secret fields; saving something else keeps them
    c.post("/api/telegram-settings", json={"botToken": "", "discordWebhook": "", "digest": "hourly"})
    stored = json.load(open(flask_app.TELEGRAM_SETTINGS_PATH))
    assert stored["botToken"] == "123456:SECRET-token" and stored["discordWebhook"] == hook
    assert stored["digest"] == "hourly"
    # explicit removal
    c.post("/api/telegram-settings", json={"botTokenClear": True})
    assert json.load(open(flask_app.TELEGRAM_SETTINGS_PATH))["botToken"] == ""
    # a token that lives in the environment is reported, never written to the file
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999999:ENV-token-xyz")
    d = c.get("/api/telegram-settings").get_json()
    assert d["botToken"] == "" and d["botTokenSet"] is True and d["botTokenSource"] == "env"
    c.post("/api/telegram-settings", json={"chatId": "7"})
    assert json.load(open(flask_app.TELEGRAM_SETTINGS_PATH))["botToken"] == ""


# ── P13.36: cancelling an attack the bot is sending right now ───────────────────

def _queue_attack(**kw):
    item = {"targetCityName": "T", "targetPlayerName": "P", "missionType": "army",
            "dispatchAfter": int(time.time()) + 600}
    item.update(kw)
    return db_manager.queue_add("attack", item)


def test_cancel_attack_scheduled_for_later(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    aid = _queue_attack()
    r = c.post("/api/espionage/attack-queue/cancel", json={"id": aid})
    assert r.status_code == 200 and db_manager.queue_items("attack") == []


def test_cancel_refused_while_being_dispatched(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    aid = _queue_attack(dispatchAfter=int(time.time()) - 30)
    r = c.post("/api/espionage/attack-queue/cancel", json={"id": aid})
    assert r.status_code == 409 and r.get_json()["code"] == "dispatching"
    assert len(db_manager.queue_items("attack")) == 1


def test_cancel_allowed_for_a_stuck_due_attack(monkeypatch, tmp_path):
    """Due long ago and still queued (bot paused / outside active hours) → can go."""
    c = _client(monkeypatch, tmp_path)
    aid = _queue_attack(dispatchAfter=int(time.time()) - 3600)
    assert c.post("/api/espionage/attack-queue/cancel", json={"id": aid}).status_code == 200


def test_cancel_allowed_for_a_wave_waiting_for_its_blockade(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    fid = _queue_attack(missionType="fleet", dispatchAfter=int(time.time()) + 600)
    aid = _queue_attack(dispatchAfter=int(time.time()) - 30, waitsForFleet=fid)
    assert c.post("/api/espionage/attack-queue/cancel", json={"id": aid}).status_code == 200


def test_cancel_unknown_attack_is_404(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    assert c.post("/api/espionage/attack-queue/cancel", json={"id": "nope"}).status_code == 404


# ── Live updates and extra alert sources (P13.40 / P13.58) ────────────────────

def test_db_change_watch_sees_only_commits_from_others(tmp_path):
    import sqlite3
    path = str(tmp_path / "w.db")
    other = sqlite3.connect(path)
    other.execute("CREATE TABLE t (x)")
    other.commit()
    w = flask_app._DbChangeWatch(path)
    assert w.changed() is False          # first look = baseline
    assert w.changed() is False          # nothing new
    other.execute("INSERT INTO t VALUES (1)")
    other.commit()
    assert w.changed() is True
    assert w.changed() is False
    w.close()
    other.close()


def test_db_change_watch_without_a_database(tmp_path):
    w = flask_app._DbChangeWatch(str(tmp_path / "missing.db"))
    assert w.changed() is False and w.conn is None


def test_alerts_extra_reports_failures(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "TRANSPORT_FAILURES_PATH", str(tmp_path / "transport_failures.json"))
    now = int(time.time())
    with open(tmp_path / "health.json", "w") as f:
        json.dump({"farm": {"consecutiveFailures": 2, "lastError": "timeout"},
                   "scan": {"consecutiveFailures": 0}}, f)
    with open(tmp_path / "transport_failures.json", "w") as f:
        json.dump({"failures": [{"ts": now - 90000, "origin": "Old", "dest": "X", "error": "e"},
                                {"ts": now - 60, "origin": "A", "dest": "B", "retries": 3, "error": "sem navios"}]}, f)
    db_manager.queue_add("transport", {"id": "t1", "originCityName": "C", "destCityName": "D",
                                       "retries": 1, "lastError": "type 11", "dispatchAfter": now + 600})
    db_manager.queue_add("transport", {"id": "t2", "originCityName": "E", "destCityName": "F"})
    d = c.get("/api/alerts/extra").get_json()
    assert d["subsystems"] == [{"name": "farm", "failures": 2, "error": "timeout"}]
    assert [(x["origin"], x["error"]) for x in d["transportRetrying"]] == [("C", "type 11")]
    assert [x["origin"] for x in d["transportDropped"]] == ["A"]      # older than 24 h left out


def test_alerts_extra_with_nothing_on_disk(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "TRANSPORT_FAILURES_PATH", str(tmp_path / "none.json"))
    d = c.get("/api/alerts/extra").get_json()
    assert d == {"subsystems": [], "transportRetrying": [], "transportDropped": []}


# ── P13.47: apply a construction template in one request ───────────────────────

def test_add_many_queues_every_row_in_one_save(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    saves = []
    real_save = db_manager.save_queue
    monkeypatch.setattr(db_manager, "save_queue", lambda d: (saves.append(1), real_save(d))[1])
    r = c.post("/api/building-queue/add-many", json={"items": [
        {"cityName": "Lisboa", "buildingName": "Academia", "targetLevel": 10},
        {"cityName": "Porto", "buildingName": "Museu", "targetLevel": 4},
        {"cityName": "Lisboa", "buildingName": "Porto", "targetLevel": 8},
    ]})
    assert r.status_code == 200
    d = r.get_json()
    assert d["added"] == 3 and [x["status"] for x in d["results"]] == ["added"] * 3
    assert len(saves) == 1
    q = c.get("/api/building-queue").get_json()["queues"]
    assert [i["building"] for i in q["Lisboa"]] == ["Academia", "Porto"]
    assert [(i["building"], i["targetLevel"]) for i in q["Porto"]] == [("Museu", 4)]


def test_add_many_skips_already_queued_and_reports_bad_rows(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _queue_with(c, "Academia")
    d = c.post("/api/building-queue/add-many", json={"items": [
        {"cityName": "Lisboa", "buildingName": "Academia", "targetLevel": 9},   # already there
        {"cityName": "", "buildingName": "Museu", "targetLevel": 3},            # invalid
        {"cityName": "Lisboa", "buildingName": "Museu", "targetLevel": "x"},    # invalid
        {"cityName": "Lisboa", "buildingName": "Museu", "targetLevel": 3},
    ]}).get_json()
    assert [x["status"] for x in d["results"]] == ["queued", "error", "error", "added"]
    assert d["added"] == 1
    q = c.get("/api/building-queue").get_json()["queues"]["Lisboa"]
    assert [i["building"] for i in q] == ["Academia", "Museu"]


def test_add_many_rejects_a_body_without_items(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    assert c.post("/api/building-queue/add-many", json={}).status_code == 400
    assert c.post("/api/building-queue/add-many", json={"items": []}).status_code == 400


# ── P13.30 (rest): farm / espionage / world scan / alerts go through the shared registry ──

def test_farm_settings_api_stores_the_three_settings_that_had_no_way_in(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "FARM_SETTINGS_PATH", str(tmp_path / "farm_settings.json"))
    d = c.get("/api/farm/army").get_json()
    assert (d["spyFreshnessHours"], d["earlyReportMaxAgeMins"], d["lootCapPerRaid"]) == (24, 120, 0)
    c.post("/api/farm/army", json={"army": {"303": 200}, "spyAgents": 4})
    r = c.post("/api/farm/army", json={"lootCapPerRaid": 250000, "spyFreshnessHours": 12,
                                       "earlyReportMaxAgeMins": 3}).get_json()
    assert r["settings"]["lootCapPerRaid"] == 250000
    assert r["settings"]["earlyReportMaxAgeMins"] == 10          # floor
    d = c.get("/api/farm/army").get_json()
    assert d["lootCapPerRaid"] == 250000 and d["lootCapInUse"] == 250000
    assert d["spyFreshnessHours"] == 12 and d["army"] == {"303": 200} and d["spyAgents"] == 4


def test_watchlist_settings_save_merges(monkeypatch, tmp_path):
    """A save used to rebuild the file: a POST without intervalHours reset it to 12, and a
    value that was not a number answered 500."""
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "WATCHLIST_SETTINGS_PATH", str(tmp_path / "watchlist_settings.json"))
    assert c.get("/api/watchlist").get_json() == {"enabled": False, "intervalHours": 12}
    c.post("/api/watchlist", json={"enabled": False, "intervalHours": 8})
    r = c.post("/api/watchlist", json={"enabled": True})
    assert r.status_code == 200 and r.get_json()["settings"] == {"enabled": True, "intervalHours": 8}
    r = c.post("/api/watchlist", json={"intervalHours": "abc"})
    assert r.status_code == 200 and r.get_json()["settings"]["intervalHours"] == 8
    assert c.post("/api/watchlist", json={"intervalHours": 999}).get_json()["settings"]["intervalHours"] == 168
    assert c.post("/api/watchlist", json={"intervalHours": 0}).get_json()["settings"]["intervalHours"] == 1
    assert c.get("/api/watchlist").get_json() == {"enabled": True, "intervalHours": 1}


def test_farm_settings_get_round_trips_through_post(monkeypatch, tmp_path):
    """The dashboard card saves the whole object it loaded (useSettings). The GET must hold the
    STORED values, so posting it back changes nothing: it used to put the learned loot ceiling
    in `lootCapPerRaid`, which a save would have stored as a manual ceiling."""
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "FARM_SETTINGS_PATH", str(tmp_path / "farm_settings.json"))
    monkeypatch.setattr(flask_app, "_db", types.SimpleNamespace(learned_loot_cap=lambda: 207000))
    c.post("/api/farm/army", json={"army": {"303": 200}, "spyAgents": 4})
    before = json.load(open(flask_app.FARM_SETTINGS_PATH))
    d = c.get("/api/farm/army").get_json()
    assert d["lootCapPerRaid"] == 0 and d["lootCapInUse"] == 207000
    r = c.post("/api/farm/army", json=d).get_json()
    assert json.load(open(flask_app.FARM_SETTINGS_PATH)) == before
    assert r["settings"] == {k: before[k] for k in r["settings"]}


def test_alert_settings_save_keeps_what_is_not_sent(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(flask_app, "ALERT_SETTINGS_PATH", str(tmp_path / "alert_settings.json"))
    c.post("/api/alert-settings", json={"returnEnabled": False, "checkMinutes": 30})
    r = c.post("/api/alert-settings", json={"checkMinutes": 500}).get_json()
    assert r["status"] == "ok"
    assert r["settings"] == {"incomingEnabled": True, "returnEnabled": False, "checkMinutes": 120}
    assert c.get("/api/alert-settings").get_json() == r["settings"]


def test_espionage_settings_junk_is_ignored_not_a_500(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    c.post("/api/espionage/settings", json={"minLootTotal": 12000})
    r = c.post("/api/espionage/settings", json={"minLootTotal": "abc", "garrisonThresholdTotal": -5})
    assert r.status_code == 200
    s = r.get_json()["settings"]
    assert s["minLootTotal"] == 12000 and s["garrisonThresholdTotal"] == 0
    assert s["ignoreExpiryDays"] == 60 and s["processingEnabled"] is True


# ── Combat ships vs. flee ships, and "paused after empty returns" — decided by the API ──

def test_garrison_view_splits_combat_ships_from_flee_ships():
    """The Targets page promised "the farm blockades first" for every harbour with ships; that
    is only true for ships that flee. Warships that fight make the farm skip the target."""
    view = lambda fleet: flask_app._garrison_view(
        {"garrisonResult": {"success": True, "troops": dict(fleet), "fleet": fleet}})
    assert view({"Lancha rápida": 2, "Reparador": 1})["enemyCombatShips"] == 0
    v = view({"Lancha rápida": 2, "Submergível": 13, "Navio desconhecido": 1})
    assert v["enemyShips"] == 16 and v["enemyCombatShips"] == 14     # unknown ship = it fights
    # report stored before the fleet section was kept: ships recognised by name
    old = flask_app._garrison_view({"garrisonResult": {
        "success": True, "troops": {"Hoplita": 5, "Trirreme": 3, "Lancha rápida": 1}}})
    assert old["enemyShips"] == 4 and old["enemyCombatShips"] == 3
    assert flask_app._garrison_view({"garrisonResult": None})["enemyCombatShips"] is None


def test_flee_ship_names_mirror_attack_manager():
    import ast
    with open(os.path.join(_ROOT, "bot", "attack_manager.py")) as f:
        tree = ast.parse(f.read())
    flee = None
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "_FLEE_SHIP_NAMES" for t in node.targets)):
            flee = ast.literal_eval(node.value)
    assert flee is not None and set(flee) == set(flask_app._FLEE_SHIP_KEYWORDS)


def test_farm_list_counts_empty_returns_in_a_row(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    db_manager.farm_add({"targetCityId": "100", "targetCityName": "Alvo", "targetPlayer": "J"})
    db_manager.farm_add({"targetCityId": "200", "targetCityName": "Outro", "targetPlayer": "K"})
    log = lambda cid, ts, wood, key: db_manager.log_loot({
        "ts": ts, "fromCity": "x", "fromCityId": cid, "fromPlayer": "J",
        "resources": [wood, 0, 0, 0, 0], "returnKey": key})
    log("100", 1000, 5000, "a")
    log("100", 2000, 0, "b")
    log("100", 3000, 0, "c")
    log("200", 2500, 0, "d")
    log("200", 3500, 700, "e")
    got = {t["target_city_id"]: t for t in c.get("/api/farm").get_json()}
    assert got["100"]["empty_returns"] == 2
    assert got["200"]["empty_returns"] == 0


# ── API error codes (#64) ────────────────────────────────────────────────────
# The dashboard has its own UI language: fixed errors carry a stable `code` that the frontend
# translates (apierr_<code> in i18n.tsx), with the English `error` as the fallback.

def _frontend_error_texts():
    import re
    texts = {}
    for name in ("i18n.tsx", "i18n_br.ts"):
        with open(os.path.join(_ROOT, "frontend", "src", name), encoding="utf-8") as f:
            for key, text in re.findall(r'apierr_(\w+):"((?:[^"\\]|\\.)*)"', f.read()):
                texts.setdefault(key, []).append((name, text))
    return texts


def test_every_api_error_code_is_translated_in_the_dashboard():
    import string
    texts = _frontend_error_texts()
    for code, english in flask_app._API_ERRORS.items():
        found = texts.get(code, [])
        assert len([n for n, _ in found if n == "i18n.tsx"]) == 2, code     # en + pt
        wanted = {f for _, f, _, _ in string.Formatter().parse(english) if f}
        for _, text in found:
            assert {f for _, f, _, _ in string.Formatter().parse(text) if f} == wanted, code


def test_no_fixed_error_text_bypasses_the_codes():
    import re
    with open(os.path.join(_ROOT, "ikabot_gui", "app.py"), encoding="utf-8") as f:
        literals = re.findall(r'jsonify\(\{[^}]*"error": "([^"]*)"', f.read())
    # these three were codes already, read as such by the dashboard
    assert sorted(literals) == ["auth_required", "invalid_discord_webhook", "wrong_password"]


def test_error_answer_carries_code_params_and_english_text(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    r = c.post("/api/transport/queue/add", json={"originCityId": "1", "originCityName": "A",
                                                  "destCityId": "1", "destCityName": "A"})
    assert r.status_code == 400
    assert r.get_json() == {"code": "same_origin_dest",
                            "error": "Origin and destination must be different"}
    r = c.post("/api/transport/queue/add", json={"originCityId": "1"})
    body = r.get_json()
    assert body["code"] == "missing_fields"
    assert body["params"] == {"fields": "originCityName, destCityId, destCityName"}
    assert body["error"] == "Missing fields: originCityName, destCityId, destCityName"


def test_gone_queue_item_keeps_the_stale_flag_with_its_code(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    items = _queue_with(c, "Academia", "Porto")
    c.post("/api/building-queue/remove", json={"cityName": "Lisboa", "id": items[0]["id"]})
    body = c.post("/api/building-queue/remove",
                  json={"cityName": "Lisboa", "id": items[0]["id"]}).get_json()
    assert body["code"] == "queue_item_gone" and body["stale"] is True
