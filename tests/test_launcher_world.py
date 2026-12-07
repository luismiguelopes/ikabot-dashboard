"""
Multi-world lobbies: bot_launcher answers the world prompt from IKABOT_WORLD (a list number
or a world name) and checks the world after login. With a saved session for the email that
logs in, the queued password must not be read as the world number.
"""
import os
import sys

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
    {"accountGroup": "br_1", "name": "Alpha"},
    {"accountGroup": "br_2", "name": "Beta"},
    {"accountGroup": "br_3", "name": "Gamma"},
]


def test_lobby_worlds_skip_blocked_accounts():
    assert bl._lobby_worlds(ACCOUNTS, SERVERS) == ["Alpha", "Gamma"]


def test_world_index_is_case_insensitive():
    worlds = bl._lobby_worlds(ACCOUNTS, SERVERS)
    assert bl._world_index(worlds, "gamma") == 2
    assert bl._world_index(worlds, "Beta") is None


def _prompt(read_fn, accounts, servers, maximum):
    # Same call shape and locals as the stock login's world prompt.
    return read_fn(min=1, max=maximum)


def test_world_name_reader_answers_the_world_prompt():
    calls = []
    reader = bl._world_name_reader(lambda *a, **k: calls.append((a, k)) or "orig", "Gamma")
    assert _prompt(reader, ACCOUNTS, SERVERS, 2) == 2
    assert calls == []
    # Any other read() goes to the original.
    assert reader(msg="Mail:") == "orig"
    assert reader(min=1, max=3, digit=True) == "orig"


def test_world_name_reader_exits_when_world_is_missing():
    import pytest
    reader = bl._world_name_reader(lambda *a, **k: None, "Delta")
    with pytest.raises(SystemExit) as exc:
        _prompt(reader, ACCOUNTS, SERVERS, 2)
    assert "Delta" in str(exc.value.code) and "Alpha, Gamma" in str(exc.value.code)


class _Session:
    def __init__(self, word):
        self.word = word


def test_world_mismatch():
    assert bl._world_mismatch(_Session("Alpha"), None) is None
    assert bl._world_mismatch(_Session("Alpha"), "2") is None
    assert bl._world_mismatch(_Session("Alpha"), "alpha") is None
    msg = bl._world_mismatch(_Session("Alpha"), "Gamma")
    assert "Gamma" in msg and "Alpha" in msg
