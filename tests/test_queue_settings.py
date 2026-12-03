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

Known defects are written as strict xfail tests with the behaviour we want; the step that fixes
one must drop its marker (a strict xfail that starts passing fails the suite).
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


@pytest.mark.xfail(strict=True, raises=AttributeError,
                   reason="#16: valid JSON that is not an object crashes every active-hours check")
@pytest.mark.parametrize("content", [[1, 2], "42", '"text"', "null"])
def test_non_object_file_falls_back_to_env(bot, content):
    bot(content if isinstance(content, str) else json.dumps(content))
    assert qp._get_active_hours() == ENV_WINDOW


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

def test_get_without_a_file_has_no_settings(monkeypatch, tmp_path):
    d = _client(monkeypatch, tmp_path).get("/api/building-queue").get_json()
    assert "activeHours" not in d and "resourceBuffer" not in d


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
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text("{not json")
    assert _post(c, {"activeHours": {"start": 7, "end": 23}}).status_code == 200
    assert _saved(tmp_path) == {"activeHours": {"start": 7, "end": 23}}


def test_post_without_a_json_body(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    r = c.post("/api/building-queue/settings", data="", content_type="application/json")
    assert r.status_code in (200, 400)
    assert not (tmp_path / "queue_settings.json").exists() or _saved(tmp_path) == {}


@pytest.mark.xfail(strict=True, reason="#16: a settings file that is not a JSON object makes the save fail (500)")
def test_post_over_a_non_object_file(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    (tmp_path / "queue_settings.json").write_text("[1, 2]")
    r = _post(c, {"activeHours": {"start": 7, "end": 23}})
    assert r.status_code == 200
    assert _saved(tmp_path) == {"activeHours": {"start": 7, "end": 23}}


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
