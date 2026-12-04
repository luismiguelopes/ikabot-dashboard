"""#48: alert texts follow LOG_LANG like the log. The notifier keeps its own table (_NM)
because it also runs in the dashboard container, which has no empire_utils."""
import importlib.util
import os
import string

_spec = importlib.util.spec_from_file_location(
    "_real_notifier_lang",
    os.path.join(os.path.dirname(__file__), "..", "bot", "telegram_notifier.py"))
tn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tn)


def _fields(template):
    return {f for _, f, _, _ in string.Formatter().parse(template) if f}


def test_every_text_has_en_and_pt_with_the_same_placeholders():
    for key, texts in tn._NM.items():
        assert set(texts) == {"en", "pt"}, key
        assert _fields(texts["en"]) == _fields(texts["pt"]), key


def _capture(monkeypatch, lang):
    sent = []
    monkeypatch.setattr(tn, "_LANG", lang)
    monkeypatch.setattr(tn, "_send", lambda text, level="info", category="system", force=False:
                        sent.append(text) or {})
    monkeypatch.setattr(tn, "_record", lambda *a, **k: None)
    return sent


def test_alert_follows_log_lang(monkeypatch):
    sent = _capture(monkeypatch, "en")
    tn.notify_attack_incoming("Orig", "Homeport", 15, 5, 9)
    assert sent == ["🚨 <b>Attack incoming!</b>\nOrig → Homeport\narrives in ~15 min · 5 troops · 9 ships"]
    sent = _capture(monkeypatch, "pt")
    tn.notify_attack_incoming("Orig", "Homeport", 15, 5, 9)
    assert sent == ["🚨 <b>Ataque a chegar!</b>\nOrig → Homeport\nchega em ~15 min · 5 tropas · 9 navios"]


def test_unknown_lang_falls_back_to_english(monkeypatch):
    sent = _capture(monkeypatch, "xx")
    tn.notify_bot_offline(12)
    assert sent == ["🔴 <b>Bot offline</b> — no activity for 12 minutes"]


def test_game_names_with_braces_and_markup_are_kept_and_escaped(monkeypatch):
    """Names are values passed to the template, never part of it: braces stay as they are
    and markup is still escaped."""
    sent = _capture(monkeypatch, "en")
    tn.notify_farm_active("Town {A} <b>", "P&Q")
    assert "Town {A} &lt;b&gt; (P&amp;Q)" in sent[0]


def test_digest_in_english(monkeypatch):
    monkeypatch.setattr(tn, "_LANG", "en")
    d = {"since": 0, "counts": {"raids": 2, "raidsFailed": 1, "lootTotal": 1500},
         "loot": [1000, 0, 0, 0, 500]}
    assert tn.format_digest(d, 3600) == (
        "📊 <b>Summary of the last 1h</b>\n⚔️ Raids: 2 (1 failed)\n"
        "💰 Loot: <b>1.500</b> (🪵 1.000 · 🌋 500)")
    assert tn.format_digest({"since": 0, "counts": {}}, 3600).endswith("No activity recorded.")
