"""
Multi-world lobbies: bot_launcher answers the world prompt from IKABOT_WORLD (a list number
or a world name) and checks the world after login. With a saved session for the email that
logs in, the queued password must not be read as the world number.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot_launcher as bl


def test_fresh_login_keeps_password_and_appends_world():
    q = ["mail@example.com", "secret"]
    assert bl._queue_world_choice(q, "2", has_saved_session=False) == ["mail@example.com", "secret", 2]


def test_saved_session_drops_password_before_world():
    q = ["mail@example.com", "secret"]
    assert bl._queue_world_choice(q, "1", has_saved_session=True) == ["mail@example.com", 1]


def test_unset_or_invalid_world_leaves_queue_untouched():
    for value in (None, "", "abc", "0", "-1"):
        q = ["mail@example.com", "secret"]
        assert bl._queue_world_choice(q, value, has_saved_session=True) == ["mail@example.com", "secret"]


def test_world_value_is_stripped():
    q = ["mail@example.com"]
    assert bl._queue_world_choice(q, " 3 ", has_saved_session=False) == ["mail@example.com", 3]


# ── saved session: only the email that logs in counts ──

def _write_session(users, filename, email):
    import json
    users.mkdir(parents=True, exist_ok=True)
    (users / filename).write_text(json.dumps({"email": email}))


def test_has_saved_session_ignores_other_email(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    users = tmp_path / ".ikabot" / "users"
    _write_session(users, "other_example.com.json", "other@example.com")
    assert bl._has_saved_session("mail@example.com") is False
    _write_session(users, "mail_example.com.json", "mail@example.com")
    assert bl._has_saved_session("mail@example.com") is True
    assert bl._has_saved_session("MAIL@example.com ") is True


def test_has_saved_session_fallback_ignores_other_email(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "ikabot.helpers.sessionStorage", None)
    users = tmp_path / ".ikabot" / "users"
    _write_session(users, "other_example.com.json", "other@example.com")
    assert bl._has_saved_session("mail@example.com") is False
    _write_session(users, "mail_example.com.json", "mail@example.com")
    assert bl._has_saved_session("mail@example.com") is True


def test_has_saved_session_without_email_is_false(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_session(tmp_path / ".ikabot" / "users", "mail_example.com.json", "mail@example.com")
    assert bl._has_saved_session("") is False
    assert bl._has_saved_session(None) is False


# ── IKABOT_WORLD as a number or a world name ──

def test_parse_world():
    assert bl._parse_world(None) == (None, None)
    assert bl._parse_world(" ") == (None, None)
    assert bl._parse_world("0") == (None, None)
    assert bl._parse_world(" 2 ") == (2, None)
    assert bl._parse_world(" Alpha ") == (None, "Alpha")


def test_world_name_is_not_queued():
    q = ["mail@example.com", "secret"]
    assert bl._queue_world_choice(q, "Alpha", has_saved_session=True) == ["mail@example.com", "secret"]


ACCOUNTS = [
    {"name": "p1", "blocked": False, "accountGroup": "br_1"},
    {"name": "p2", "blocked": True, "accountGroup": "br_2"},
    {"name": "p3", "blocked": False, "accountGroup": "br_3"},
]
SERVERS = [
    {"accountGroup": "br_1", "name": "Alpha", "language": "br"},
    {"accountGroup": "br_2", "name": "Beta", "language": "br"},
    {"accountGroup": "br_3", "name": "Gamma", "language": "br"},
]


def test_lobby_worlds_skip_blocked_accounts():
    assert bl._lobby_worlds(ACCOUNTS, SERVERS) == [("Alpha", "br"), ("Gamma", "br")]


def test_world_positions_are_case_insensitive():
    worlds = bl._lobby_worlds(ACCOUNTS, SERVERS)
    assert bl._world_positions(worlds, "gamma") == [2]
    assert bl._world_positions(worlds, "Beta") == []


def _prompt(read_fn, accounts, servers, maximum):
    # Same call shape and locals as the stock login's world prompt.
    return read_fn(min=1, max=maximum)


class _Stop(Exception):
    pass


@pytest.fixture
def stops(monkeypatch):
    """Record what _stop_on_config_error would log, without waiting or exiting."""
    seen = []

    def _stop(message):
        seen.append(message)
        raise _Stop(message)
    monkeypatch.setattr(bl, "_stop_on_config_error", _stop)
    return seen


def test_world_reader_answers_the_world_prompt_by_name():
    calls = []
    reader = bl._world_reader(lambda *a, **k: calls.append((a, k)) or "orig", "Gamma")
    assert _prompt(reader, ACCOUNTS, SERVERS, 2) == 2
    assert calls == []
    # Any other read() goes to the original.
    assert reader(msg="Mail:") == "orig"
    assert reader(min=1, max=3, digit=True) == "orig"


def test_world_reader_leaves_a_number_to_the_queue():
    reader = bl._world_reader(lambda *a, **k: "queued", "2")
    assert _prompt(reader, ACCOUNTS, SERVERS, 2) == "queued"


def test_world_reader_stops_when_world_is_missing(stops):
    reader = bl._world_reader(lambda *a, **k: None, "Delta")
    with pytest.raises(_Stop):
        _prompt(reader, ACCOUNTS, SERVERS, 2)
    assert "Delta" in stops[0] and "1 = Alpha (br), 2 = Gamma (br)" in stops[0]


@pytest.mark.parametrize("world", [None, "", "0"])
def test_world_reader_stops_when_world_is_unset(stops, world):
    """Multi-world lobby, no IKABOT_WORLD: with a saved session the original prompt
    would read the queued password as the world number (TypeError), and in a container
    nobody can answer it. The bot stops and lists the worlds instead."""
    original = []
    reader = bl._world_reader(lambda *a, **k: original.append(k), world)
    with pytest.raises(_Stop):
        _prompt(reader, ACCOUNTS, SERVERS, 2)
    assert original == []
    assert "IKABOT_WORLD" in stops[0] and "1 = Alpha (br), 2 = Gamma (br)" in stops[0]


def test_world_reader_unset_still_passes_other_prompts(stops):
    reader = bl._world_reader(lambda *a, **k: "orig", None)
    assert reader(msg="Mail:") == "orig"
    assert stops == []


def test_world_reader_stops_on_a_name_used_in_two_communities(stops):
    servers = [dict(SERVERS[0]), dict(SERVERS[1]), dict(SERVERS[2], name="Alpha", language="pt")]
    reader = bl._world_reader(lambda *a, **k: None, "alpha")
    with pytest.raises(_Stop):
        _prompt(reader, ACCOUNTS, servers, 2)
    assert "1 = Alpha (br), 2 = Alpha (pt)" in stops[0]


def test_stop_on_config_error_waits_before_exiting(monkeypatch):
    """Exiting at once would let the restart policy log in again within a minute."""
    slept = []
    monkeypatch.setattr(bl.time, "sleep", slept.append)
    with pytest.raises(SystemExit) as exc:
        bl._stop_on_config_error("bad world")
    assert slept == [bl._CONFIG_ERROR_WAIT] and bl._CONFIG_ERROR_WAIT >= 1800
    assert exc.value.code == "bad world"


class _Session:
    def __init__(self, word):
        self.word = word


def test_world_mismatch():
    assert bl._world_mismatch(_Session("Alpha"), None) is None
    assert bl._world_mismatch(_Session("Alpha"), "2") is None
    assert bl._world_mismatch(_Session("Alpha"), "alpha") is None
    msg = bl._world_mismatch(_Session("Alpha"), "Gamma")
    assert "Gamma" in msg and "Alpha" in msg
