#! /usr/bin/env python3
# -*- coding: utf-8 -*-

import html
import json
import os
import re
import time
from urllib.request import urlopen, Request

_SETTINGS_PATH = "/tmp/ikalogs/telegram_settings.json"
# Stock ikabot keeps its own Discord/Telegram config here (menu 21). We read its Discord webhook
# as a fallback so one webhook serves both the stock modules (sendToBot) and our alerts.
_STOCK_GLOBAL_PATH = os.path.expanduser("~/.ikabot/global.json")

# Discord's edge rejects urllib's default User-Agent; any explicit one is accepted.
_USER_AGENT = "ikabot-notifier/1.0"
_HTTP_TIMEOUT = 8

# Severity ladder, lowest first. "activity" = routine, high-volume events (spy failures,
# shipments, scans) — by default only Discord gets them, so Telegram keeps its old volume.
LEVELS = ("activity", "info", "success", "warning", "error", "critical")
DEFAULT_MIN_LEVEL = {"telegram": "info", "discord": "activity"}

# Alert categories — each channel can mute any of them (`telegramMuted` / `discordMuted`).
# A critical alert (incoming attack, bot down) is never muted.
CATEGORIES = ("combat", "farm", "spy", "wine", "transport", "build", "system", "digest")

# Embed colour per severity level.
LEVEL_COLORS = {
    "activity": 0x94A3B8,   # slate
    "info":     0x3B82F6,   # blue
    "success":  0x10B981,   # green
    "warning":  0xF59E0B,   # amber
    "error":    0xEF4444,   # red
    "critical": 0x991B1B,   # dark red
}

# Per-run dedup: avoid re-notifying for the same condition until it clears
_wine_critical_notified: set = set()
_offline_notified: bool = False
_once_keys: set = set()


# ── Message texts (#48) ───────────────────────────────────────────────────────
# Every alert text, in English and Portuguese, picked by LOG_LANG like the bot's log (lm()).
# This module also runs in the dashboard container, which has no empire_utils, so it keeps
# its own table. Values passed in are already escaped (_esc) or numbers; never put game text
# in a template. pt = the exact text the alerts had before.
_LANG = os.getenv("LOG_LANG", "en")

_NM = {
    "started": {
        "en": "🤖 <b>Ikabot started</b> — cycle #{cycle}",
        "pt": "🤖 <b>Ikabot iniciado</b> — ciclo #{cycle}",
    },
    "test_message": {
        "en": "🤖 <b>Test notification</b>\nikabot dashboard — this channel is working.",
        "pt": "🤖 <b>Teste de notificação</b>\nikabot dashboard — este canal está a funcionar.",
    },
    "construction_done": {
        "en": "🏗️ <b>Construction finished</b>\n{city} — {building} level {level}",
        "pt": "🏗️ <b>Construção concluída</b>\n{city} — {building} nível {level}",
    },
    "transport_error": {
        "en": "⚠️ <b>Transport error</b>\n{city} ← {resource} from {origin}",
        "pt": "⚠️ <b>Erro de transporte</b>\n{city} ← {resource} de {origin}",
    },
    "dropped_transport": {
        "en": "Transport removed from the queue",
        "pt": "Transporte removido da fila",
    },
    "dropped_build": {
        "en": "Construction removed from the queue",
        "pt": "Construção removida da fila",
    },
    "dropped_combat": {
        "en": "Attack removed from the queue",
        "pt": "Ataque removido da fila",
    },
    "dropped_other": {
        "en": "Item removed from the queue",
        "pt": "Item removido da fila",
    },
    "wine_critical": {
        "en": "🍷 <b>Wine critical</b>\n{city} — {hours:.1f}h left",
        "pt": "🍷 <b>Vinho crítico</b>\n{city} — {hours:.1f}h restantes",
    },
    "attack_dispatched": {
        "en": "{icon} <b>Attack launched</b>\n{origin} → {target} ({player})",
        "pt": "{icon} <b>Ataque lançado</b>\n{origin} → {target} ({player})",
    },
    "attack_failed": {
        "en": "❌ <b>Attack failed</b>\n{target} ({player}) — removed from the queue after {attempts} attempts",
        "pt": "❌ <b>Ataque falhou</b>\n{target} ({player}) — removido da fila após {attempts} tentativas",
    },
    "blockade_wasted": {
        "en": "⚓ <b>Blockade wasted</b>\n{target} ({player}) — the troops were held back {deferrals} "
              "times with no trade ships and left the queue; the blockade brought no loot",
        "pt": "⚓ <b>Bloqueio desperdiçado</b>\n{target} ({player}) — as tropas foram adiadas {deferrals} "
              "vezes sem navios de comércio e saíram da fila; o bloqueio não rendeu saque",
    },
    "incoming_troops": {
        "en": "{n} troops",
        "pt": "{n} tropas",
    },
    "incoming_ships": {
        "en": "{n} ships",
        "pt": "{n} navios",
    },
    "incoming_hostile": {
        "en": "hostile movement",
        "pt": "movimento hostil",
    },
    "attack_incoming": {
        "en": "🚨 <b>Attack incoming!</b>\n{origin} → {target}\narrives in ~{eta} min · {detail}",
        "pt": "🚨 <b>Ataque a chegar!</b>\n{origin} → {target}\nchega em ~{eta} min · {detail}",
    },
    "farm_blocked": {
        "en": "⚠️ <b>Farm blocked</b>\n{target} ({player}) has {ships} combat ships (they don't flee "
              "a blockade) — target skipped, check it by hand",
        "pt": "⚠️ <b>Farm bloqueado</b>\n{target} ({player}) tem {ships} navios de combate (não fogem "
              "ao bloqueio) — alvo saltado, verifica manualmente",
    },
    "farm_drained": {
        "en": "🏁 <b>Target drained</b>\n{target} ({player}) — loot fell to {loot}, below the minimum. "
              "Removed from the farm; moving on to the next in line.",
        "pt": "🏁 <b>Alvo drenado</b>\n{target} ({player}) — saque caiu para {loot} abaixo do mínimo. "
              "Desactivado do farm; a passar ao próximo da fila.",
    },
    "farm_empty_returns": {
        "en": "⛔ <b>Target paused — empty returns</b>\n{target} ({player}): {count} waves in a row came "
              "back with no loot although the sweep showed the way clear. Removed from the farm; "
              "check the combat report in the game before turning it back on.",
        "pt": "⛔ <b>Alvo pausado — regressos vazios</b>\n{target} ({player}): {count} vagas seguidas "
              "voltaram sem saque apesar de o varrimento dar caminho livre. Desactivado do farm; vê "
              "o relatório de combate no jogo antes de o reactivar.",
    },
    "farm_port_blocked": {
        "en": "⚓ <b>Port blockaded by someone else</b>\n{target} ({player}): the port is blockaded by "
              "{blocker}. Troops alone would bounce — the farm skips the target while the blockade lasts.",
        "pt": "⚓ <b>Porto bloqueado por terceiros</b>\n{target} ({player}): o porto está bloqueado por "
              "{blocker}. Tropas sozinhas fariam ricochete — o farm salta o alvo enquanto o bloqueio durar.",
    },
    "farm_active": {
        "en": "🟢 <b>Target no longer inactive</b>\n{target} ({player}) is no longer inactive — "
              "paused in the farm (attacking blind is no longer safe). It comes back by itself "
              "when a world scan sees the player inactive again.",
        "pt": "🟢 <b>Alvo já não inactivo</b>\n{target} ({player}) deixou de estar inactivo — "
              "pausado no farm (já não é seguro atacar às cegas). Volta sozinho quando o world "
              "scan o vir de novo inactivo.",
    },
    "farm_reactivated": {
        "en": "🔁 <b>Target inactive again</b>\n{target} ({player}): the world scan sees the player "
              "inactive again — back in the farm, starting with a full scout.",
        "pt": "🔁 <b>Alvo de novo inactivo</b>\n{target} ({player}): o world scan vê o jogador de novo "
              "inactivo — volta ao farm, a começar por um varrimento completo.",
    },
    "farm_waiting_reserve": {
        "en": "⛵ <b>Farm waiting for ships</b>\n{free} free ships, but {reserve} are kept for wine — "
              "{left} left (< {floor} for a raid). Attack held until the ships come back.",
        "pt": "⛵ <b>Farm à espera de navios</b>\n{free} navios livres, mas {reserve} estão reservados "
              "ao vinho — sobram {left} (< {floor} para uma raid). Ataque adiado até os navios regressarem.",
    },
    "loot_title": {
        "en": "💰 <b>Loot on its way home</b>",
        "pt": "💰 <b>Saque a caminho de casa</b>",
    },
    "loot_no_resources": {
        "en": "no resources",
        "pt": "sem recursos",
    },
    "loot_total": {
        "en": "Total: <b>{total}</b>",
        "pt": "Total: <b>{total}</b>",
    },
    "loot_arrives": {
        "en": " · arrives at {time}",
        "pt": " · chega às {time}",
    },
    "subsystem_down": {
        "en": "🟠 <b>Subsystem failing</b>\n<code>{subsystem}</code> failed {count}× in a row — the bot "
              "is alive but this module is doing nothing.\nLast error: {error}",
        "pt": "🟠 <b>Subsistema em falha</b>\n<code>{subsystem}</code> falhou {count}× seguidas — o bot "
              "está vivo mas este módulo não está a fazer nada.\nÚltimo erro: {error}",
    },
    "subsystem_recovered": {
        "en": "🟢 <b>Subsystem recovered</b>\n<code>{subsystem}</code> is working again.",
        "pt": "🟢 <b>Subsistema recuperado</b>\n<code>{subsystem}</code> voltou a funcionar.",
    },
    "session_expired": {
        "en": "🔑 <b>Game session expired</b> — the game sent the bot to the lobby (someone logged in elsewhere?). "
              "The bot logs in again in {minutes} min.",
        "pt": "🔑 <b>Sessão do jogo expirou</b> — o jogo mandou o bot para o lobby (login noutro sítio?). "
              "O bot volta a entrar daqui a {minutes} min.",
    },
    "bot_fatal": {
        "en": "💥 <b>Bot stopped (fatal)</b> — the game session gave up (re-login/network retries used up). "
              "The container should restart on its own (healthcheck + autoheal); check whether it persists.",
        "pt": "💥 <b>Bot terminou (fatal)</b> — a sessão do jogo desistiu (re-login/rede esgotados). "
              "O container deve reiniciar sozinho (healthcheck + autoheal); confirma se persiste.",
    },
    "bot_offline": {
        "en": "🔴 <b>Bot offline</b> — no activity for {minutes} minutes",
        "pt": "🔴 <b>Bot offline</b> — sem actividade há {minutes} minutos",
    },
    "spies_lost": {
        "en": "🕵️ <b>Spies lost</b>\n{target} ({player}) — {error}",
        "pt": "🕵️ <b>Espiões perdidos</b>\n{target} ({player}) — {error}",
    },
    "spy_failed": {
        "en": "🕵️ <b>Spy mission failed</b>\n{target} ({player}) — {error}",
        "pt": "🕵️ <b>Missão de espionagem falhou</b>\n{target} ({player}) — {error}",
    },
    "game_cheat_flag": {
        "en": "🚨 <b>Game flagged a request as cheating</b>\n{target} — espionage ({leg})\n{text}",
        "pt": "🚨 <b>Jogo marcou um pedido como batota</b>\n{target} — espionagem ({leg})\n{text}",
    },
    "spy_agents_lost": {
        "en": "🕵️ <b>Spies lost</b>\n{target}{who} — {lost} of {sent} agent(s){extra}",
        "pt": "🕵️ <b>Espiões perdidos</b>\n{target}{who} — {lost} de {sent} agente(s){extra}",
    },
    "swept_fleet": {
        "en": "fleet detected — blockade/attack with ships only",
        "pt": "frota detectada — só bloqueio/ataque com navios",
    },
    "swept_clear": {
        "en": "port clear — ready to attack",
        "pt": "porto limpo — pronto para atacar",
    },
    "target_swept": {
        "en": "🛰️ <b>New target swept</b>\n{target} ({player}) — {verdict}",
        "pt": "🛰️ <b>Alvo novo varrido</b>\n{target} ({player}) — {verdict}",
    },
    "wine_buy_line": {
        "en": "• {amount} @{price} from {seller} → {city}",
        "pt": "• {amount} @{price} de {seller} → {city}",
    },
    "wine_bought_dry": {
        "en": "🍷 <b>Wine purchase (simulation)</b>",
        "pt": "🍷 <b>Compra de vinho (simulação)</b>",
    },
    "wine_bought_title": {
        "en": "🍷 <b>Wine bought</b>",
        "pt": "🍷 <b>Vinho comprado</b>",
    },
    "wine_bought_body": {
        "en": "{bought} wine for {spent} gold · average price {avg}",
        "pt": "{bought} vinho por {spent} ouro · preço médio {avg}",
    },
    "wine_buy_blocked": {
        "en": "🍷 <b>Wine buyer held</b>\n{reason}",
        "pt": "🍷 <b>Comprador de vinho travado</b>\n{reason}",
    },
    "wine_balanced_line": {
        "en": "• {src} → {dest}: {amount} ({ships} ships)",
        "pt": "• {src} → {dest}: {amount} ({ships} navios)",
    },
    "wine_balanced": {
        "en": "🍷 <b>Wine redistributed</b>\n{total} wine in {count} shipment(s)",
        "pt": "🍷 <b>Vinho redistribuído</b>\n{total} vinho em {count} envio(s)",
    },
    "transport_sent": {
        "en": "🚢 <b>Transport sent</b>\n{origin} → {dest}: {summary}",
        "pt": "🚢 <b>Transporte enviado</b>\n{origin} → {dest}: {summary}",
    },
    "consolidation_done": {
        "en": "📦 <b>Consolidation finished</b>\n→ {dest}: {summary}",
        "pt": "📦 <b>Consolidação concluída</b>\n→ {dest}: {summary}",
    },
    "world_scan_done": {
        "en": "🗺️ <b>World scan finished</b>\n{players} players updated",
        "pt": "🗺️ <b>World scan concluído</b>\n{players} jogadores actualizados",
    },
    "spies_trained_dry": {
        "en": "🎓 <b>Spy training (simulation)</b>",
        "pt": "🎓 <b>Treino de espiões (simulação)</b>",
    },
    "spies_trained_title": {
        "en": "🎓 <b>Spies in training</b>",
        "pt": "🎓 <b>Espiões em treino</b>",
    },
    "spies_trained_body": {
        "en": "{n} spies in {cities} town(s) · {gold} gold · {crystal} crystal",
        "pt": "{n} espiões em {cities} cidade(s) · {gold} ouro · {crystal} cristal",
    },
    "digest_title": {
        "en": "📊 <b>Summary of the last {hours}h</b>",
        "pt": "📊 <b>Resumo das últimas {hours}h</b>",
    },
    "digest_raids": {
        "en": "⚔️ Raids: {raids}",
        "pt": "⚔️ Raids: {raids}",
    },
    "digest_raids_failed": {
        "en": " ({failed} failed)",
        "pt": " ({failed} falhados)",
    },
    "digest_loot": {
        "en": "💰 Loot: <b>{total}</b>",
        "pt": "💰 Saque: <b>{total}</b>",
    },
    "digest_swept": {
        "en": "🛰️ New targets swept: {swept} · drained: {drained}",
        "pt": "🛰️ Alvos novos varridos: {swept} · drenados: {drained}",
    },
    "digest_spies_trained": {
        "en": "🎓 Spies trained: {n}",
        "pt": "🎓 Espiões treinados: {n}",
    },
    "digest_spies_lost": {
        "en": "🕵️ Spies lost: {lost} · failed missions: {failed}",
        "pt": "🕵️ Espiões perdidos: {lost} · missões falhadas: {failed}",
    },
    "digest_wine": {
        "en": "🍷 Wine bought: {wine} for {gold} gold",
        "pt": "🍷 Vinho comprado: {wine} por {gold} ouro",
    },
    "digest_builds": {
        "en": "🏗️ Constructions finished: {n}",
        "pt": "🏗️ Construções concluídas: {n}",
    },
    "digest_transports": {
        "en": "🚢 Transports sent: {n}",
        "pt": "🚢 Transportes enviados: {n}",
    },
    "digest_incoming": {
        "en": "🚨 Attacks received: {n}",
        "pt": "🚨 Ataques recebidos: {n}",
    },
    "digest_subsystem_down": {
        "en": "🟠 Subsystem failures: {n}",
        "pt": "🟠 Falhas de subsistema: {n}",
    },
    "digest_empty": {
        "en": "No activity recorded.",
        "pt": "Sem actividade registada.",
    },
}


def _t(key: str, **kwargs) -> str:
    """Alert text in LOG_LANG (fallback English); same contract as empire_utils.lm()."""
    msg = _NM[key].get(_LANG, _NM[key]["en"])
    return msg.format(**kwargs) if kwargs else msg


def _read_settings() -> dict:
    try:
        with open(_SETTINGS_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _get_credentials():
    """Read bot token and chat ID from settings file, falling back to env vars."""
    d = _read_settings()
    token = str(d.get("botToken", "")).strip()
    chat_id = str(d.get("chatId", "")).strip()
    if token and chat_id:
        return token, chat_id
    return os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")


def _get_discord_webhook() -> str:
    """Our settings → DISCORD_WEBHOOK_URL env → the stock ikabot config (global.json)."""
    url = str(_read_settings().get("discordWebhook", "")).strip()
    if url:
        return url
    url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if url:
        return url
    try:
        with open(_STOCK_GLOBAL_PATH) as f:
            g = json.load(f)
        for root in (g, g.get("shared", {})):
            url = str((root.get("discord") or {}).get("webhookUrl", "")).strip()
            if url:
                return url
    except Exception:
        pass
    return ""


def _strip_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def html_to_discord(text: str) -> str:
    """Telegram-HTML (the format every notify_* writes) → Discord markdown."""
    text = re.sub(r"</?b>", "**", text)
    text = re.sub(r"</?i>", "*", text)
    text = re.sub(r"</?code>", "`", text)
    return _strip_tags(text)


def build_discord_payload(text: str, level: str = "info") -> dict:
    """One embed per alert: first line → title, the rest → description, colour by level."""
    lines = text.split("\n")
    title = _strip_tags(lines[0]).strip()[:256]
    description = html_to_discord("\n".join(lines[1:])).strip()[:4096]
    embed = {
        "title": title or "ikabot",
        "color": LEVEL_COLORS.get(level, LEVEL_COLORS["info"]),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": "ikabot"},
    }
    if description:
        embed["description"] = description
    return {"username": "ikabot", "embeds": [embed]}


def _post_json(url: str, payload: dict) -> None:
    body = json.dumps(payload).encode()
    req = Request(url, data=body, headers={"Content-Type": "application/json",
                                           "User-Agent": _USER_AGENT})
    urlopen(req, timeout=_HTTP_TIMEOUT)


def _send_telegram(text: str):
    """True = sent, False = failed, None = not configured."""
    token, chat_id = _get_credentials()
    if not token or not chat_id:
        return None
    try:
        _post_json(f"https://api.telegram.org/bot{token}/sendMessage",
                   {"chat_id": chat_id, "text": text, "parse_mode": "HTML"})
        return True
    except Exception:
        return False


def _send_discord(text: str, level: str = "info"):
    """True = sent, False = failed, None = not configured."""
    url = _get_discord_webhook()
    if not url:
        return None
    try:
        _post_json(url, build_discord_payload(text, level))
        return True
    except Exception:
        return False


def _rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else LEVELS.index("info")


def _channel_wants(channel: str, level: str, category: str = "system", settings=None) -> bool:
    """Per-channel severity floor (`<channel>MinLevel`) and muted categories
    (`<channel>Muted`). Critical alerts always pass the category mute."""
    d = _read_settings() if settings is None else settings
    floor = str(d.get(f"{channel}MinLevel", "") or DEFAULT_MIN_LEVEL[channel])
    if _rank(level) < _rank(floor):
        return False
    muted = d.get(f"{channel}Muted") or []
    if level != "critical" and isinstance(muted, list) and category in muted:
        return False
    return True


def _send(text: str, level: str = "info", category: str = "system", force: bool = False) -> dict:
    """Fan out to every configured channel whose filters the alert clears; one channel failing
    never affects the other or the caller. Returns {channel: True|False|None} (None = not
    configured or filtered out). `force` skips the filters (the UI test button)."""
    d = _read_settings()
    return {
        "telegram": _send_telegram(text)
                    if force or _channel_wants("telegram", level, category, d) else None,
        "discord":  _send_discord(text, level)
                    if force or _channel_wants("discord", level, category, d) else None,
    }


def notify_once(key: str, text: str, level: str = "info", category: str = "system") -> None:
    """Send once per condition: repeats are dropped until clear_once(key) — for states the bot
    re-checks every cycle (gold floor, no ships) so they alert on entry, not on every pass."""
    if key in _once_keys:
        return
    _once_keys.add(key)
    _send(text, level=level, category=category)


def clear_once(key: str) -> None:
    _once_keys.discard(key)


def _esc(s) -> str:
    """Escape game-sourced names (cities, players) for Telegram HTML — a stray '<' or '&'
    in a name made Telegram reject the whole message."""
    return html.escape(str(s if s is not None else "?"), quote=False)


def _pt_int(n: int) -> str:
    """Thousands with '.' like the game UI (72.517)."""
    return f"{int(n):,}".replace(",", ".")


# ── Periodic digest ───────────────────────────────────────────────────────────
# Every alert-worthy event also bumps a counter; maybe_send_digest() (called from the bot's
# ≤60s sleep loop) sends one summary hourly or daily and resets them. Counters live in a JSON
# file next to the settings so a restart doesn't lose the day.
_DIGEST_FIELDS = ("spiesTrained", "raids", "raidsFailed", "lootTotal", "wineBought", "wineGold", "spiesLost",
                  "spyFailed", "swept", "drained", "builds", "transports", "incoming",
                  "subsystemDown")
DEFAULT_DIGEST = {"digest": "daily", "digestHour": 21}


def _digest_path() -> str:
    return os.path.join(os.path.dirname(_SETTINGS_PATH), "notify_digest.json")


def _load_digest() -> dict:
    try:
        with open(_digest_path()) as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("counts", {})
            d.setdefault("loot", [0, 0, 0, 0, 0])
            return d
    except Exception:
        pass
    return {"since": int(time.time()), "lastSentAt": 0, "counts": {}, "loot": [0, 0, 0, 0, 0]}


def _save_digest(d: dict) -> None:
    path = _digest_path()
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, path)


def _record(loot=None, **incs) -> None:
    """Bump digest counters; never raises (a stats write must not break an alert)."""
    try:
        d = _load_digest()
        for k, v in incs.items():
            d["counts"][k] = int(d["counts"].get(k, 0)) + int(v)
        if loot:
            res = [int(x or 0) for x in (list(loot) + [0] * 5)[:5]]
            d["loot"] = [a + b for a, b in zip(d["loot"], res)]
            d["counts"]["lootTotal"] = int(d["counts"].get("lootTotal", 0)) + sum(res)
        _save_digest(d)
    except Exception:
        pass


def _digest_due(d: dict, settings: dict, now: float) -> bool:
    mode = settings.get("digest", DEFAULT_DIGEST["digest"])
    last = int(d.get("lastSentAt", 0) or 0)
    if mode == "hourly":
        return now - last >= 3600
    if mode == "daily":
        hour = int(settings.get("digestHour", DEFAULT_DIGEST["digestHour"]))
        lt = time.localtime(now)
        sched = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, 0, 0, 0, 0, -1))
        if now < sched:
            sched -= 86400               # today's slot not reached → the last one was yesterday
        return last < sched
    return False


def format_digest(d: dict, now: float) -> str:
    c = d.get("counts", {})
    hours = max(1, round((now - int(d.get("since", now))) / 3600))
    lines = [_t("digest_title", hours=hours)]
    if c.get("raids") or c.get("lootTotal"):
        line = _t("digest_raids", raids=c.get("raids", 0))
        if c.get("raidsFailed"):
            line += _t("digest_raids_failed", failed=c["raidsFailed"])
        lines.append(line)
        parts = [f"{i} {_pt_int(v)}" for i, v in zip(_LOOT_ICONS, d.get("loot", [])) if v]
        lines.append(_t("digest_loot", total=_pt_int(c.get("lootTotal", 0)))
                     + (f" ({' · '.join(parts)})" if parts else ""))
    if c.get("swept") or c.get("drained"):
        lines.append(_t("digest_swept", swept=c.get("swept", 0), drained=c.get("drained", 0)))
    if c.get("spiesTrained"):
        lines.append(_t("digest_spies_trained", n=c["spiesTrained"]))
    if c.get("spiesLost") or c.get("spyFailed"):
        lines.append(_t("digest_spies_lost", lost=c.get("spiesLost", 0), failed=c.get("spyFailed", 0)))
    if c.get("wineBought"):
        lines.append(_t("digest_wine", wine=_pt_int(c["wineBought"]), gold=_pt_int(c.get("wineGold", 0))))
    if c.get("builds"):
        lines.append(_t("digest_builds", n=c["builds"]))
    if c.get("transports"):
        lines.append(_t("digest_transports", n=c["transports"]))
    if c.get("incoming"):
        lines.append(_t("digest_incoming", n=c["incoming"]))
    if c.get("subsystemDown"):
        lines.append(_t("digest_subsystem_down", n=c["subsystemDown"]))
    if len(lines) == 1:
        lines.append(_t("digest_empty"))
    return "\n".join(lines)


def maybe_send_digest(now: float = None) -> bool:
    """Send the summary if its slot is due; returns True when sent. The first call only
    arms the schedule (no digest straight after a fresh install/restart)."""
    now = time.time() if now is None else now
    try:
        settings = _read_settings()
        d = _load_digest()
        if not d.get("lastSentAt"):
            d["lastSentAt"] = int(now)
            _save_digest(d)
            return False
        if not _digest_due(d, settings, now):
            return False
        empty = not any(int(v or 0) for v in d.get("counts", {}).values())
        if not (empty and settings.get("digest") == "hourly"):   # quiet hours: skip, daily: always
            _send(format_digest(d, now), level="info", category="digest")
        _save_digest({"since": int(now), "lastSentAt": int(now), "counts": {},
                      "loot": [0, 0, 0, 0, 0]})
        return True
    except Exception:
        return False


# ── Alerts ────────────────────────────────────────────────────────────────────

def notify_started(cycle: int) -> None:
    _send(_t("started", cycle=cycle), category="system")


def notify_construction_done(city: str, building: str, level: int) -> None:
    _record(builds=1)
    _send(_t("construction_done", city=_esc(city), building=_esc(building), level=level),
          level="success", category="build")


def notify_transport_error(city: str, resource: str, origin: str) -> None:
    _send(_t("transport_error", city=_esc(city), resource=_esc(resource), origin=_esc(origin)),
          level="warning", category="transport")


def notify_queue_item_dropped(kind: str, what: str, why: str) -> None:
    """A queued item the bot gave up on and removed (it used to leave only a log line).
    kind: 'transport' | 'build' | 'combat'."""
    title = _t("dropped_" + kind if kind in ("transport", "build", "combat") else "dropped_other")
    _send(f"🗑️ <b>{title}</b>\n{_esc(what)}\n{_esc(why)}", level="error",
          category=kind if kind in ("transport", "build", "combat") else "system")


def notify_wine_critical(city: str, hours_left: float) -> None:
    global _wine_critical_notified
    if city in _wine_critical_notified:
        return
    _wine_critical_notified.add(city)
    _send(_t("wine_critical", city=_esc(city), hours=hours_left),
          level="warning", category="wine")


def clear_wine_critical(city: str) -> None:
    _wine_critical_notified.discard(city)


def notify_attack_dispatched(origin: str, target_city: str, player: str, mission: str) -> None:
    # The digest's "raids" are plunder waves only — a blockade or a deployment is not a raid
    # (a fleet target used to count twice per round).
    if mission == "army":
        _record(raids=1)
    icon = "⚓" if mission == "fleet" else "⚔️"
    _send(_t("attack_dispatched", icon=icon, origin=_esc(origin), target=_esc(target_city),
             player=_esc(player)),
          category="combat")


def notify_attack_failed(target_city: str, player: str, attempts: int) -> None:
    _record(raidsFailed=1)
    _send(_t("attack_failed", target=_esc(target_city), player=_esc(player), attempts=attempts),
          level="error", category="combat")


def notify_blockade_wasted(target_city: str, player: str, deferrals: int) -> None:
    """The blockade left but its troops never did (no free trade ships): no loot (#32)."""
    _record(raidsFailed=1)
    _send(_t("blockade_wasted", target=_esc(target_city), player=_esc(player), deferrals=deferrals),
          level="warning", category="combat")


def notify_attack_incoming(origin: str, target_city: str, eta_mins: int,
                           troops: int, fleets: int) -> None:
    _record(incoming=1)
    parts = []
    if troops:
        parts.append(_t("incoming_troops", n=troops))
    if fleets:
        parts.append(_t("incoming_ships", n=fleets))
    detail = " · ".join(parts) if parts else _t("incoming_hostile")
    _send(_t("attack_incoming", origin=_esc(origin), target=_esc(target_city), eta=eta_mins,
             detail=detail),
          level="critical", category="combat")


def notify_farm_blocked(target_city: str, player: str, combat_ships: int) -> None:
    _send(_t("farm_blocked", target=_esc(target_city), player=_esc(player), ships=combat_ships),
          level="warning", category="farm")


def notify_farm_drained(target_city: str, player: str, loot: int) -> None:
    _record(drained=1)
    _send(_t("farm_drained", target=_esc(target_city), player=_esc(player), loot=_pt_int(loot)),
          category="farm")


def notify_farm_empty_returns(target_city: str, player: str, count: int) -> None:
    _send(_t("farm_empty_returns", target=_esc(target_city), player=_esc(player), count=count),
          level="warning", category="farm")


def notify_farm_port_blocked(target_id: str, target_city: str, player: str, blocker: str) -> None:
    """Once per blockade episode (farm_manager clears the key when the port is free again)."""
    notify_once(f"farm-port-blocked:{target_id}",
                _t("farm_port_blocked", target=_esc(target_city), player=_esc(player),
                   blocker=_esc(blocker)),
                level="warning", category="farm")


def notify_farm_active(target_city: str, player: str) -> None:
    _send(_t("farm_active", target=_esc(target_city), player=_esc(player)),
          level="warning", category="farm")


def notify_farm_reactivated(target_city: str, player: str) -> None:
    _send(_t("farm_reactivated", target=_esc(target_city), player=_esc(player)),
          level="info", category="farm")


def notify_farm_waiting_reserve(free_raw: int, reserve: int, floor: int) -> None:
    """The wine ship reserve is the only thing holding the farm back: once per episode."""
    notify_once("farm-reserve",
                _t("farm_waiting_reserve", free=free_raw, reserve=reserve,
                   left=max(0, free_raw - reserve), floor=floor),
                level="info", category="farm")


def clear_farm_waiting_reserve() -> None:
    clear_once("farm-reserve")


_LOOT_ICONS = ("🪵", "🍷", "🪨", "💎", "🌋")   # wood, wine, marble, crystal, sulfur


def format_returned_loot(from_city: str, from_player: str, to_city: str, resources,
                         coords=None, arrival_ts: int = 0) -> str:
    """Telegram text for plunder on its way home. Names the plundered CITY, its owner and the
    island coordinates (the old message only had the player name where the place belonged),
    with the per-resource breakdown and the arrival time."""
    res = [int(x or 0) for x in (list(resources or []) + [0] * 5)[:5]]
    where = _esc(from_city or "?")
    if from_player:
        where += f" ({_esc(from_player)})"
    if coords and coords[0] is not None and coords[1] is not None:
        where += f" [{coords[0]}:{coords[1]}]"
    parts = [f"{icon} {_pt_int(v)}" for icon, v in zip(_LOOT_ICONS, res) if v > 0]
    lines = [_t("loot_title"),
             f"{where} → {_esc(to_city or '?')}",
             " · ".join(parts) if parts else _t("loot_no_resources"),
             _t("loot_total", total=_pt_int(sum(res)))]
    if arrival_ts:
        lines[-1] += _t("loot_arrives", time=time.strftime('%H:%M', time.localtime(int(arrival_ts))))
    return "\n".join(lines)


def notify_returned_loot(from_city: str, from_player: str, to_city: str, resources,
                         coords=None, arrival_ts: int = 0) -> None:
    _record(loot=resources)
    _send(format_returned_loot(from_city, from_player, to_city, resources, coords, arrival_ts),
          level="success", category="farm")


def notify_subsystem_down(subsystem: str, consecutive: int, error: str) -> None:
    _record(subsystemDown=1)
    _send(_t("subsystem_down", subsystem=_esc(subsystem), count=consecutive, error=_esc(error)),
          level="error", category="system")


def notify_subsystem_recovered(subsystem: str) -> None:
    _send(_t("subsystem_recovered", subsystem=_esc(subsystem)),
          level="success", category="system")


def notify_bot_fatal() -> None:
    _send(_t("bot_fatal"), level="critical", category="system")


def notify_session_expired(minutes: int) -> None:
    _send(_t("session_expired", minutes=minutes), level="warning", category="system")


def notify_bot_offline(minutes: int) -> None:
    global _offline_notified
    if _offline_notified:
        return
    _offline_notified = True
    _send(_t("bot_offline", minutes=minutes), level="critical", category="system")


def clear_bot_offline() -> None:
    global _offline_notified
    _offline_notified = False


def notify_spy_failed(target_city: str, player: str, error: str, spies_lost: bool) -> None:
    if spies_lost:
        _record(spiesLost=1)
        _send(_t("spies_lost", target=_esc(target_city), player=_esc(player), error=_esc(error)),
              level="warning", category="spy")
    else:
        _record(spyFailed=1)
        _send(_t("spy_failed", target=_esc(target_city), player=_esc(player), error=_esc(error)),
              level="activity", category="spy")


def notify_game_cheat_flag(target_city: str, leg: str, text: str) -> None:
    """The game answered an executeMission with its anti-cheat message (logs IP + player id).
    The bot never repeats that call, but it must be looked at."""
    _send(_t("game_cheat_flag", target=_esc(target_city), leg=_esc(leg), text=_esc(text)[:200]),
          level="error", category="spy")


def notify_spy_agents_lost(target_city: str, player: str, lost: int, sent: int, subject: str = "") -> None:
    """Agents lost on a mission that otherwise went through (numbers from the game's report)."""
    _record(spiesLost=1)
    who = f" ({_esc(player)})" if player else ""
    extra = f"\n{_esc(subject)}" if subject else ""
    _send(_t("spy_agents_lost", target=_esc(target_city), who=who, lost=lost, sent=sent, extra=extra),
          level="warning", category="spy")


def notify_target_swept(target_city: str, player: str, fleet_target: bool) -> None:
    _record(swept=1)
    verdict = _t("swept_fleet" if fleet_target else "swept_clear")
    _send(_t("target_swept", target=_esc(target_city), player=_esc(player), verdict=verdict),
          level="info", category="farm")


def notify_wine_bought(bought: int, spent: int, avg_price, buys, dry_run: bool) -> None:
    if not dry_run:
        _record(wineBought=bought, wineGold=spent)
    lines = [_t("wine_buy_line", amount=_pt_int(b['amount']), price=b['price'],
                seller=_esc(b['seller']), city=_esc(b['toCity']))
             for b in (buys or [])[:8]]
    title = _t("wine_bought_dry") if dry_run else _t("wine_bought_title")
    body = _t("wine_bought_body", bought=_pt_int(bought), spent=_pt_int(spent), avg=avg_price)
    _send("\n".join([title, body] + lines), level="activity" if dry_run else "success",
          category="wine")


def notify_wine_buy_blocked(reason: str, detail: str = "") -> None:
    """Brake state (gold floor, no ships): once on entry, again only after it clears."""
    text = _t("wine_buy_blocked", reason=_esc(reason))
    if detail:
        text += f" — {_esc(detail)}"
    notify_once(f"wine-buy:{reason}", text, level="warning", category="wine")


def clear_wine_buy_blocked() -> None:
    for k in [k for k in _once_keys if k.startswith("wine-buy:")]:
        _once_keys.discard(k)


def notify_wine_balanced(shipments) -> None:
    """One message per balancer pass: [(src, dest, amount, ships), ...]."""
    if not shipments:
        return
    total = sum(int(a) for _, _, a, _ in shipments)
    lines = [_t("wine_balanced_line", src=_esc(s), dest=_esc(d), amount=_pt_int(a), ships=n)
             for s, d, a, n in shipments[:10]]
    _send("\n".join([_t("wine_balanced", total=_pt_int(total), count=len(shipments))] + lines),
          level="activity", category="wine")


def notify_transport_sent(origin: str, dest: str, summary: str) -> None:
    _record(transports=1)
    _send(_t("transport_sent", origin=_esc(origin), dest=_esc(dest), summary=_esc(summary)),
          level="activity", category="transport")


def notify_consolidation_done(dest: str, summary: str) -> None:
    _send(_t("consolidation_done", dest=_esc(dest), summary=_esc(summary)),
          level="activity", category="transport")


def notify_world_scan_done(players: int) -> None:
    _send(_t("world_scan_done", players=_pt_int(players)),
          level="activity", category="system")


def notify_spies_trained(orders, failed, dry_run: bool) -> None:
    """One message per spy-builder pass (F14)."""
    n = sum(int(o["amount"]) for o in orders)
    if n and not dry_run:
        _record(spiesTrained=n)
    gold = sum(int(o["gold"]) for o in orders)
    crystal = sum(int(o["crystal"]) for o in orders)
    title = _t("spies_trained_dry") if dry_run else _t("spies_trained_title")
    lines = [title, _t("spies_trained_body", n=n, cities=len(orders), gold=_pt_int(gold),
                       crystal=_pt_int(crystal))]
    lines += [f"• {_esc(o['name'])}: {o['amount']}" for o in orders[:13]]
    lines += [f"✗ {_esc(o['name'])}: {_esc(o.get('reason', ''))}" for o in (failed or [])[:5]]
    level = "warning" if failed else ("activity" if dry_run else "success")
    _send("\n".join(lines), level=level, category="spy")
