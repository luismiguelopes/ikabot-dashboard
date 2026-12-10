"""spy_counts_due: the safehouse counts (~14 requests) are read every cycle only while
something uses them; a quiet empire reads them every SPY_COUNTS_QUIET_SECS."""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import espionage_manager as em

NOW = 1_800_000_000


def _city(**kw):
    c = {"inDefense": 40, "deployed": 0, "freeSlots": 0, "trainable": 40}
    c.update(kw)
    return c


@pytest.fixture
def env(monkeypatch):
    state = {
        "counts": {"lastUpdated": NOW - 1800, "byCityId": {"1": _city(), "2": _city()}},
        "missions": [{"state": "DONE"}, {"state": "FAILED"}, {"state": "RECALLED"}],
        "dispatch": [], "recall": [],
        "farm": [{"enabled": 1, "state": "IDLE", "next_run_at": NOW + 15 * 3600},
                 {"enabled": 0, "state": "IDLE", "next_run_at": 0}],
    }
    monkeypatch.setattr(em, "_load_spy_counts", lambda: state["counts"])
    monkeypatch.setattr(em, "_load_missions", lambda: {"missions": state["missions"]})
    monkeypatch.setattr(em, "_dispatch_queue_items", lambda: state["dispatch"])
    monkeypatch.setattr(em, "_recall_queue_items", lambda: state["recall"])
    fake_db = types.ModuleType("db_manager")
    fake_db.farm_list = lambda: state["farm"]
    monkeypatch.setitem(sys.modules, "db_manager", fake_db)
    return state


def test_quiet_empire_skips_the_read(env):
    assert em.spy_counts_due(NOW) is False


def test_old_counts_are_read_even_when_quiet(env):
    env["counts"]["lastUpdated"] = NOW - em.SPY_COUNTS_QUIET_SECS
    assert em.spy_counts_due(NOW) is True


def test_never_read_counts_are_read(env):
    env["counts"] = {}
    assert em.spy_counts_due(NOW) is True


def test_a_city_that_failed_to_read_is_read_again(env):
    env["counts"]["byCityId"]["2"]["inDefense"] = None
    assert em.spy_counts_due(NOW) is True


def test_free_slots_keep_the_trainer_fed(env):
    env["counts"]["byCityId"]["1"]["freeSlots"] = 3
    assert em.spy_counts_due(NOW) is True


@pytest.mark.parametrize("state", ["TRAVELING", "WAITING_AT_CITY", "EXECUTING_GARRISON"])
def test_live_mission_needs_counts(env, state):
    env["missions"].append({"state": state})
    assert em.spy_counts_due(NOW) is True


@pytest.mark.parametrize("queue", ["dispatch", "recall"])
def test_queued_spy_work_needs_counts(env, queue):
    env[queue].append({"id": 1})
    assert em.spy_counts_due(NOW) is True


def test_farm_target_due_soon_needs_counts(env):
    env["farm"][0]["next_run_at"] = NOW + em._FARM_SOON_SECS - 60
    assert em.spy_counts_due(NOW) is True


def test_farm_target_mid_round_needs_counts(env):
    env["farm"][0]["state"] = "SPYING"
    assert em.spy_counts_due(NOW) is True


def test_disabled_farm_target_does_not_count(env):
    env["farm"] = [{"enabled": 0, "state": "SPYING", "next_run_at": 0}]
    assert em.spy_counts_due(NOW) is False


def test_unreadable_farm_reads_the_counts(env, monkeypatch):
    def boom():
        raise RuntimeError("db locked")
    sys.modules["db_manager"].farm_list = boom
    assert em.spy_counts_due(NOW) is True
