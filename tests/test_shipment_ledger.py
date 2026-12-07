"""
Shipment ledger: resources.json is only rewritten by the full empire cycle, but several
steps of the same cycle ship from it (building queue, manual transports, consolidation,
wine balancer). Cargo that already sailed must not be offered again by a later step.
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

import queue_processor as qp


@pytest.fixture(autouse=True)
def _clean_ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(qp, "_shipments", [])
    monkeypatch.setattr(qp, "LOGS_DIR", str(tmp_path))
    (tmp_path / "own_cities.json").write_text(json.dumps([
        {"name": "Homeport", "cityId": "11"},
        {"name": "Dryport", "cityId": "22"},
    ]))
    yield


def _write_resources(tmp_path, mtime):
    path = tmp_path / "resources.json"
    path.write_text(json.dumps({
        "Homeport": {"Wood": 100000, "Wine": 60000, "Marble": 5000, "Crystal": 0, "Sulfur": 0},
        "Dryport":  {"Wood": 40000, "Wine": 0, "Marble": 0, "Crystal": 0, "Sulfur": 0},
    }))
    os.utime(path, (mtime, mtime))


def test_cargo_shipped_after_snapshot_is_subtracted(tmp_path):
    now = time.time()
    _write_resources(tmp_path, now - 60)
    qp._record_shipment("11", [30000, 0, 8000, 0, 0], at=now)

    res = qp._load_resources_json()

    assert res["Homeport"]["Wood"] == 70000
    assert res["Homeport"]["Marble"] == 0          # never below zero
    assert res["Homeport"]["Wine"] == 60000        # untouched resource
    assert res["Dryport"]["Wood"] == 40000         # untouched city


def test_two_shipments_from_one_city_add_up(tmp_path):
    now = time.time()
    _write_resources(tmp_path, now - 60)
    qp._record_shipment("11", [30000, 0, 0, 0, 0], at=now)
    qp._record_shipment(11, [20000, 10000, 0, 0, 0], at=now + 1)

    res = qp._load_resources_json()

    assert res["Homeport"]["Wood"] == 50000
    assert res["Homeport"]["Wine"] == 50000


def test_shipments_before_a_newer_snapshot_are_dropped(tmp_path):
    now = time.time()
    qp._record_shipment("11", [30000, 0, 0, 0, 0], at=now - 120)
    _write_resources(tmp_path, now - 60)           # empire cycle ran after the dispatch

    res = qp._load_resources_json()

    assert res["Homeport"]["Wood"] == 100000
    assert qp._shipments == []


def test_each_load_returns_a_fresh_copy(tmp_path):
    now = time.time()
    _write_resources(tmp_path, now - 60)
    qp._record_shipment("11", [30000, 0, 0, 0, 0], at=now)

    qp._load_resources_json()
    res = qp._load_resources_json()

    assert res["Homeport"]["Wood"] == 70000        # subtracted once, not per load


def test_unknown_origin_is_ignored(tmp_path):
    now = time.time()
    _write_resources(tmp_path, now - 60)
    qp._record_shipment("99", [30000, 0, 0, 0, 0], at=now)

    res = qp._load_resources_json()

    assert res["Homeport"]["Wood"] == 100000


def test_empty_shipment_is_not_recorded():
    qp._record_shipment("11", [0, 0, 0, 0, 0])
    assert qp._shipments == []


class _FakeSession:
    def __init__(self, feedback_type):
        self.feedback_type = feedback_type

    def get(self, *a, **k):
        return ""

    def post(self, *a, **k):
        params = k.get("params", {})
        if params.get("function") == "loadTransportersWithFreight":
            return json.dumps([None, None, None,
                               ["provideFeedback", [{"type": self.feedback_type, "text": ""}]]])
        return "[]"


@pytest.mark.parametrize("feedback_type,recorded", [(10, True), (11, False)])
def test_dispatch_records_only_on_success(monkeypatch, feedback_type, recorded):
    monkeypatch.setattr(qp, "getCity", lambda html: {"id": "11"})
    monkeypatch.setattr(qp.time, "sleep", lambda s: None)

    ok = qp._dispatch_transport(_FakeSession(feedback_type), "11", "22", "9", 1,
                                [10000, 0, 0, 0, 0])

    assert ok is recorded
    assert bool(qp._shipments) is recorded
    if recorded:
        assert qp._shipments[0][1:] == ("11", [10000, 0, 0, 0, 0])


def test_consolidation_surplus_sees_what_the_queue_already_shipped(tmp_path):
    """The case behind the fix: the building queue ships from Homeport, then the
    consolidation of the same cycle must not offer that cargo again."""
    now = time.time()
    _write_resources(tmp_path, now - 60)
    buffer = [0, 50000, 0, 0, 0]
    reserved = [20000, 0, 0, 0, 0]                 # Homeport's own queued upgrade

    before = qp._load_resources_json()["Homeport"]
    stock_before = [before[k] for k in qp._RESOURCES_ENG]
    import transport_manager as tm
    assert tm._calc_surplus(stock_before, buffer, reserved)[0] == 80000

    qp._record_shipment("11", [70000, 0, 0, 0, 0], at=now)   # queue transport to Dryport

    after = qp._load_resources_json()["Homeport"]
    stock_after = [after[k] for k in qp._RESOURCES_ENG]
    surplus = tm._calc_surplus(stock_after, buffer, reserved)
    assert surplus[0] == 10000                     # 30k left − 20k kept for its own queue
