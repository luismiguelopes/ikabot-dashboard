"""#48: spy mission errors follow LOG_LANG. Some of them mean "the spies are gone", and
_SPY_GONE_MARKERS decides that by matching the error text — so every such error must match
a marker in BOTH languages, the others must match none, and errors saved before #48 (always
Portuguese) must still be recognised."""
import ast
import os

import empire_utils as eu
import espionage_manager as em

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Values for the placeholders: neutral, so a marker can only come from the template.
_VALUES = {"error": "boom", "available": 0, "requested": 4, "types": [11], "reason": "x",
           "n": 3, "max": 3, "secs": 200, "lost": 2, "sent": 4}

GONE = {"espionage_err_report_all_lost", "espionage_err_no_arrival", "espionage_err_spy_vanished",
        "espionage_err_dispatch_rejected", "espionage_err_not_inactive", "espionage_err_vacation",
        "espionage_err_not_enough_spies"}


def _err_keys():
    return sorted(k for k in eu._LM if k.startswith("espionage_err_"))


def _text(monkeypatch, lang, key):
    monkeypatch.setattr(eu, "LOG_LANG", lang)
    return eu.lm(key, **_VALUES)


def test_gone_errors_match_a_marker_in_both_languages(monkeypatch):
    assert GONE <= set(_err_keys())
    for lang in ("en", "pt"):
        for key in _err_keys():
            assert em._spy_pool_gone(_text(monkeypatch, lang, key)) == (key in GONE), (lang, key)


def test_failed_report_error_in_both_languages(monkeypatch):
    for lang in ("en", "pt"):
        monkeypatch.setattr(eu, "LOG_LANG", lang)
        assert em._spy_pool_gone(em._failed_report_error({"lostAgents": 4, "sentAgents": 4}))
        assert not em._spy_pool_gone(em._failed_report_error({"lostAgents": 1, "sentAgents": 4}))
        assert not em._spy_pool_gone(em._failed_report_error({}))


def test_errors_saved_before_the_change_are_still_recognised():
    """Exact texts the bot wrote before #48 (they stay in the database)."""
    gone = [
        "Missão falhada no jogo — 4/4 agentes perdidos (possivelmente capturado)",
        "Sem chegada detectada após 3h — possivelmente capturado",
        "Espião não encontrado ao tentar executar — possivelmente detectado",
        "Servidor rejeitou o dispatch (tipos [11]): x",
        "Jogador já não está inactivo — espiões não enviados (teriam sido capturados)",
        "Jogador em férias — infiltração recusada pelo jogo",
        "Espiões insuficientes: 0 na cidade, 4 pedidos",
        "reposto no arranque",
    ]
    kept = [
        "Missão falhada no jogo — 1/4 agentes perdidos, espião continua estacionado",
        "executeMission sem feedback — missão não executou (espião continua estacionado)",
        "executeMission rejeitado pelo servidor (3x) — espião pode continuar estacionado",
        "Relatório não encontrado após 2h",
    ]
    assert all(em._spy_pool_gone(e) for e in gone)
    assert not any(em._spy_pool_gone(e) for e in kept)


def test_portuguese_texts_are_unchanged(monkeypatch):
    monkeypatch.setattr(eu, "LOG_LANG", "pt")
    assert em._failed_report_error({"lostAgents": 4, "sentAgents": 4}) == \
        "Missão falhada no jogo — 4/4 agentes perdidos (possivelmente capturado)"
    assert eu.lm("espionage_err_rejected", n=3,
                 reason=eu.lm("espionage_err_reason_suffix", reason="ocupado")) == \
        "executeMission rejeitado pelo servidor (3x) — espião pode continuar estacionado — motivo: ocupado"


def test_markers_are_lower_case():
    assert all(m == m.lower() for m in em._SPY_GONE_MARKERS)


def test_dashboard_copy_of_the_markers_is_the_same():
    """app.py keeps its own copy (espionage_manager is not mounted in the dashboard)."""
    with open(os.path.join(_ROOT, "ikabot_gui", "app.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    copy = next(ast.literal_eval(n.value) for n in tree.body
                if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "_SPY_GONE_MARKERS"
                                                     for t in n.targets))
    assert copy == em._SPY_GONE_MARKERS
