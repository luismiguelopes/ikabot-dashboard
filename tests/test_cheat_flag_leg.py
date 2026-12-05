"""#64: the cheat-flag alert names the spy mission leg in LOG_LANG, as the log does. The
leg ids passed around stay Portuguese ("armazém", "guarnição", "movimentos")."""
import sys
import types

import empire_utils as eu
import espionage_manager as em


def _capture(monkeypatch):
    sent = []
    stub = types.ModuleType("telegram_notifier")
    stub.notify_game_cheat_flag = lambda city, leg, text: sent.append((city, leg, text))
    monkeypatch.setitem(sys.modules, "telegram_notifier", stub)
    monkeypatch.setattr(em, "_last_execute_feedback", "flagged")
    return sent


def test_alert_uses_the_translated_leg(monkeypatch):
    sent = _capture(monkeypatch)
    monkeypatch.setattr(eu, "LOG_LANG", "en")
    for leg, label in (("armazém", "warehouse"), ("guarnição", "garrison"),
                       ("movimentos", "movements")):
        em._alert_cheat_flag({"targetCityName": "target A"}, leg)
        assert sent[-1] == ("target A", label, "flagged")


def test_portuguese_alert_text_is_unchanged(monkeypatch):
    sent = _capture(monkeypatch)
    monkeypatch.setattr(eu, "LOG_LANG", "pt")
    for leg in ("armazém", "guarnição", "movimentos"):
        em._alert_cheat_flag({"targetCityName": "target A"}, leg)
        assert sent[-1][1] == leg
