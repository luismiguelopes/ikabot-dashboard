"""
P13.43: the game's answer to a refused spy mission, as it really came back (captured live on
2026-11-25; names, ids, tokens and account data replaced).

The real answer is not the three-line snippet the other tests use: it opens with a long
updateGlobalData block, the template data follows, and only then comes provideFeedback, a list
whose text has line breaks. This one is the anti-cheat refusal, the one that must never be
retried. Reading it wrong would turn it into an ordinary refusal and the bot would try again.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import espionage_manager as em

_FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                    "spy_execute_rejected.json")


def _raw():
    with open(_FIX, encoding="utf-8") as f:
        return f.read()


class _Session:
    def __init__(self, answer):
        self.answer = answer
        self.posts = 0

    def post(self, params=None):
        self.posts += 1
        return self.answer


def _execute(monkeypatch, answer):
    errors, warnings, captures = [], [], []
    monkeypatch.setattr(em, "save_capture", lambda name, text: captures.append(name))
    monkeypatch.setattr(em.logger, "error", lambda msg, *a, **k: errors.append(msg))
    monkeypatch.setattr(em.logger, "warning", lambda msg, *a, **k: warnings.append(msg))
    session = _Session(answer)
    result = em._execute_spy_mission(session, "1001", "1002", 8, "SID", 1, em.MISSION_WAREHOUSE)
    return result, session, errors, warnings, captures


def _with_feedback(text):
    """The real answer with another refusal text in its provideFeedback."""
    data = json.loads(_raw(), strict=False)
    for entry in data:
        if entry[0] == "provideFeedback":
            entry[1][0]["text"] = text
    return json.dumps(data, ensure_ascii=False)


def test_the_fixture_is_the_real_shape():
    data = json.loads(_raw(), strict=False)
    keys = [entry[0] for entry in data]
    assert keys[0] == "updateGlobalData"                  # the long block comes first
    assert keys.index("provideFeedback") > keys.index("updateTemplateData")
    fb = data[keys.index("provideFeedback")][1]
    assert isinstance(fb, list) and fb[0]["type"] == 11 and "\n" in fb[0]["text"]


def test_real_anti_cheat_answer_is_a_cheat_flag_and_is_not_retried(monkeypatch):
    (ok, reason), session, errors, warnings, captures = _execute(monkeypatch, _raw())
    assert (ok, reason) == (False, "cheat_flag")
    assert session.posts == 1
    assert "batota" in em._last_execute_feedback and "IP" in em._last_execute_feedback
    assert len(errors) == 1 and warnings == []            # logged as an error, once
    assert captures == ["spy_execute_rejected.json"]


def test_real_answer_with_an_ordinary_refusal_is_rejected(monkeypatch):
    answer = _with_feedback("Não selecionaste nenhuma unidade")
    (ok, reason), _s, errors, warnings, _c = _execute(monkeypatch, answer)
    assert (ok, reason) == (False, "rejected")            # may be retried
    assert em._last_execute_feedback == "Não selecionaste nenhuma unidade"
    assert errors == [] and len(warnings) == 1


def test_real_answer_without_feedback_is_no_feedback(monkeypatch):
    data = [e for e in json.loads(_raw(), strict=False) if e[0] != "provideFeedback"]
    (ok, reason), _s, _e, _w, captures = _execute(monkeypatch, json.dumps(data))
    assert (ok, reason) == (False, "no_feedback")
    assert captures == []
