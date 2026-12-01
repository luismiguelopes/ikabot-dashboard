"""Guards for the translated log messages (issue #14).

1. Every `_LM` entry has `en` and `pt` text with the same placeholders.
2. Every literal `lm("key", ...)` call in bot/ names an existing key and passes its placeholders.
3. No `logger.*` call in bot/ has hardcoded Portuguese text, except in the modules still
   listed in `PENDING_MODULES` — that list shrinks with each PR and is empty when #14 closes.
   This is a heuristic over literal text in the call: a message built elsewhere and logged from
   a variable (like `_summarise_hour`) is not seen, so review such helpers by hand.
"""
import ast
import pathlib
import re
import string

import pytest

from empire_utils import _LM

BOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "bot"

# Modules whose log lines are not converted to lm() yet. Remove a module when it is converted;
# the test fails if a listed module no longer has Portuguese log text.
PENDING_MODULES = set()

_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical", "log"}

# Portuguese accents, or common Portuguese words that do not occur in English log text.
_PORTUGUESE = re.compile(
    r"[áàâãéêíóôõúçÁÀÂÃÉÊÍÓÔÕÚÇ]"
    r"|\b(?:nao|sem|com|para|de|da|das|dos|em|ao|aos|nas|nos|uma|falhou|falha|cidades?|navios"
    r"|espi[oõ]es|actualizar|ignorad[oa]s?|erro|tentativas?|recursos|vinho|ouro|ataque|alvo"
    r"|pedidos?|enviad[oa]|ficheiro|relat[oó]rio|ciclo|pausa|horas|activ[oa]s?|tropas?|frotas?"
    r"|saque|regressos?|novos?|chega|aviso|vezes|removid[oa]|destino|ronda|piso|cargueiros"
    r"|comprei|compraria|treinaria|cancelad[oa]|rejeitad[oa]|motivo|batota|isca|navios?|porto|aceite|dispensad[oa]s?)(?:\(s\))?\b"
    # "a" + infinitive, the Portuguese progressive ("a enviar", "a saltar"), without accents
    r"|\ba (?:enviar|saltar|usar|manter|tentar|aguardar|remover|relan[cç]ar|ac?tualizar|dormir"
    r"|esperar|ignorar|processar|correr|ler|gravar|obter|registar|continuar)\b",
    re.IGNORECASE,
)


def _placeholders(text):
    return {field.split(".")[0].split("[")[0]
            for _, field, _, _ in string.Formatter().parse(text) if field}


def _bot_modules():
    return sorted(BOT_DIR.glob("*.py"))


def _is_lm_call(node):
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "lm"


def _literal_text(node):
    """String constants in a log message expression, skipping anything passed to lm()."""
    if _is_lm_call(node):
        return []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    out = []
    for child in ast.iter_child_nodes(node):
        out.extend(_literal_text(child))
    return out


def _is_logger_method(func):
    if isinstance(func, ast.IfExp):   # (logger.info if new else logger.debug)(...)
        return _is_logger_method(func.body) and _is_logger_method(func.orelse)
    if not (isinstance(func, ast.Attribute) and func.attr in _LOG_METHODS):
        return False
    owner = func.value
    name = owner.id if isinstance(owner, ast.Name) else ast.unparse(owner)
    return "log" in name.lower()


def _is_logger_call(node):
    return isinstance(node, ast.Call) and bool(node.args) and _is_logger_method(node.func)


def _portuguese_log_lines(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits = []
    for node in ast.walk(tree):
        if not _is_logger_call(node):
            continue
        # The message and its arguments: "navios" passed as a %s value is log text too.
        text = " ".join(t for arg in node.args for t in _literal_text(arg))
        if _PORTUGUESE.search(text):
            hits.append(f"{path.name}:{node.lineno}: {text[:100]!r}")
    return hits


def test_lm_keys_are_not_duplicated():
    # A repeated key in the _LM dict literal silently keeps only the last entry.
    tree = ast.parse((BOT_DIR / "empire_utils.py").read_text(encoding="utf-8"))
    keys = next(node.value.keys for node in tree.body
                if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_LM")
    names = [key.value for key in keys]
    assert sorted({n for n in names if names.count(n) > 1}) == []


@pytest.mark.parametrize("key", sorted(_LM))
def test_lm_entry_has_en_and_pt_with_same_placeholders(key):
    entry = _LM[key]
    assert {"en", "pt"} <= set(entry), f"{key}: missing en or pt"
    assert _placeholders(entry["en"]) == _placeholders(entry["pt"]), (
        f"{key}: placeholders differ between en and pt")
    for lang, text in entry.items():
        assert "%s" not in text and "%d" not in text, f"{key}/{lang}: use {{name}}, not %s/%d"


def test_lm_calls_use_known_keys_and_pass_placeholders():
    problems = []
    for path in _bot_modules():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (_is_lm_call(node) and node.args and isinstance(node.args[0], ast.Constant)):
                continue
            key = node.args[0].value
            where = f"{path.name}:{node.lineno}"
            if key not in _LM:
                problems.append(f"{where}: unknown key {key!r}")
                continue
            if any(kw.arg is None for kw in node.keywords):   # **kwargs: can't check statically
                continue
            missing = _placeholders(_LM[key]["en"]) - {kw.arg for kw in node.keywords}
            if missing:
                problems.append(f"{where}: {key!r} missing {sorted(missing)}")
    assert not problems, "\n".join(problems)


def test_no_hardcoded_portuguese_log_text():
    hits = []
    for path in _bot_modules():
        if path.name not in PENDING_MODULES:
            hits.extend(_portuguese_log_lines(path))
    assert not hits, "Route these log messages through lm():\n" + "\n".join(hits)


def test_pending_modules_still_need_converting():
    # Empty since #14 was closed; kept so a module added here later must really need it.
    for module in sorted(PENDING_MODULES):
        path = BOT_DIR / module
        assert path.exists(), f"{module} no longer exists: remove it from PENDING_MODULES"
        assert _portuguese_log_lines(path), (
            f"{module} has no Portuguese log text left: remove it from PENDING_MODULES")
