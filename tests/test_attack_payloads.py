"""
Golden-file tests for the POST payloads that SPEND troops/ships (P5.7):
sendArmyPlunderSea, sendFleetOnBlockade (blockade) and deployArmy/deployFleet.

These are the highest-consequence requests in the bot — a regression in the unit-id strip,
the mandatory upkeep fields or the transporter cap costs a real army in-game. The tests pin
the exact params dict by stubbing the form-fetch helpers (the "captured form") and the
session, so any drift in payload construction fails here, not on the battlefield.
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Stubs so attack_manager's lazy `import ikabot.config` and telegram imports resolve even when
# this file runs before the other test modules that set them up.
for _name in ("ikabot", "ikabot.config", "ikabot.helpers", "ikabot.helpers.naval"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
_cfg = sys.modules["ikabot.config"]
for _attr, _val in (("actionRequest", "TEST"), ("materials_names_english", []),
                    ("materials_names_tec", []), ("materials_names", [])):
    if not hasattr(_cfg, _attr):
        setattr(_cfg, _attr, _val)
sys.modules.setdefault("telegram_notifier", types.ModuleType("telegram_notifier"))
for _fn in ("notify_attack_dispatched", "notify_attack_failed"):
    if not hasattr(sys.modules["telegram_notifier"], _fn):
        setattr(sys.modules["telegram_notifier"], _fn, lambda *a, **k: None)

import attack_manager as am


class _CaptureSession:
    def __init__(self):
        self.params = None
    def post(self, params=None, **k):
        self.params = params
        return "RESP"
    def get(self, *a, **k):
        return ""


def _common(monkeypatch):
    """Neutralise everything except payload construction."""
    monkeypatch.setattr(am, "_change_to_origin_city", lambda *a, **k: None)
    monkeypatch.setattr(am, "_parse_attack_feedback", lambda *a, **k: True)
    monkeypatch.setattr(am, "_cap_to_available_ships",
                        lambda req, session=None, reserve=0: max(0, int(req) - int(reserve)))


def test_army_plunder_payload(monkeypatch):
    _common(monkeypatch)
    # Captured plunder form: 3 unit types, upkeep mandatory. 315 is offered but not sent.
    # The form also declares the function (sea here = cross-island target).
    monkeypatch.setattr(am, "_fetch_plunder_form",
                        lambda *a, **k: ({"303": "5", "304": "3", "315": "0"}, "sendArmyPlunderSea"))
    s = _CaptureSession()

    ok = am._send_army_plunder(s, origin_id=1, target_id=20477, island_id=30816,
                               units={"s303": 168, "s304": 0}, transporters=337)
    assert ok is True
    p = s.params
    # core fields
    assert p["function"] == "sendArmyPlunderSea"
    assert p["templateView"] == "plunder"
    assert p["action"] == "transportOperations"
    assert p["destinationCityId"] == "20477"
    assert p["islandId"] == "30816"
    assert p["currentCityId"] == "1"
    assert p["transporter"] == 337                      # transporter cap applied
    # 's' prefix stripped; sent unit carries its count + mandatory upkeep
    assert p["cargo_army_303"] == 168
    assert p["cargo_army_303_upkeep"] == "5"
    # form unit not sent is zero-filled (still needs its upkeep field)
    assert p["cargo_army_315"] == 0
    assert p["cargo_army_315_upkeep"] == "0"
    # no un-stripped key leaked through
    assert "cargo_army_s303" not in p


def test_army_plunder_same_island_uses_land_function(monkeypatch):
    # Regression: a same-island target's form declares sendArmyPlunderLand. Hardcoding the
    # sea function made the troops leave and return without pillaging. The function must be
    # taken from the form, so a same-island raid actually goes out as a land pillage.
    _common(monkeypatch)
    monkeypatch.setattr(am, "_fetch_plunder_form",
                        lambda *a, **k: ({"303": "5"}, "sendArmyPlunderLand"))
    s = _CaptureSession()

    ok = am._send_army_plunder(s, origin_id=1, target_id=28109, island_id=558,
                               units={"s303": 152}, transporters=338)
    assert ok is True
    p = s.params
    assert p["function"] == "sendArmyPlunderLand"      # land, not Sea — taken from the form
    assert p["templateView"] == "plunder"
    assert p["transporter"] == 338                      # ships still carry the loot
    assert p["cargo_army_303"] == 152


def test_army_plunder_falls_back_to_sea_when_form_unreadable(monkeypatch):
    # If the form can't be read (function None), default to the sea function (prior behaviour).
    _common(monkeypatch)
    monkeypatch.setattr(am, "_fetch_plunder_form", lambda *a, **k: ({"303": "5"}, None))
    s = _CaptureSession()

    ok = am._send_army_plunder(s, origin_id=1, target_id=20477, island_id=30816,
                               units={"s303": 10}, transporters=50)
    assert ok is True
    assert s.params["function"] == "sendArmyPlunderSea"


def test_fleet_blockade_payload(monkeypatch):
    _common(monkeypatch)
    # Form self-discovers the real function name and the cargo_fleet_* upkeep fields.
    monkeypatch.setattr(am, "_fetch_blockade_form",
                        lambda *a, **k: ({"401": "2", "402": "0"}, "sendFleetOnBlockade", "blockade"))
    s = _CaptureSession()

    ok = am._send_fleet_blockade(s, origin_id=1, target_id=20477, island_id=30816,
                                 units={"s401": 10})
    assert ok is True
    p = s.params
    assert p["function"] == "sendFleetOnBlockade"      # taken from the form
    assert p["templateView"] == "blockade"
    assert p["cargo_fleet_401"] == 10
    assert p["cargo_fleet_401_upkeep"] == "2"
    assert p["cargo_fleet_402"] == 0
    assert "transporter" not in p                       # blockade carries no transporters
    assert "cargo_fleet_s401" not in p                  # 's' stripped


def test_deploy_army_keeps_css_unit_ids(monkeypatch):
    _common(monkeypatch)
    # Deployment form uses the CSS-style ids (s303) and they are NOT stripped (unlike plunder).
    monkeypatch.setattr(am, "_fetch_deployment_upkeep", lambda *a, **k: {"s303": "5"})
    s = _CaptureSession()

    ok = am._send_deploy(s, origin_id=1, target_id=999, island_id=30816,
                         units={"s303": 50}, transporters=20, kind="army")
    assert ok is True
    p = s.params
    assert p["function"] == "deployArmy"
    assert p["deploymentType"] == "army"
    assert p["templateView"] == "deployment"
    assert p["transporter"] == 20
    assert p["cargo_army_s303"] == 50                   # emitted under the form's own id
    assert p["cargo_army_s303_upkeep"] == "5"
    assert "cargo_army_303" not in p                     # no stray mismatched field


def test_deploy_matches_units_to_form_id_format(monkeypatch):
    """Regression (live failure 2026-11-04 "Não selecionaste nenhuma unidade"): the deployment
    form keys units by the bare number (303) while the UI sends CSS ids (s303). The cargo field
    must be emitted under the FORM's id with the requested count matched across the 's' prefix —
    not two mismatched fields the game ignores."""
    _common(monkeypatch)
    monkeypatch.setattr(am, "_fetch_deployment_upkeep", lambda *a, **k: {"303": "5", "304": "2"})
    s = _CaptureSession()

    ok = am._send_deploy(s, origin_id=1, target_id=999, island_id=30816,
                         units={"s303": 50}, transporters=10, kind="army")
    assert ok is True
    p = s.params
    assert p["cargo_army_303"] == 50                     # matched s303 → form's 303
    assert p["cargo_army_303_upkeep"] == "5"
    assert p["cargo_army_304"] == 0                      # untouched unit zero-filled
    assert "cargo_army_s303" not in p                    # never emits the UI's own format


def test_deploy_bails_when_no_unit_matches_form(monkeypatch):
    """If nothing the UI asked for matches the form, bail (return False) with a diagnostic
    instead of POSTing an empty army that the game rejects."""
    _common(monkeypatch)
    monkeypatch.setattr(am, "_fetch_deployment_upkeep", lambda *a, **k: {"999": "1"})
    s = _CaptureSession()

    ok = am._send_deploy(s, origin_id=1, target_id=999, island_id=30816,
                         units={"s303": 50}, transporters=10, kind="army")
    assert ok is False
    assert s.params is None                              # never POSTed


def _write_own_cities(tmp_path, monkeypatch, cities):
    import json as _json
    p = tmp_path / "own.json"
    p.write_text(_json.dumps(cities))
    monkeypatch.setattr(am, "OWN_CITIES_PATH", str(p))


def test_origin_falls_back_when_stale_cache_lacks_loadout(tmp_path, monkeypatch):
    # Regression: the 8h military cache lagged the loadout units cycling through raids, so the
    # origin's troops looked empty for the loadout and the farm raided nothing even after the
    # troops were long home. The loadout match must be a preference, not a hard filter: fall
    # back to the nearest city with any troops so the caller's live refresh can find them.
    _write_own_cities(tmp_path, monkeypatch, [
        {"name": "Polis", "cityId": "1", "x": 50, "y": 50},
        {"name": "Far",   "cityId": "2", "x": 0,  "y": 0},
    ])
    # Cache: Polis has troops but NOT the loadout unit s303 (stale); Far has none.
    military = {"byCityName": {"Polis": {"troops": {"s302": {"amount": 100}}, "fleet": {}}}}
    best = am._get_best_origin_city(50, 50, military, required_units={"s303"})
    assert best is not None and best[0] == "Polis"   # not refused despite stale cache


def test_origin_prefers_city_that_has_the_loadout(tmp_path, monkeypatch):
    # When the cache DOES show the loadout somewhere, prefer that city over a closer one
    # that can't field it.
    _write_own_cities(tmp_path, monkeypatch, [
        {"name": "Near", "cityId": "1", "x": 50, "y": 50},
        {"name": "Mid",  "cityId": "2", "x": 55, "y": 55},
    ])
    military = {"byCityName": {
        "Near": {"troops": {"s999": {"amount": 100}}, "fleet": {}},   # troops, but not loadout
        "Mid":  {"troops": {"s303": {"amount": 40}},  "fleet": {}},   # has the loadout unit
    }}
    best = am._get_best_origin_city(50, 50, military, required_units={"s303"})
    assert best[0] == "Mid"


def test_deploy_fleet_has_no_transporter(monkeypatch):
    _common(monkeypatch)
    monkeypatch.setattr(am, "_fetch_deployment_upkeep", lambda *a, **k: {"s401": "1"})
    s = _CaptureSession()

    ok = am._send_deploy(s, origin_id=1, target_id=999, island_id=30816,
                         units={"s401": 5}, transporters=0, kind="fleet")
    assert ok is True
    p = s.params
    assert p["function"] == "deployFleet"
    assert p["cargo_fleet_s401"] == 5
    assert "transporter" not in p                       # only army deployment needs ships


# ── attack history records the ships actually sent ──────────────────────────────

def test_plunder_reports_the_capped_ship_count(monkeypatch):
    _common(monkeypatch)
    monkeypatch.setattr(am, "_cap_to_available_ships", lambda req, session=None, reserve=0: 308)
    monkeypatch.setattr(am, "_fetch_plunder_form",
                        lambda *a, **k: ({"303": "5"}, "sendArmyPlunderSea"))
    monkeypatch.setattr(am, "_last_sent_transporters", None)
    s = _CaptureSession()

    am._send_army_plunder(s, origin_id=1, target_id=20477, island_id=30816,
                          units={"s303": 168}, transporters=386)
    assert s.params["transporter"] == 308
    assert am._last_sent_transporters == 308


def test_army_deploy_reports_the_capped_ship_count(monkeypatch):
    _common(monkeypatch)
    monkeypatch.setattr(am, "_cap_to_available_ships", lambda req, session=None, reserve=0: 12)
    monkeypatch.setattr(am, "_fetch_deployment_upkeep", lambda *a, **k: {"s303": "5"})
    monkeypatch.setattr(am, "_last_sent_transporters", None)
    s = _CaptureSession()

    am._send_deploy(s, origin_id=1, target_id=999, island_id=30816,
                    units={"s303": 50}, transporters=20, kind="army")
    assert s.params["transporter"] == 12
    assert am._last_sent_transporters == 12


# ── P11.10: farm raids yield trade ships to wine logistics ──────────────────────

def test_cap_to_available_ships_honours_wine_reserve(monkeypatch):
    """The transporter cap holds back `reserve` ships so a farm raid can't take the ones an
    urgent wine delivery needs; when the reserve exceeds the free pool it caps to 0 (→ defer)."""
    import ikabot.helpers.naval as naval
    monkeypatch.setattr(naval, "getAvailableShips", lambda s: 10, raising=False)
    monkeypatch.setattr(am.time, "sleep", lambda *a, **k: None)
    s = object()
    assert am._cap_to_available_ships(8, s) == 8             # no reserve → capped to 10 free
    assert am._cap_to_available_ships(8, s, reserve=6) == 4  # 10 - 6 reserved → 4 usable
    assert am._cap_to_available_ships(8, s, reserve=12) == 0  # reserve > free → nothing left


def test_farm_item_yields_ships_to_wine(monkeypatch):
    """A farm-flagged army plunder consults wine_ship_reserve and passes it to the sender; a
    manual UI attack (unflagged) is unaffected and takes ship priority as the user intends."""
    import transport_manager as tm
    captured = {}
    monkeypatch.setattr(am, "_send_army_plunder",
                        lambda *a, wine_reserve=0, **k: captured.__setitem__("reserve", wine_reserve))
    monkeypatch.setattr(tm, "wine_ship_reserve", lambda: 6)

    base = {"originCityId": "1", "targetCityId": "9", "islandId": "7", "missionType": "army",
            "targetType": "enemy", "units": {}, "transporters": 10}
    am._dispatch_attack(object(), dict(base, respectWineReserve=1))
    assert captured["reserve"] == 6                           # farm raid yields

    captured.clear()
    am._dispatch_attack(object(), base)                      # manual attack, unflagged
    assert captured["reserve"] == 0                          # no reserve → full ship priority
