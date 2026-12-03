"""
#16, step 1: pin down how queue_settings.json is read and written TODAY, before it moves to the
settings registry. The active hours in this file are the one window for everything the bot does
in the game (P13.32), so the move must not change a single answer below.

Covered on both sides:
  • bot (queue_processor): _get_active_hours / _in_active_hours / _in_scan_hours /
    _secs_until_active / _get_resource_buffer, including invalid and missing values and the
    env fallback (dashboard setting → QUEUE_ACTIVE_HOURS → SCAN_ACTIVE_HOURS → always);
  • dashboard (app.py): GET /api/building-queue and POST /api/building-queue/settings;
  • the contract: what the dashboard saves is what the bot reads.

The two defects found in step 1 (a file holding JSON that is not an object crashed the bot's
active-hours checks and made the dashboard save fail) were fixed in steps 3 and 4; their tests
now hold the fixed behaviour.
"""
import json
import os
import subprocess
import sys
import types

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.modules.setdefault("telegram_notifier", types.ModuleType("telegram_notifier"))

import db_manager
import settings_registry   # the real module, before ikabot_gui/ (empty placeholders) is on the path
from conftest import setup_db
import queue_processor as qp

sys.path.insert(0, os.path.join(_ROOT, "ikabot_gui"))
import app as flask_app

assert hasattr(settings_registry, "SPECS"), "imported the empty dashboard placeholder module"

ENV_WINDOW = (8, 22)          # a fallback distinct from every file value used below


# ── helpers ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def bot(monkeypatch, tmp_path):
    """The bot reading a queue_settings.json in tmp, a fresh (empty) queue database and an
    env window of 8–22. Returns a writer for the file: dict/list → JSON, str → raw text."""
    setup_db(tmp_path)
    path = tmp_path / "queue_settings.json"
    monkeypatch.setattr(qp, "QUEUE_SETTINGS_PATH", str(path))
    monkeypatch.setattr(qp, "ACTIVE_HOURS_START", ENV_WINDOW[0])
    monkeypatch.setattr(qp, "ACTIVE_HOURS_END", ENV_WINDOW[1])

    def write(content):
        path.write_text(content if isinstance(content, str) else json.dumps(content))
    write.path = path
    return write


def _at(monkeypatch, hour, minute=0, second=0):
    class _T:
        tm_hour, tm_min, tm_sec = hour, minute, second
    monkeypatch.setattr(qp.time, "localtime", lambda *a: _T())


def _client(monkeypatch, tmp_path):
    setup_db(tmp_path)
    monkeypatch.setattr(flask_app, "_db", db_manager)
    monkeypatch.setattr(flask_app, "LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(flask_app, "QUEUE_SETTINGS_JSON_PATH", str(tmp_path / "queue_settings.json"))
    flask_app.app.config["TESTING"] = True
    return flask_app.app.test_client()


def _saved(tmp_path):
    return json.loads((tmp_path / "queue_settings.json").read_text())


# ── bot: active hours ────────────────────────────────────────────────────────────

def test_window_from_the_file(bot):
    bot({"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [0, 0, 0, 0, 0]})
    assert qp._get_active_hours() == (6, 24)


@pytest.mark.parametrize("content", [
    None,                                            # no file at all
    {},                                              # file without the key
    {"activeHours": None},
    {"activeHours": {}},                             # empty dict is falsy → env
    {"activeHours": [7, 23]},                        # not a dict
    {"activeHours": "7-23"},
    {"activeHours": {"start": 22, "end": 6}},        # inverted: the window cannot cross midnight
    {"activeHours": {"start": 7, "end": 7}},         # empty
    {"activeHours": {"start": 7, "end": 25}},        # past the end of the day
    {"activeHours": {"start": -1, "end": 23}},
    {"activeHours": {"start": "a", "end": 23}},      # unreadable
    {"activeHours": {"start": None, "end": 23}},
    {"resourceBuffer": [1, 2, 3, 4, 5]},             # only the other key
    "",                                              # empty file
    "{not json",                                     # corrupted file
], ids=lambda c: "missing-file" if c is None else repr(c)[:40])
def test_unusable_window_falls_back_to_env(bot, content):
    if content is not None:
        bot(content)
    assert qp._get_active_hours() == ENV_WINDOW


@pytest.mark.parametrize("stored, expected", [
    ({"start": "7", "end": "23"}, (7, 23)),          # numeric strings are read
    ({"start": 7.9, "end": 23.2}, (7, 23)),          # floats are truncated
    ({"start": 0, "end": 24}, (0, 24)),              # explicit "always" overrides the env
    ({"start": 10}, (10, ENV_WINDOW[1])),            # a missing half comes from the env
    ({"end": 20}, (ENV_WINDOW[0], 20)),
    ({"start": 7, "end": 23, "extra": 1}, (7, 23)),  # unknown keys inside are ignored
])
def test_window_values_read_today(bot, stored, expected):
    bot({"activeHours": stored})
    assert qp._get_active_hours() == expected


def test_partial_window_that_ends_up_inverted_falls_back(bot):
    bot({"activeHours": {"start": 23}})              # 23 → env end 22: inverted
    assert qp._get_active_hours() == ENV_WINDOW


def test_bool_hours_are_read_as_numbers_today(bot):
    # True is an int subclass: {"start": true} is read as hour 1. Harmless today (the dashboard
    # never writes booleans) but recorded so a change of behaviour here is a conscious one.
    bot({"activeHours": {"start": True, "end": 23}})
    assert qp._get_active_hours() == (1, 23)


@pytest.mark.parametrize("content", [[1, 2], "42", '"text"', "null"])
def test_non_object_file_falls_back_to_env(bot, content):
    # Crashed every active-hours check (AttributeError) until step 4 (#16).
    bot(content if isinstance(content, str) else json.dumps(content))
    assert qp._get_active_hours() == ENV_WINDOW
    assert qp._get_resource_buffer() == [0, 0, 0, 0, 0]
    assert qp._in_active_hours() in (True, False)


def test_the_legacy_queue_fallback_never_supplies_settings(bot):
    """The fallback to building_queue.json now reads the queue database, which keeps no
    activeHours/resourceBuffer — so with no settings file the env decides. This is why the
    fallback can go."""
    q = db_manager.load_queue()
    q["activeHours"] = {"start": 1, "end": 2}
    q["resourceBuffer"] = [9, 9, 9, 9, 9]
    db_manager.save_queue(q)
    assert "activeHours" not in db_manager.load_queue()
    assert qp._get_active_hours() == ENV_WINDOW
    assert qp._get_resource_buffer() == [0, 0, 0, 0, 0]


def test_file_is_read_on_every_call(bot):
    """A change saved in the dashboard applies on the bot's next check, without a restart."""
    bot({"activeHours": {"start": 7, "end": 23}})
    assert qp._get_active_hours() == (7, 23)
    bot({"activeHours": {"start": 9, "end": 21}})
    assert qp._get_active_hours() == (9, 21)


# ── bot: in/out of the window ────────────────────────────────────────────────────

@pytest.mark.parametrize("window, hour, inside", [
    ((6, 24), 5, False), ((6, 24), 6, True), ((6, 24), 23, True), ((6, 24), 0, False),
    ((7, 23), 22, True), ((7, 23), 23, False),       # the end hour is excluded
    ((0, 24), 3, True),
    ((0, 1), 0, True), ((0, 1), 1, False),
])
def test_in_active_hours_at_the_edges(bot, monkeypatch, window, hour, inside):
    bot({"activeHours": {"start": window[0], "end": window[1]}})
    _at(monkeypatch, hour, 59, 59)
    assert qp._in_active_hours() is inside
    assert qp._in_scan_hours() is inside             # one window for everything (P13.32)


def test_always_window_does_not_look_at_the_clock(bot, monkeypatch):
    bot({"activeHours": {"start": 0, "end": 24}})

    def boom(*a):
        raise AssertionError("clock read")
    monkeypatch.setattr(qp.time, "localtime", boom)
    assert qp._in_active_hours() is True


def test_env_window_applies_without_a_file(bot, monkeypatch):
    _at(monkeypatch, 7)
    assert qp._in_active_hours() is False            # env 8–22
    _at(monkeypatch, 8)
    assert qp._in_active_hours() is True


@pytest.mark.parametrize("hour, minute, second, expected", [
    (3, 30, 0, 3 * 3600 + 30 * 60),                  # before the window: same day
    (23, 15, 10, 8 * 3600 - 15 * 60 - 10),           # after it: tomorrow
    (12, 0, 0, 0),                                   # inside
])
def test_seconds_until_the_window_opens(bot, monkeypatch, hour, minute, second, expected):
    bot({"activeHours": {"start": 7, "end": 23}})
    _at(monkeypatch, hour, minute, second)
    assert qp._secs_until_active() == expected


# ── bot: resource buffer ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("stored, expected", [
    ([0, 50000, 0, 5000, 5000], [0, 50000, 0, 5000, 5000]),
    ([-5, 1, 2, 3, 4], [0, 1, 2, 3, 4]),             # negatives become 0
    (["10", 1, 2, 3, 4], [10, 1, 2, 3, 4]),          # numeric strings are read
    ([1.9, 1, 2, 3, 4], [1, 1, 2, 3, 4]),            # floats are truncated
    ([1, 2, 3, 4], [0, 0, 0, 0, 0]),                 # wrong length → no buffer at all
    ([1, 2, 3, 4, 5, 6], [0, 0, 0, 0, 0]),
    (["a", 1, 2, 3, 4], [0, 0, 0, 0, 0]),            # one unreadable value voids the list
    ([None, 1, 2, 3, 4], [0, 0, 0, 0, 0]),
    ({"wood": 1}, [0, 0, 0, 0, 0]),
    (None, [0, 0, 0, 0, 0]),
])
def test_resource_buffer_values(bot, stored, expected):
    bot({"resourceBuffer": stored})
    assert qp._get_resource_buffer() == expected


def test_resource_buffer_without_a_file(bot):
    assert qp._get_resource_buffer() == [0, 0, 0, 0, 0]


def test_buffer_and_window_are_read_independently(bot):
    bot({"activeHours": {"start": 22, "end": 6}, "resourceBuffer": [1, 2, 3, 4, 5]})
    assert qp._get_active_hours() == ENV_WINDOW
    assert qp._get_resource_buffer() == [1, 2, 3, 4, 5]


# ── env fallback chain (decided once, when empire_utils is imported) ────────────

def _env_window(**env):
    full = {k: v for k, v in os.environ.items() if k not in ("QUEUE_ACTIVE_HOURS", "SCAN_ACTIVE_HOURS")}
    full.update(env)
    full["IKABOT_NO_FILE_LOG"] = "1"
    full["PYTHONPATH"] = os.pathsep.join([_ROOT, os.path.join(_ROOT, "bot"), os.path.join(_ROOT, "ikabot")])
    out = subprocess.run(
        [sys.executable, "-c",
         "import empire_utils as e; print(e.ACTIVE_HOURS_START, e.ACTIVE_HOURS_END)"],
        env=full, cwd=_ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    s, e = out.stdout.split()[-2:]
    return int(s), int(e)


@pytest.mark.parametrize("env, expected", [
    ({}, (0, 24)),                                                   # nothing set: always
    ({"QUEUE_ACTIVE_HOURS": "7-23"}, (7, 23)),
    ({"SCAN_ACTIVE_HOURS": "9-21"}, (9, 21)),                        # fallback name
    ({"QUEUE_ACTIVE_HOURS": "7-23", "SCAN_ACTIVE_HOURS": "9-21"}, (7, 23)),   # QUEUE wins
    ({"QUEUE_ACTIVE_HOURS": "", "SCAN_ACTIVE_HOURS": "9-21"}, (9, 21)),       # empty = unset
    ({"QUEUE_ACTIVE_HOURS": "23-7"}, (0, 24)),                       # invalid: always
    ({"QUEUE_ACTIVE_HOURS": "x", "SCAN_ACTIVE_HOURS": "9-21"}, (0, 24)),      # invalid QUEUE is NOT skipped
])
def test_env_fallback_chain(env, expected):
    assert _env_window(**env) == expected


# ── dashboard: GET /api/building-queue ───────────────────────────────────────────

def test_get_without_a_file_shows_no_window_and_no_buffer(monkeypatch, tmp_path):
    # Step 3 (#16): the buffer now comes through the registry, so it is always there — zeros
    # when nothing is stored, which is what both readers in the frontend already fell back to.
    d = _client(monkeypatch, tmp_path).get("/api/building-queue").get_json()
    assert "activeHours" not in d
    assert d["resourceBuffer"] == [0, 0, 0, 0, 0]


def test_get_merges_the_file_into_the_queue(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text(json.dumps(
        {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [0, 50000, 0, 5000, 5000]}))
    d = c.get("/api/building-queue").get_json()
    assert d["activeHours"] == {"start": 6, "end": 24}
    assert d["resourceBuffer"] == [0, 50000, 0, 5000, 5000]
    assert "queues" in d and "_base" not in d


def test_get_passes_stored_values_through_unchecked(monkeypatch, tmp_path):
    # The dashboard shows what is stored, even a window the bot would ignore.
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text(json.dumps({"activeHours": {"start": 22, "end": 6}}))
    assert c.get("/api/building-queue").get_json()["activeHours"] == {"start": 22, "end": 6}


@pytest.mark.parametrize("raw", ['{"activeHours": "7-23", "resourceBuffer": [1, 2]}', "[1, 2]", "null"])
def test_get_never_hands_the_form_junk(monkeypatch, tmp_path, raw):
    # The form reads activeHours.start/.end and a 5-item buffer; junk used to reach it as is
    # (and a file that is not an object broke the page).
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text(raw)
    d = c.get("/api/building-queue").get_json()
    assert "activeHours" not in d and d["resourceBuffer"] == [0, 0, 0, 0, 0]


def test_get_with_a_corrupted_file(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text("{not json")
    r = c.get("/api/building-queue")
    assert r.status_code == 200 and "activeHours" not in r.get_json()


# ── dashboard: POST /api/building-queue/settings ─────────────────────────────────

def _post(c, body):
    return c.post("/api/building-queue/settings", json=body)


def test_post_saves_both_settings(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    r = _post(c, {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [0, 50000, 0, 5000, 5000]})
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    assert _saved(tmp_path) == {"activeHours": {"start": 6, "end": 24},
                                "resourceBuffer": [0, 50000, 0, 5000, 5000]}


def test_post_of_one_setting_keeps_the_other(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _post(c, {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [1, 2, 3, 4, 5]})
    _post(c, {"resourceBuffer": [5, 4, 3, 2, 1]})
    assert _saved(tmp_path) == {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [5, 4, 3, 2, 1]}
    _post(c, {"activeHours": {"start": 7, "end": 23}})
    assert _saved(tmp_path) == {"activeHours": {"start": 7, "end": 23}, "resourceBuffer": [5, 4, 3, 2, 1]}


@pytest.mark.parametrize("hours", [
    {"start": 22, "end": 6}, {"start": 7, "end": 7}, {"start": 7, "end": 25}, {"start": -1, "end": 23},
    {"start": "a", "end": 23}, {"start": None, "end": 23},
])
def test_post_refuses_a_bad_window_and_keeps_the_file(monkeypatch, tmp_path, hours):
    c = _client(monkeypatch, tmp_path)
    _post(c, {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [1, 2, 3, 4, 5]})
    r = _post(c, {"activeHours": hours, "resourceBuffer": [9, 9, 9, 9, 9]})
    assert r.status_code == 400 and r.get_json()["error"]
    # nothing at all is saved — not even the valid buffer sent alongside
    assert _saved(tmp_path) == {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [1, 2, 3, 4, 5]}


def test_post_window_with_missing_halves(monkeypatch, tmp_path):
    # the dashboard fills a missing half with the whole day (0 / 24), not with the env window
    c = _client(monkeypatch, tmp_path)
    _post(c, {"activeHours": {"start": 7}})
    assert _saved(tmp_path)["activeHours"] == {"start": 7, "end": 24}
    _post(c, {"activeHours": {"end": 20}})
    assert _saved(tmp_path)["activeHours"] == {"start": 0, "end": 20}


def test_post_reads_numeric_strings_and_stores_numbers(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    _post(c, {"activeHours": {"start": "7", "end": "23"}, "resourceBuffer": ["1", 2, 3, 4, -5]})
    assert _saved(tmp_path) == {"activeHours": {"start": 7, "end": 23}, "resourceBuffer": [1, 2, 3, 4, 0]}


@pytest.mark.parametrize("body", [
    {"activeHours": [7, 23]},                        # not a dict: ignored
    {"activeHours": None},
    {"resourceBuffer": [1, 2, 3, 4]},                # wrong length: ignored
    {"resourceBuffer": ["a", 1, 2, 3, 4]},           # unreadable: ignored
    {"resourceBuffer": None},
    {},
    {"somethingElse": 1},                            # unknown keys are not stored
])
def test_post_ignores_unusable_parts(monkeypatch, tmp_path, body):
    c = _client(monkeypatch, tmp_path)
    _post(c, {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [1, 2, 3, 4, 5]})
    r = _post(c, body)
    assert r.status_code == 200
    assert _saved(tmp_path) == {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [1, 2, 3, 4, 5]}


def test_post_keeps_unknown_keys_already_in_the_file(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text(json.dumps({"note": "x", "resourceBuffer": [1, 2, 3, 4, 5]}))
    _post(c, {"activeHours": {"start": 7, "end": 23}})
    assert _saved(tmp_path) == {"note": "x", "resourceBuffer": [1, 2, 3, 4, 5],
                                "activeHours": {"start": 7, "end": 23}}


def test_post_over_a_corrupted_file_starts_again(monkeypatch, tmp_path):
    # Step 3 (#16): a save through the registry always writes the buffer (zeros = none).
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text("{not json")
    assert _post(c, {"activeHours": {"start": 7, "end": 23}}).status_code == 200
    assert _saved(tmp_path) == {"activeHours": {"start": 7, "end": 23}, "resourceBuffer": [0, 0, 0, 0, 0]}


def test_post_without_a_json_body(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    r = c.post("/api/building-queue/settings", data="", content_type="application/json")
    assert r.status_code in (200, 400)
    assert not (tmp_path / "queue_settings.json").exists() or _saved(tmp_path) == {}


@pytest.mark.parametrize("raw", ["[1, 2]", "null", "42"])
def test_post_over_a_non_object_file(monkeypatch, tmp_path, raw):
    # Was a 500 until step 3 (#16).
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text(raw)
    r = _post(c, {"activeHours": {"start": 7, "end": 23}})
    assert r.status_code == 200
    assert _saved(tmp_path) == {"activeHours": {"start": 7, "end": 23}, "resourceBuffer": [0, 0, 0, 0, 0]}


@pytest.mark.parametrize("body", [[1, 2], "text", 5])
def test_post_with_a_body_that_is_not_an_object(monkeypatch, tmp_path, body):
    c = _client(monkeypatch, tmp_path)
    _post(c, {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [1, 2, 3, 4, 5]})
    assert c.post("/api/building-queue/settings", json=body).status_code == 200
    assert _saved(tmp_path) == {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [1, 2, 3, 4, 5]}


def test_post_of_the_buffer_alone_does_not_invent_a_window(monkeypatch, tmp_path):
    # No window stored means the env window: saving only the buffer must not write one.
    c = _client(monkeypatch, tmp_path)
    _post(c, {"resourceBuffer": [1, 2, 3, 4, 5]})
    assert _saved(tmp_path) == {"resourceBuffer": [1, 2, 3, 4, 5]}


def test_the_form_round_trip(monkeypatch, tmp_path):
    """What the settings form does: GET, then POST both values back unchanged, then GET."""
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text(json.dumps(
        {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [0, 50000, 0, 5000, 5000]}))
    before = c.get("/api/building-queue").get_json()
    form = {"activeHours": before["activeHours"], "resourceBuffer": before["resourceBuffer"]}
    assert _post(c, form).get_json() == {"ok": True}
    assert _saved(tmp_path) == {"activeHours": {"start": 6, "end": 24},
                                "resourceBuffer": [0, 50000, 0, 5000, 5000]}
    after = c.get("/api/building-queue").get_json()
    assert (after["activeHours"], after["resourceBuffer"]) == (before["activeHours"], before["resourceBuffer"])


def test_dashboard_no_longer_reads_the_queue_for_settings(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    # The old fallback copied these keys from the queue when the file was missing; even a queue
    # that carried them must not leak into the saved settings now.
    monkeypatch.setattr(flask_app, "_load_building_queue",
                        lambda: {"queues": {}, "activeHours": {"start": 1, "end": 2}, "resourceBuffer": [9] * 5})
    _post(c, {"resourceBuffer": [1, 2, 3, 4, 5]})
    assert _saved(tmp_path) == {"resourceBuffer": [1, 2, 3, 4, 5]}


# ── the contract: what the dashboard saves is what the bot reads ─────────────────

@pytest.mark.parametrize("body, window, buffer", [
    ({"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [0, 50000, 0, 5000, 5000]},
     (6, 24), [0, 50000, 0, 5000, 5000]),
    ({"activeHours": {"start": 0, "end": 24}}, (0, 24), [0, 0, 0, 0, 0]),
    ({"resourceBuffer": [1, 2, 3, 4, 5]}, ENV_WINDOW, [1, 2, 3, 4, 5]),
])
def test_bot_reads_what_the_dashboard_saved(monkeypatch, tmp_path, bot, body, window, buffer):
    c = _client(monkeypatch, tmp_path)
    assert _post(c, body).status_code == 200
    assert flask_app.QUEUE_SETTINGS_JSON_PATH == qp.QUEUE_SETTINGS_PATH
    assert qp._get_active_hours() == window
    assert qp._get_resource_buffer() == buffer


def test_both_sides_use_the_same_file_name():
    assert os.path.basename(flask_app.QUEUE_SETTINGS_JSON_PATH) == os.path.basename(qp.QUEUE_SETTINGS_PATH) \
        == "queue_settings.json"


# ═════════════════════════════════════════════════════════════════════════════════
# #16, step 2: the "queue" entry in the settings registry. Nothing uses it yet; the tests
# below prove it gives the bot's exact answers, so steps 3–4 can switch over safely.
# ═════════════════════════════════════════════════════════════════════════════════

import random

import empire_utils

reg = settings_registry


def _registry_answers(path, env=ENV_WINDOW):
    s = reg.load("queue", str(path))
    return reg.resolve_hour_window(s["activeHours"], env), s["resourceBuffer"]


def _legacy_answers():
    """The bot's reading BEFORE #16, frozen here as the reference the registry is held to (the
    live code now goes through the registry, so comparing with it alone would prove nothing).
    Its fallback to the queue database is left out: it never supplied these keys (step 1)."""
    try:
        with open(qp.QUEUE_SETTINGS_PATH) as f:
            settings = json.load(f)
    except Exception:
        settings = {}
    env = (qp.ACTIVE_HOURS_START, qp.ACTIVE_HOURS_END)
    window = env
    ah = settings.get("activeHours")                 # AttributeError for a non-object file
    if ah and isinstance(ah, dict):
        try:
            s, e = int(ah.get("start", env[0])), int(ah.get("end", env[1]))
            if 0 <= s < e <= 24:
                window = (s, e)
        except (ValueError, TypeError):
            pass
    buf = settings.get("resourceBuffer")
    buffer = [0, 0, 0, 0, 0]
    if isinstance(buf, list) and len(buf) == 5:
        try:
            buffer = [max(0, int(b)) for b in buf]
        except (ValueError, TypeError):
            pass
    return window, buffer


def _bot_answers():
    return qp._get_active_hours(), qp._get_resource_buffer()


def _old_answers():
    """The legacy answer — and the live bot must give the very same one."""
    legacy = _legacy_answers()
    assert _bot_answers() == legacy
    return legacy


# Every stored value the step-1 tests use, plus the awkward ones.
_WINDOWS = [
    {"start": 6, "end": 24}, {"start": 0, "end": 24}, {"start": 7, "end": 23}, {"start": 0, "end": 1},
    None, {}, [7, 23], "7-23", 7,
    {"start": 22, "end": 6}, {"start": 7, "end": 7}, {"start": 7, "end": 25}, {"start": -1, "end": 23},
    {"start": "a", "end": 23}, {"start": None, "end": 23}, {"start": "7", "end": "23"},
    {"start": "7.5", "end": 23}, {"start": 7.9, "end": 23.2}, {"start": 10}, {"end": 20}, {"start": 23},
    {"start": True, "end": 23}, {"start": 7, "end": 23, "extra": 1}, {"extra": 1},
    {"start": [], "end": 23}, {"start": {}, "end": 23},
]
_BUFFERS = [
    [0, 50000, 0, 5000, 5000], [-5, 1, 2, 3, 4], ["10", 1, 2, 3, 4], [1.9, 1, 2, 3, 4], [1, 2, 3, 4],
    [1, 2, 3, 4, 5, 6], ["a", 1, 2, 3, 4], [None, 1, 2, 3, 4], {"wood": 1}, None, [True, 0, 0, 0, 0], [],
    "12345",
]
_MISSING = object()


def _file(window, buffer):
    d = {}
    if window is not _MISSING:
        d["activeHours"] = window
    if buffer is not _MISSING:
        d["resourceBuffer"] = buffer
    return d


@pytest.mark.parametrize("window", _WINDOWS + [_MISSING], ids=lambda w: "missing" if w is _MISSING else repr(w)[:30])
@pytest.mark.parametrize("buffer", [_MISSING, [1, 2, 3, 4, 5], [1, 2]], ids=["nobuf", "buf", "badbuf"])
def test_registry_gives_the_bots_exact_answers(bot, window, buffer):
    bot(_file(window, buffer))
    assert _registry_answers(bot.path) == _old_answers()


@pytest.mark.parametrize("buffer", _BUFFERS, ids=lambda b: repr(b)[:30])
def test_registry_buffer_matches_the_bot(bot, buffer):
    bot({"resourceBuffer": buffer})
    assert _registry_answers(bot.path) == _old_answers()


@pytest.mark.parametrize("raw", ["", "{not json", "{}", '{"activeHours": {"start": 7, "end": 23}}'])
def test_registry_matches_the_bot_on_raw_files(bot, raw):
    bot(raw)
    assert _registry_answers(bot.path) == _old_answers()


def test_registry_matches_the_bot_without_a_file(bot):
    assert _registry_answers(bot.path) == _old_answers()


@pytest.mark.parametrize("env", [(0, 24), (7, 23), (8, 22)])
def test_registry_matches_the_bot_for_other_env_windows(bot, monkeypatch, env):
    monkeypatch.setattr(qp, "ACTIVE_HOURS_START", env[0])
    monkeypatch.setattr(qp, "ACTIVE_HOURS_END", env[1])
    for window in _WINDOWS + [_MISSING]:
        bot(_file(window, _MISSING))
        assert _registry_answers(bot.path, env) == _old_answers(), window


def _random_value(rng, depth=0):
    pick = rng.randrange(12)
    if pick < 4:
        return rng.randint(-3, 27)
    if pick == 4:
        return rng.choice([None, True, False])
    if pick == 5:
        return rng.choice(["7", "23", "a", "", "7.5", " 8 ", "-1", "24"])
    if pick == 6:
        return rng.choice([7.9, -0.5, 23.99, 1e3, float("nan")])
    if pick == 7 and depth < 2:
        return [_random_value(rng, depth + 1) for _ in range(rng.choice([0, 4, 5, 5, 5, 6]))]
    if depth < 2:
        return {k: _random_value(rng, depth + 1)
                for k in rng.sample(["start", "end", "extra"], rng.randint(0, 3))}
    return rng.randint(0, 24)


def test_registry_matches_the_bot_on_random_files(bot, monkeypatch):
    """5000 random files (fixed seed, so a failure reproduces). Wherever the pre-#16 code gave an
    answer, the registry and the live bot must give the same one; where it crashed (a file that
    is not a JSON object), they must give the env window and no buffer."""
    rng = random.Random(16)
    crashes = 0
    for i in range(5000):
        env = rng.choice([(0, 24), (7, 23), ENV_WINDOW])
        monkeypatch.setattr(qp, "ACTIVE_HOURS_START", env[0])
        monkeypatch.setattr(qp, "ACTIVE_HOURS_END", env[1])
        if rng.random() < 0.05:
            content = _random_value(rng)                              # maybe not an object at all
        else:
            content = {k: _random_value(rng) for k in
                       rng.sample(["activeHours", "resourceBuffer", "other"], rng.randint(0, 3))}
            if rng.random() < 0.7:
                content["activeHours"] = {k: _random_value(rng, 2) for k in
                                          rng.sample(["start", "end"], rng.randint(0, 2))}
        bot.path.write_text(json.dumps(content))
        new = _registry_answers(bot.path, env)
        assert _bot_answers() == new, (i, content, env)              # the live bot never crashes
        try:
            old = _legacy_answers()
        except AttributeError:
            crashes += 1
            assert not isinstance(content, dict), content
            assert new == (env, [0, 0, 0, 0, 0]), content
            continue
        assert new == old, (i, content, env)
    assert crashes, "the generator should also produce files that are not JSON objects"


def test_non_object_files_read_as_no_settings(bot):
    for raw in ("[1, 2]", "42", '"text"', "null", "true"):
        bot(raw)
        assert _registry_answers(bot.path) == (ENV_WINDOW, [0, 0, 0, 0, 0])


def test_values_too_large_for_an_hour_are_unusable(bot):
    bot('{"activeHours": {"start": Infinity, "end": 23}, "resourceBuffer": [Infinity, 0, 0, 0, 0]}')
    assert _registry_answers(bot.path) == (ENV_WINDOW, [0, 0, 0, 0, 0])


# ── registry: load / update / schema ─────────────────────────────────────────────

def test_queue_defaults_leave_the_window_unset():
    assert reg.defaults("queue") == {"activeHours": None, "resourceBuffer": [0, 0, 0, 0, 0]}
    assert reg.path_of("queue").endswith("/queue_settings.json")


def test_load_without_a_file(tmp_path):
    assert reg.load("queue", str(tmp_path / "queue_settings.json")) == \
        {"activeHours": None, "resourceBuffer": [0, 0, 0, 0, 0]}


def test_load_keeps_halves_and_unknown_keys(tmp_path):
    p = tmp_path / "queue_settings.json"
    p.write_text(json.dumps({"activeHours": {"start": "7", "extra": 1}, "note": "x"}))
    assert reg.load("queue", str(p)) == {"activeHours": {"start": 7},
                                         "resourceBuffer": [0, 0, 0, 0, 0], "note": "x"}


def test_load_does_not_range_check_the_window(tmp_path):
    # the dashboard shows what is stored; resolve_hour_window decides what the bot uses
    p = tmp_path / "queue_settings.json"
    p.write_text(json.dumps({"activeHours": {"start": 22, "end": 6}}))
    assert reg.load("queue", str(p))["activeHours"] == {"start": 22, "end": 6}


def test_update_merges_and_never_writes_null(tmp_path):
    p = str(tmp_path / "queue_settings.json")
    reg.update("queue", {"resourceBuffer": [1, 2, 3, 4, 5]}, p)
    assert json.load(open(p)) == {"resourceBuffer": [1, 2, 3, 4, 5]}           # no "activeHours": null
    reg.update("queue", {"activeHours": {"start": 7, "end": 23}}, p)
    assert json.load(open(p)) == {"resourceBuffer": [1, 2, 3, 4, 5], "activeHours": {"start": 7, "end": 23}}
    reg.update("queue", {"resourceBuffer": [5, 4, 3, 2, 1]}, p)
    assert json.load(open(p)) == {"resourceBuffer": [5, 4, 3, 2, 1], "activeHours": {"start": 7, "end": 23}}


@pytest.mark.parametrize("changes", [
    {"activeHours": None}, {"activeHours": [7, 23]}, {"activeHours": {}}, {"activeHours": {"start": "a"}},
    {"resourceBuffer": [1, 2]}, {"resourceBuffer": ["a", 1, 2, 3, 4]}, {"resourceBuffer": None},
    {"somethingElse": 1}, {}, None,
])
def test_update_keeps_what_is_stored_for_unusable_changes(tmp_path, changes):
    p = str(tmp_path / "queue_settings.json")
    reg.update("queue", {"activeHours": {"start": 7, "end": 23}, "resourceBuffer": [1, 2, 3, 4, 5]}, p)
    reg.update("queue", changes, p)
    assert json.load(open(p)) == {"activeHours": {"start": 7, "end": 23}, "resourceBuffer": [1, 2, 3, 4, 5]}


def test_update_over_a_non_object_file(tmp_path):
    p = tmp_path / "queue_settings.json"
    p.write_text("[1, 2]")
    reg.update("queue", {"activeHours": {"start": 7, "end": 23}}, str(p))
    assert json.loads(p.read_text()) == {"activeHours": {"start": 7, "end": 23}, "resourceBuffer": [0, 0, 0, 0, 0]}


def test_update_drops_an_unusable_stored_window(tmp_path):
    # Junk under activeHours meant "env window" before and still does — it just leaves the file.
    p = tmp_path / "queue_settings.json"
    p.write_text(json.dumps({"activeHours": [7, 23], "resourceBuffer": [1, 2, 3, 4, 5]}))
    reg.update("queue", {"resourceBuffer": [5, 4, 3, 2, 1]}, str(p))
    assert json.loads(p.read_text()) == {"resourceBuffer": [5, 4, 3, 2, 1]}


@pytest.mark.parametrize("start, end, ok", [
    (0, 24, True), (6, 24, True), (0, 1, True), (23, 24, True),
    (7, 7, False), (22, 6, False), (-1, 23, False), (7, 25, False), (24, 24, False),
])
def test_is_hour_window(start, end, ok):
    assert reg.is_hour_window(start, end) is ok


def test_resolve_hour_window():
    assert reg.resolve_hour_window(None, (8, 22)) == (8, 22)
    assert reg.resolve_hour_window({}, (8, 22)) == (8, 22)
    assert reg.resolve_hour_window({"start": 6, "end": 24}, (8, 22)) == (6, 24)
    assert reg.resolve_hour_window({"start": 10}, (8, 22)) == (10, 22)
    assert reg.resolve_hour_window({"end": 20}, (8, 22)) == (8, 20)
    assert reg.resolve_hour_window({"start": 23}, (8, 22)) == (8, 22)
    assert reg.resolve_hour_window({"start": 22, "end": 6}, [0, 24]) == (0, 24)


def test_queue_schema_feeds_the_bots_config_check(monkeypatch, tmp_path):
    assert reg.schema("queue") == {"activeHours": dict, "resourceBuffer": list}
    assert empire_utils._CONFIG_SCHEMAS["queue_settings.json"] == reg.schema("queue")
    # the file as it is in production gives no warning
    monkeypatch.setattr(empire_utils, "LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(empire_utils, "CONFIG_WARNINGS_PATH", str(tmp_path / "config_warnings.json"))
    (tmp_path / "queue_settings.json").write_text(json.dumps(
        {"activeHours": {"start": 6, "end": 24}, "resourceBuffer": [0, 50000, 0, 5000, 5000]}))
    assert "queue_settings.json" not in empire_utils.validate_configs()
    (tmp_path / "queue_settings.json").write_text(json.dumps({"activeHours": "7-23", "x": 1}))
    assert len(empire_utils.validate_configs()["queue_settings.json"]) == 2


def test_other_settings_are_unchanged_by_the_new_field_kinds(tmp_path):
    # the new kinds must not leak into the existing fields' reading or writing
    for name in reg.SPECS:
        if name == "queue":
            continue
        d = reg.defaults(name)
        assert None not in d.values(), name
        p = str(tmp_path / reg.SPECS[name]["file"])
        assert reg.update(name, {}, p) == reg.load(name, p)
        assert set(json.load(open(p))) == set(d), name
