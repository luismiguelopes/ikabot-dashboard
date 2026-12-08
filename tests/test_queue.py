"""
Unit tests for queue_processor pure functions.
Run with: python -m pytest tests/ -v
"""
import math
import sys
import os
import types

# ── Stub out ikabot imports so tests run without the full ikabot package ──────
for mod in [
    "ikabot", "ikabot.config", "ikabot.helpers", "ikabot.helpers.getJson",
    "ikabot.helpers.naval", "ikabot.helpers.pedirInfo",
    "ikabot.function", "ikabot.function.constructionList",
]:
    if mod not in sys.modules:
        sys.modules[mod] = types.ModuleType(mod)

# Provide the constants empire_utils needs from ikabot.config
sys.modules["ikabot.config"].materials_names_english = [
    "Wood", "Wine", "Marble", "Crystal", "Sulfur"
]
sys.modules["ikabot.config"].materials_names_tec = [
    "wood", "wine", "marble", "glass", "sulfur"
]
sys.modules["ikabot.config"].materials_names = [
    "Madeira", "Vinho", "Mármore", "Cristal", "Enxofre"
]
sys.modules["ikabot.config"].actionRequest = "TEST"

sys.modules["ikabot.helpers.getJson"].getCity   = lambda html: {}
sys.modules["ikabot.helpers.getJson"].getIsland  = lambda html: {}
sys.modules["ikabot.helpers.naval"].getAvailableShips      = lambda s: 10
sys.modules["ikabot.helpers.naval"].getAvailableFreighters = lambda s: 0
sys.modules["ikabot.helpers.pedirInfo"].getShipCapacity    = lambda s: (5000, 25000)
sys.modules["ikabot.function.constructionList"].getCostsReducers   = lambda *a: [0]*5
sys.modules["ikabot.function.constructionList"].checkhash          = lambda x: "wood"
sys.modules["ikabot.function.constructionList"].getResourcesNeeded = lambda *a: None

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Import only the pure functions we can test without a live session
import queue_processor
from queue_processor import _build_send_list, _needs_transport_for_buffer


# ── _needs_transport_for_buffer (F8.b) ─────────────────────────────────────────

def test_needs_transport_for_buffer(monkeypatch):
    item = {"building": "townHall"}
    target_b = {"level": 10}
    monkeypatch.setattr(queue_processor, "_get_upgrade_cost_from_cache",
                        lambda c, b, lv: [5000, 0, 2000, 0, 0])
    city = {"availableResources": [6000, 0, 2500, 0, 0]}

    # No buffer → never needs a top-up
    monkeypatch.setattr(queue_processor, "_get_resource_buffer", lambda: [0, 0, 0, 0, 0])
    assert _needs_transport_for_buffer("C", item, target_b, city) is False

    # Buffer 2000: wood 6000-5000=1000 < 2000 → needs transport
    monkeypatch.setattr(queue_processor, "_get_resource_buffer", lambda: [2000, 0, 0, 0, 0])
    assert _needs_transport_for_buffer("C", item, target_b, city) is True

    # Buffer 500: wood 1000 >= 500, marble 500 >= 500 → fine
    monkeypatch.setattr(queue_processor, "_get_resource_buffer", lambda: [500, 0, 500, 0, 0])
    assert _needs_transport_for_buffer("C", item, target_b, city) is False


def test_needs_transport_for_buffer_no_cost_data(monkeypatch):
    monkeypatch.setattr(queue_processor, "_get_resource_buffer", lambda: [2000, 0, 0, 0, 0])
    monkeypatch.setattr(queue_processor, "_get_upgrade_cost_from_cache", lambda c, b, lv: None)
    assert _needs_transport_for_buffer("C", {"building": "x"}, {"level": 1}, {"availableResources": [0]*5}) is False


# ── _build_send_list ──────────────────────────────────────────────────────────

def test_build_send_list_exact_fit():
    surplus   = [10000, 0, 5000, 0, 0]
    remaining = [10000, 0, 5000, 0, 0]
    send, ships = _build_send_list(surplus, remaining, ship_cap=5000, ships_available=10)
    assert send == [10000, 0, 5000, 0, 0]
    assert ships == 3  # ceil(15000/5000)


def test_build_send_list_rounds_up_to_thousand():
    # to_send = min(surplus, remaining) = 7500 → ceil(7500/1000)*1000 = 8000
    # but then capped at surplus (7500) → stays 7500 (no rounding down past surplus)
    surplus   = [8000, 0, 0, 0, 0]
    remaining = [7500, 0, 0, 0, 0]
    send, ships = _build_send_list(surplus, remaining, ship_cap=5000, ships_available=10)
    assert send[0] % 1000 == 0
    assert send[0] >= 7000


def test_build_send_list_capacity_constrained():
    surplus   = [50000, 0, 0, 0, 0]
    remaining = [50000, 0, 0, 0, 0]
    send, ships = _build_send_list(surplus, remaining, ship_cap=5000, ships_available=3)
    assert ships == 3
    assert sum(send) <= 3 * 5000


def test_build_send_list_nothing_to_send():
    surplus   = [0, 0, 0, 0, 0]
    remaining = [5000, 0, 0, 0, 0]
    send, ships = _build_send_list(surplus, remaining, ship_cap=5000, ships_available=5)
    assert ships == 0
    assert sum(send) == 0


def test_build_send_list_caps_at_remaining():
    surplus   = [20000, 0, 0, 0, 0]
    remaining = [3000, 0, 0, 0, 0]
    send, ships = _build_send_list(surplus, remaining, ship_cap=5000, ships_available=10)
    assert send[0] <= surplus[0]
    assert send[0] >= remaining[0]  # rounds up, not down past remaining


def test_build_send_list_multi_resource():
    surplus   = [5000, 0, 5000, 0, 2000]
    remaining = [5000, 0, 5000, 0, 2000]
    send, ships = _build_send_list(surplus, remaining, ship_cap=5000, ships_available=10)
    assert send[0] == 5000
    assert send[2] == 5000
    assert send[4] == 2000
    assert ships == math.ceil(12000 / 5000)


# ── Missing resources calculation (inline, mirrors queue_processor logic) ─────

def _calc_missing(cost, available, buf):
    """Mirrors the missing calculation in _try_transport."""
    return [max(0, cost[i] + (buf[i] if cost[i] > 0 else 0) - available[i]) for i in range(5)]


def test_missing_no_wine_cost_ignores_wine_buffer():
    cost      = [10000, 0, 5000, 0, 0]    # wall — no wine needed
    available = [15000, 20000, 3000, 0, 0]
    buf       = [0, 30000, 0, 0, 0]       # 30k wine buffer
    missing   = _calc_missing(cost, available, buf)
    assert missing[1] == 0, "wine buffer must not trigger transport when construction costs 0 wine"
    assert missing[2] == 2000  # marble is short


def test_missing_wine_cost_applies_buffer():
    cost      = [0, 5000, 0, 0, 0]        # something that costs wine
    available = [0, 28000, 0, 0, 0]
    buf       = [0, 30000, 0, 0, 0]
    missing   = _calc_missing(cost, available, buf)
    # needs 5000 + 30000 buffer − 28000 available = 7000
    assert missing[1] == 7000


def test_missing_all_available():
    cost      = [10000, 5000, 3000, 0, 0]
    available = [50000, 50000, 50000, 0, 0]
    buf       = [5000, 5000, 5000, 0, 0]
    missing   = _calc_missing(cost, available, buf)
    assert missing == [0, 0, 0, 0, 0]


def test_need_transport_only_for_used_resources():
    cost_check = [10000, 0, 0, 0, 0]
    avail      = [50000, 10000, 0, 0, 0]  # plenty of wood, wine below 30k buffer
    buf        = [0, 30000, 0, 0, 0]
    # wine has cost=0, so buffer check on wine must NOT trigger transport
    need = any(cost_check[i] > 0 and avail[i] - cost_check[i] < buf[i] for i in range(5))
    assert need is False  # wood fine (50k-10k=40k ≥ 0), wine skipped (cost=0)
    # if wood also has a buffer and wood becomes short
    buf2   = [5000, 30000, 0, 0, 0]
    avail2 = [12000, 10000, 0, 0, 0]
    need2 = any(cost_check[i] > 0 and avail2[i] - cost_check[i] < buf2[i] for i in range(5))
    assert need2 is True  # 12000 - 10000 = 2000 < 5000 buffer


# ── with_retry ────────────────────────────────────────────────────────────────

from empire_utils import with_retry


def test_with_retry_succeeds_on_first_try():
    calls = []
    def fn():
        calls.append(1)
        return "ok"
    result = with_retry(fn, attempts=3, delay=0)
    assert result == "ok"
    assert len(calls) == 1


def test_with_retry_retries_on_failure():
    calls = []
    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("transient")
        return "ok"
    result = with_retry(fn, attempts=3, delay=0)
    assert result == "ok"
    assert len(calls) == 3


def test_with_retry_raises_after_exhausting():
    def fn():
        raise ValueError("permanent")
    try:
        with_retry(fn, attempts=2, delay=0)
        assert False, "should have raised"
    except ValueError:
        pass


# ── Build-step watchdog (SIGALRM) ────────────────────────────────────────────
# A stock upgrade step that blocks the worker (socket read OR waitForConstruction's wait())
# froze the heartbeat and got the container restarted by autoheal. The watchdog must interrupt
# any such block, restore the prior SIGALRM handler, and no-op cleanly when disabled.
import signal
import time as _time
from queue_processor import _build_step_watchdog, _BuildStepTimeout


def test_build_step_watchdog_interrupts_a_block():
    t0 = _time.time()
    tripped = False
    try:
        with _build_step_watchdog(1):
            _time.sleep(10)  # stands in for a wedged socket/wait()
    except _BuildStepTimeout:
        tripped = True
    assert tripped, "watchdog should have fired on the long block"
    assert _time.time() - t0 < 3, "should interrupt near the 1s cap, not run the full sleep"


def test_build_step_watchdog_restores_handler_and_passes_through():
    prev = signal.getsignal(signal.SIGALRM)
    with _build_step_watchdog(5):
        _time.sleep(0.02)  # completes well inside the cap → no trip
    assert signal.getsignal(signal.SIGALRM) is prev, "prior SIGALRM handler must be restored"


def test_build_step_watchdog_disabled_is_a_noop():
    prev = signal.getsignal(signal.SIGALRM)
    with _build_step_watchdog(0):  # disabled → never arms the alarm
        pass
    assert signal.getsignal(signal.SIGALRM) is prev


# ── Upgrade step: direct UpgradeExistingBuilding POST (#4) ───────────────────
# The step used to call the stock expandBuilding, which waits for the building to finish and
# tripped the 150 s watchdog on every successful start. It now posts the upgrade itself.
import contextlib
import json as _json
import empire_utils as _eu


def _city(busy=False, completed=0):
    # city["position"] is indexed by the building position: the warehouse sits at slot 3
    empty = [{"name": "", "building": "buildingGround", "position": i, "level": 0, "isBusy": False}
             for i in range(3)]
    return {"cityName": "Capital", "freeCitizens": 50, "position": empty + [
        {"name": "Armazém", "building": "warehouse", "position": 3, "level": 12,
         "canUpgrade": True, "isMaxLevel": False, "isBusy": busy, "completed": completed},
    ]}


class _Session:
    def __init__(self, cities, post_resp=""):
        self.cities, self.post_resp, self.posts = list(cities), post_resp, []

    def get(self, url, *a, **k):
        return self.cities.pop(0)

    def post(self, *a, params=None, **k):
        self.posts.append(params)
        return self.post_resp


class _Log:
    """Collects what the step logs. The module logger may not propagate to caplog
    (it depends on how the ikabot package configured it), so the tests read this instead."""
    def __init__(self):
        self.lines = []

    def _add(self, msg, *args, **kwargs):
        self.lines.append(msg % args if args else msg)

    debug = info = warning = error = _add


def _run_step(monkeypatch, item, session, log=None):
    data = {"enabled": True, "queues": {"Capital": [item]}, "inProgress": {}, "transportErrors": {}}
    saved = {}
    monkeypatch.setattr(queue_processor, "_load_queue", lambda: data)
    monkeypatch.setattr(queue_processor, "_save_queue", lambda d: saved.update(d))
    monkeypatch.setattr(queue_processor, "getCity", lambda html: html)
    monkeypatch.setattr(queue_processor, "_in_active_hours", lambda: True)
    monkeypatch.setattr(queue_processor, "_needs_transport_for_buffer", lambda *a: False)
    monkeypatch.setattr(queue_processor.time, "sleep", lambda s: None)
    monkeypatch.setattr(_eu, "is_paused", lambda: False)
    monkeypatch.setattr(queue_processor, "logger", log or _Log())
    queue_processor.process_building_queue(session, ["101"], {"101": {"name": "Capital"}})
    return data


def test_upgrade_start_records_in_progress_same_cycle(monkeypatch):
    item = {"building": "Armazém", "targetLevel": 14, "failedAttempts": 0}
    s = _Session([_city(), _city(busy=True, completed=1700000000)])
    log = _Log()
    data = _run_step(monkeypatch, item, s, log)
    ip = data["inProgress"]["Capital"]
    assert ip["fromLevel"] == 12 and ip["toLevel"] == 13 and ip["eta"] == 1700000000
    assert item["failedAttempts"] == 0
    started = _eu.lm("queue_started", city="Capital", building="Armazém", from_lv=12, to_lv=13)
    assert started in log.lines


def test_upgrade_post_params_use_the_placeholder(monkeypatch):
    s = _Session([_city(), _city(busy=True)])
    _run_step(monkeypatch, {"building": "Armazém", "targetLevel": 14}, s)
    assert s.posts == [{
        "action": "UpgradeExistingBuilding", "actionRequest": "TEST", "cityId": "101",
        "position": 3, "level": 12, "currentCityId": "101", "backgroundView": "city",
        "templateView": "warehouse", "ajax": 1,
    }]


def test_upgrade_start_resets_previous_failures(monkeypatch):
    item = {"building": "Armazém", "targetLevel": 14, "failedAttempts": 3}
    _run_step(monkeypatch, item, _Session([_city(), _city(busy=True)]))
    assert item["failedAttempts"] == 0


def test_upgrade_refused_counts_one_failure_and_logs_feedback(monkeypatch):
    item = {"building": "Armazém", "targetLevel": 14, "failedAttempts": 0}
    resp = _json.dumps([["provideFeedback", [{"type": 11, "text": "Recursos insuficientes"}]]])
    log = _Log()
    data = _run_step(monkeypatch, item, _Session([_city(), _city(busy=False)], post_resp=resp), log)
    assert item["failedAttempts"] == 1
    assert "Capital" not in data["inProgress"]
    assert any("Recursos insuficientes" in line for line in log.lines)


def _hang(secs):
    """A watchdog that always trips, standing in for a step that hangs past the cap."""
    @contextlib.contextmanager
    def _cm():
        raise queue_processor._BuildStepTimeout()
        yield
    return _cm()


def test_upgrade_timeout_counts_one_failure_and_keeps_the_item(monkeypatch):
    monkeypatch.setattr(queue_processor, "_build_step_watchdog", _hang)
    item = {"building": "Armazém", "targetLevel": 14, "failedAttempts": 0}
    s = _Session([_city()])
    data = _run_step(monkeypatch, item, s)
    assert item["failedAttempts"] == 1
    assert data["queues"]["Capital"] == [item]
    assert s.posts == []


def test_upgrade_fifth_timeout_in_a_row_drops_the_item(monkeypatch):
    # Before #36 the timeout branch added a failure without checking the limit
    monkeypatch.setattr(queue_processor, "_build_step_watchdog", _hang)
    item = {"building": "Armazém", "targetLevel": 14, "failedAttempts": 4}
    data = _run_step(monkeypatch, item, _Session([_city()]))
    assert item["failedAttempts"] == 5
    assert data["queues"]["Capital"] == []


# ── Transport wake-ups only for cities waiting to build ───────────────────────

def _movements(tmp_path, monkeypatch, *arrivals):
    import json, time
    now = time.time()
    moves = [{"isOwn": True, "direction": "->", "destination": f"{city} (50:50)",
              "arrivalTime": now + secs} for city, secs in arrivals]
    (tmp_path / "movements.json").write_text(json.dumps(moves))
    monkeypatch.setattr(queue_processor, "LOGS_DIR", str(tmp_path))
    return now


def test_arrival_at_a_busy_city_does_not_wake_the_building_pass(tmp_path, monkeypatch):
    """A consolidation freighter landing in a city that is already building used to wake the
    whole pass (one city view per queued city) every time a load arrived."""
    _movements(tmp_path, monkeypatch, ("Hub", 600), ("Hub", 1200))
    data = {"queues": {"Hub": [{"building": "Warehouse", "targetLevel": 33}]},
            "inProgress": {"Hub": {"building": "Warehouse", "eta": 9e12}}}
    assert queue_processor._get_next_transport_eta(data) is None


def test_arrival_at_a_waiting_city_still_wakes_it(tmp_path, monkeypatch):
    now = _movements(tmp_path, monkeypatch, ("Hub", 600), ("Dryport", 900), ("Dryport", 300))
    data = {"queues": {"Hub": [{"building": "Warehouse", "targetLevel": 33}],
                       "Dryport": [{"building": "Port", "targetLevel": 10}]},
            "inProgress": {"Hub": {"building": "Warehouse", "eta": 9e12}}}
    assert queue_processor._get_next_transport_eta(data) == now + 300


def test_arrival_at_a_city_without_queue_is_ignored(tmp_path, monkeypatch):
    _movements(tmp_path, monkeypatch, ("Homeport", 300))
    data = {"queues": {"Homeport": []}, "inProgress": {}}
    assert queue_processor._get_next_transport_eta(data) is None


def test_every_wake_kind_has_a_log_label():
    import empire_utils as eu
    for kind in ("transport", "spy", "farm"):
        assert "sleep_kind_" + kind in eu._LM
