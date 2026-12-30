#! /usr/bin/env python3
# -*- coding: utf-8 -*-

import contextlib
import json
import logging
import logging.handlers
import os
import random
import re
import sys
import time

LOGS_DIR = "/tmp/ikalogs/"
LOG_FILE_PATH = os.path.join(LOGS_DIR, "bot.log")
PAUSE_PATH    = os.path.join(LOGS_DIR, "pause.json")


def _setup_logger():
    """Terminal shows LOG_LEVEL+ (default INFO: events only — routine chatter lives at
    DEBUG); bot.log always records DEBUG so nothing is lost for troubleshooting."""
    _log = logging.getLogger("ikabot")
    if not _log.handlers:
        _handler = logging.StreamHandler()
        _handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s",
            datefmt="%H:%M:%S",
        ))
        _handler.setLevel(getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO))
        _log.addHandler(_handler)
        # File handler (bounded) so the dashboard can tail the bot log (F10). The test suite
        # turns it off (IKABOT_NO_FILE_LOG=1, set in tests/conftest.py): on a dev machine the
        # tests used to append their fixture log lines to the host's /tmp/ikalogs/bot.log.
        if os.getenv("IKABOT_NO_FILE_LOG") != "1":
            try:
                os.makedirs(LOGS_DIR, exist_ok=True)
                _fh = logging.handlers.RotatingFileHandler(
                    LOG_FILE_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
                _fh.setFormatter(logging.Formatter(
                    "%(asctime)s %(levelname)s %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                ))
                _fh.setLevel(logging.DEBUG)
                _log.addHandler(_fh)
            except Exception:
                pass
        _log.setLevel(logging.DEBUG)
        _log.propagate = False
    # Silence ikabot's internal HTTP/session debug noise
    for _noisy in ("ikabot.web", "ikabot.web.session", "ikabot.helpers"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)
    return _log


logger = _setup_logger()


def is_paused():
    """Global pause (F11): when True the bot keeps collecting data but launches no
    new actions — building constructions, transports/consolidation and combat
    dispatches. Toggled from the dashboard via pause.json on the shared volume."""
    try:
        with open(PAUSE_PATH) as f:
            return bool(json.load(f).get("paused", False))
    except Exception:
        return False


QUEUE_JSON_PATH           = os.path.join(LOGS_DIR, "building_queue.json")
QUEUE_SETTINGS_PATH       = os.path.join(LOGS_DIR, "queue_settings.json")
LAST_ALIVE_JSON_PATH      = os.path.join(LOGS_DIR, "last_alive.json")
DOWNTIME_WINDOWS_PATH     = os.path.join(LOGS_DIR, "downtime_windows.json")
EMPIRE_SCAN_STATUS_PATH   = os.path.join(LOGS_DIR, "empire_scan_status.json")
FORCE_EMPIRE_FLAG         = os.path.join(LOGS_DIR, ".force_empire_update")
FORCE_QUEUE_FLAG          = os.path.join(LOGS_DIR, ".force_queue_check")
FORCE_MOVEMENTS_FLAG      = os.path.join(LOGS_DIR, ".force_movements_update")
FORCE_IMPORT_REPORTS_FLAG = os.path.join(LOGS_DIR, ".force_import_reports")
FORCE_MILITARY_FLAG       = os.path.join(LOGS_DIR, ".force_military_update")
FORCE_COSTS_FLAG          = os.path.join(LOGS_DIR, ".force_costs_update")
FORCE_WINE_BUY_FLAG       = os.path.join(LOGS_DIR, ".force_wine_buy")
SCAN_CHECKPOINT_PATH      = os.path.join(LOGS_DIR, "world_scan_checkpoint.json")


def _parse_duration(value, default):
    """Converte string de duração (ex: '3h', '2d', '30m') ou segundos inteiros para segundos."""
    if value is None:
        return default
    value = str(value).strip().lower()
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(d|h|m|s)?', value)
    if not match:
        return default
    amount, unit = float(match.group(1)), match.group(2) or 's'
    multipliers = {'d': 86400, 'h': 3600, 'm': 60, 's': 1}
    return int(amount * multipliers[unit])


UPDATE_INTERVAL                 = _parse_duration(os.getenv("EMPIRE_UPDATE_INTERVAL"), 3600)
MAX_HISTORY_LINES               = 2160
BUILDING_COSTS_UPDATE_INTERVAL  = _parse_duration(os.getenv("BUILDING_COSTS_UPDATE_INTERVAL"), 3 * 24 * 3600)
WORLD_SCAN_UPDATE_INTERVAL      = _parse_duration(os.getenv("WORLD_SCAN_UPDATE_INTERVAL"), 7 * 24 * 3600)
WORLD_SCAN_RADIUS               = int(os.getenv("WORLD_SCAN_RADIUS", 10))
LOG_LANG                        = os.getenv("LOG_LANG", "en")


def _parse_active_hours(value):
    """Parse 'H-H' string into (start_hour, end_hour). Returns (0, 24) if unset/invalid."""
    if not value:
        return 0, 24
    try:
        parts = str(value).strip().split('-')
        start, end = int(parts[0]), int(parts[1])
        if 0 <= start < end <= 24:
            return start, end
    except Exception:
        pass
    return 0, 24


# ONE active window for everything the bot does in the game (P13.32). There used to be two:
# QUEUE_ACTIVE_HOURS (plus the "active hours" set in the dashboard) decided when the bot slept
# and when it built, while SCAN_ACTIVE_HOURS alone decided when it spied, raided, farmed and
# shipped. With SCAN_ACTIVE_HOURS left empty — as it was — those ran around the clock while the
# dashboard said 7–23. The window is now: the dashboard setting (queue_settings.json), else
# QUEUE_ACTIVE_HOURS, else SCAN_ACTIVE_HOURS (kept as a fallback name), else always.
ACTIVE_HOURS_START, ACTIVE_HOURS_END = _parse_active_hours(
    os.getenv("QUEUE_ACTIVE_HOURS") or os.getenv("SCAN_ACTIVE_HOURS") or "")
SCAN_ACTIVE_HOURS_START, SCAN_ACTIVE_HOURS_END = ACTIVE_HOURS_START, ACTIVE_HOURS_END   # alias
SCAN_NIGHT_INTERVAL = _parse_duration(os.getenv("SCAN_NIGHT_INTERVAL", "4h"), 4 * 3600)
WINE_CRITICAL_NOTIFY_SECS = _parse_duration(os.getenv("WINE_CRITICAL_NOTIFY_HOURS", "2h"), 7200)

_LM = {
    "farm_held_slots": {
        "en": "[farm] {busy}/{max} attack slots busy ({who} returns at {at}) — {n} raid(s) waiting: {targets}",
        "pt": "[farm] {busy}/{max} slots de ataque ocupados ({who} regressa às {at}) — {n} ataque(s) à espera: {targets}",
    },
    "farm_held_slots_unknown": {
        "en": "[farm] {busy}/{max} attack slots busy — {n} raid(s) waiting: {targets}",
        "pt": "[farm] {busy}/{max} slots de ataque ocupados — {n} ataque(s) à espera: {targets}",
    },
    "farm_held_ships": {
        "en": "[farm] {free} free ships (< {floor}) for a parallel raid — {n} raid(s) retry in {mins}min: {targets}",
        "pt": "[farm] {free} navios livres (< {floor}) para um ataque em paralelo — {n} ataque(s) tentam de novo em {mins}min: {targets}",
    },
    "farm_held_cycle": {
        "en": "[farm] one dispatch per cycle — {n} target(s) go on the next wakes, by priority: {targets}",
        "pt": "[farm] um despacho por ciclo — {n} alvo(s) seguem nos próximos acordares, por prioridade: {targets}",
    },
    "own_cities_missing": {
        "en": "[world_scan] own_cities.json not found, waiting for next cycle...",
        "pt": "[world_scan] own_cities.json não encontrado, a aguardar próximo ciclo...",
    },
    "world_scan_start": {
        "en": "World scan started (radius={radius})...",
        "pt": "World scan iniciado (raio={radius})...",
    },
    "scan_status_shallow": {
        "en": "[world_scan] Scanning map...",
        "pt": "[world_scan] A escanear mapa...",
    },
    "scan_status_quadrant": {
        "en": "[world_scan] Map ({x_min}-{x_max},{y_min}-{y_max})...",
        "pt": "[world_scan] Mapa ({x_min}-{x_max},{y_min}-{y_max})...",
    },
    "scan_islands_count": {
        "en": "[world_scan] {n} islands to scan within radius {radius}...",
        "pt": "[world_scan] {n} ilhas a escanear no raio {radius}...",
    },
    "scan_shallow_complete": {
        "en": "[world_scan] Shallow scan done — {n} islands queued for incremental deep scan",
        "pt": "[world_scan] Shallow scan concluído — {n} ilhas em fila para deep scan incremental",
    },
    "scan_status_deep": {
        "en": "[world_scan] Scanning {n} islands...",
        "pt": "[world_scan] A escanear {n} ilhas...",
    },
    "scan_island_pause": {
        "en": "[world_scan] Pause {pause}s | Island {i}/{total} ({x},{y})...",
        "pt": "[world_scan] Pausa {pause}s | Ilha {i}/{total} ({x},{y})...",
    },
    "scan_island_done": {
        "en": "[world_scan] Island {i}/{total} ({x},{y}) processed",
        "pt": "[world_scan] Ilha {i}/{total} ({x},{y}) processada",
    },
    "scan_island_error": {
        "en": "[world_scan] Error on island {id}: {err}",
        "pt": "[world_scan] Erro na ilha {id}: {err}",
    },
    "scan_status_done": {
        "en": "[world_scan] Done: {n} inactive/vacation players found",
        "pt": "[world_scan] Concluído: {n} inactivos/férias encontrados",
    },
    "scan_done": {
        "en": "[world_scan] Done: {n} inactive/vacation players found.",
        "pt": "[world_scan] Concluído: {n} inactivos/férias encontrados.",
    },
    "scan_error": {
        "en": "[world_scan] World scan error:",
        "pt": "[world_scan] Erro no world scan:",
    },
    "scan_status_error": {
        "en": "[world_scan] Error during scan",
        "pt": "[world_scan] Erro durante o scan",
    },
    "costs_start": {
        "en": "[costs] Starting building cost extraction (human mode)...",
        "pt": "[costs] A iniciar extração de custos de edificios (modo humano)...",
    },
    "costs_city_pause": {
        "en": "[costs] Pause {pause}s before next city...",
        "pt": "[costs] Pausa de {pause}s antes de próxima cidade...",
    },
    "costs_city_start": {
        "en": "[costs] Costs: {city}...",
        "pt": "[costs] Custos: {city}...",
    },
    "costs_city_done": {
        "en": "[costs] Success: {city} — {n} buildings with costs extracted.",
        "pt": "[costs] Sucesso: {city} — {n} edificios com custos extraídos.",
    },
    "costs_city_error": {
        "en": "[costs] Error extracting costs for city {id}:",
        "pt": "[costs] Erro ao extrair custos de cidade {id}:",
    },
    "costs_done": {
        "en": "[costs] Building cost extraction done!",
        "pt": "[costs] Extração de custos de edificios concluída!",
    },
    "costs_error": {
        "en": "[costs] Error in cost extraction:",
        "pt": "[costs] Erro na extração de custos:",
    },
    "movements_error": {
        "en": "[empire] Warning: could not collect movements:",
        "pt": "[empire] Aviso: não foi possível recolher movimentos:",
    },
    "empire_start_1": {
        "en": "[empire] Empire Function started in background!",
        "pt": "[empire] Empire Function arrancada em Segundo Plano!",
    },
    "empire_start_2": {
        "en": "[empire] Silently collecting empire data every {interval} seconds...",
        "pt": "[empire] Extrai dados do império silenciosamente a cada {interval} segundos...",
    },
    "cycle_start": {
        "en": "[empire] Updating empire JSON files...",
        "pt": "[empire] A atualizar ficheiros JSON do Imperio...",
    },
    "city_done": {
        "en": "[empire] Success: City {city} extracted.",
        "pt": "[empire] Sucesso: Cidade {city} extraída.",
    },
    "cycle_done": {
        "en": "[empire] Empire updated: {n} cities ({mins} min)",
        "pt": "[empire] Império actualizado: {n} cidades ({mins} min)",
    },
    "cycle_error": {
        "en": "[empire] Error during data extraction:",
        "pt": "[empire] Erro durante extracção de dados:",
    },
    "worker_fatal_exit": {
        "en": "[worker] fatal exit ({reason}) — session rotated/shutdown; empireFunction terminating (supervisor will respawn).",
        "pt": "[worker] saída fatal ({reason}) — sessão rodada/encerramento; empireFunction a terminar (o supervisor vai relançar).",
    },
    "queue_cycle_start": {
        "en": "[build] Processing building queue...",
        "pt": "[build] A processar fila de construção...",
    },
    "queue_city_not_found": {
        "en": "[build] city '{city}' not found in session, skipping.",
        "pt": "[build] cidade '{city}' não encontrada na sessão, a ignorar.",
    },
    "queue_building_not_found": {
        "en": "[build] {city}: building '{building}' not found, removing from queue.",
        "pt": "[build] {city}: edifício '{building}' não encontrado, a remover da fila.",
    },
    "queue_max_level": {
        "en": "[build] {city}: {building} already at max level, removing from queue.",
        "pt": "[build] {city}: {building} já está no nível máximo, a remover da fila.",
    },
    "queue_target_reached": {
        "en": "[build] {city}: {building} reached target level {level}, removing from queue.",
        "pt": "[build] {city}: {building} atingiu nível alvo {level}, a remover da fila.",
    },
    "queue_no_resources": {
        "en": "[build] {city}: {building} — insufficient resources, will retry next cycle.",
        "pt": "[build] {city}: {building} — recursos insuficientes, tenta no próximo ciclo.",
    },
    "queue_city_busy": {
        "en": "[build] {city}: construction already in progress, skipping.",
        "pt": "[build] {city}: construção já em curso, a saltar.",
    },
    "queue_prestage": {
        "en": "[build] {city}: pre-staging resources for next item ({building}) while busy.",
        "pt": "[build] {city}: a pré-posicionar recursos para o próximo item ({building}) durante a obra.",
    },
    "queue_started": {
        "en": "[build] {city}: started {building} {from_lv} → {to_lv}.",
        "pt": "[build] {city}: iniciada construção {building} {from_lv} → {to_lv}.",
    },
    "queue_start_failed": {
        "en": "[build] {city}: failed to start {building} (server rejected).",
        "pt": "[build] {city}: falhou ao iniciar {building} (servidor recusou).",
    },
    "queue_construction_done": {
        "en": "[build] {city}: {building} construction completed.",
        "pt": "[build] {city}: construção de {building} concluída.",
    },
    "queue_no_citizens": {
        "en": "[build] {city}: {building} — no free citizens, will retry next cycle.",
        "pt": "[build] {city}: {building} — sem cidadãos livres, tenta no próximo ciclo.",
    },
    "queue_attempting": {
        "en": "[build] {city}: attempting {building} lv{lv} (type={btype}, pos={pos}, canUpgrade={can}, citizens={cit})",
        "pt": "[build] {city}: a tentar {building} lv{lv} (tipo={btype}, pos={pos}, canUpgrade={can}, cidadãos={cit})",
    },
    "queue_post_resp": {
        "en": "[build] {city}: POST response: {resp}",
        "pt": "[build] {city}: resposta POST: {resp}",
    },
    "queue_game_feedback": {
        "en": "[build] {city}: game replied: {text}",
        "pt": "[build] {city}: o jogo respondeu: {text}",
    },
    "queue_step_timeout": {
        "en": "[build] {city}: upgrade step exceeded {secs}s watchdog (worker was blocking) — abandoning this cycle, will retry.",
        "pt": "[build] {city}: passo de upgrade passou o watchdog de {secs}s (worker bloqueado) — a abandonar este ciclo, tenta de novo.",
    },
    "queue_done": {
        "en": "[build] Building queue cycle done.",
        "pt": "[build] Ciclo da fila de construção concluído.",
    },
    "queue_stale_cleanup": {
        "en": "[build] inProgress entry for {city} ({building}) has no queue items and ETA passed — removing.",
        "pt": "[build] inProgress de {city} ({building}) sem itens na fila e ETA expirado — a remover.",
    },
    "queue_wake": {
        "en": "[build] Queue wake-up: checking constructions...",
        "pt": "[build] Acordei para a fila de construção: a verificar construções...",
    },
    "queue_sleep_until": {
        "en": "[build] Next construction ETA: {eta}. Sleeping {mins} min.",
        "pt": "[build] Próxima construção prevista: {eta}. A dormir {mins} min.",
    },
    "cycle_sleep": {
        "en": "[sleep] Sleeping {mins} min until next empire cycle.",
        "pt": "[sleep] A dormir {mins} min até ao próximo ciclo do império.",
    },
    "queue_no_cost_data": {
        "en": "[build] {city}: no cost data for {building}, retrying next cycle.",
        "pt": "[build] {city}: sem dados de custos para {building}, tenta no próximo ciclo.",
    },
    "queue_transport_missing": {
        "en": "[build] {city}: {building} — missing: {missing}",
        "pt": "[build] {city}: {building} — faltam: {missing}",
    },
    "queue_transport_waiting": {
        "en": "[build] {city}: resources in transit, waiting for arrival.",
        "pt": "[build] {city}: recursos a caminho, a aguardar chegada.",
    },
    "queue_no_ships": {
        "en": "[build] {city}: no ships available, retrying next cycle.",
        "pt": "[build] {city}: sem navios disponíveis, tenta no próximo ciclo.",
    },
    "queue_no_surplus": {
        "en": "[build] {city}: no surplus in other cities to send.",
        "pt": "[build] {city}: sem excedentes noutras cidades para enviar.",
    },
    "queue_transport_sent": {
        "en": "[build] {city}: sent {amount} {resource} from {origin} ({ships} ships).",
        "pt": "[build] {city}: enviou {amount} {resource} de {origin} ({ships} navios).",
    },
    "queue_transport_sent_bundle": {
        "en": "[build] {city}: sent {resources} from {origin} ({ships} ships).",
        "pt": "[build] {city}: enviou {resources} de {origin} ({ships} navios).",
    },
    "queue_freighter_sent": {
        "en": "[build] {city}: freighters — sent {resources} from {origin} ({ships} freighters).",
        "pt": "[build] {city}: cargueiros — enviou {resources} de {origin} ({ships} cargueiros).",
    },
    "queue_freighter_failed": {
        "en": "[build] {city}: freighter dispatch from {origin} rejected by server.",
        "pt": "[build] {city}: despacho de cargueiro de {origin} recusado pelo servidor.",
    },
    "queue_transport_failed": {
        "en": "[build] {city}: transport from {origin} rejected by server.",
        "pt": "[build] {city}: transporte de {origin} recusado pelo servidor.",
    },
    "queue_outside_hours": {
        "en": "[build] outside active hours ({start}h–{end}h), skipping actions.",
        "pt": "[build] fora das horas activas ({start}h–{end}h), a saltar acções.",
    },
    "sleep_until_event": {
        "en": "[sleep] Next event ({kind}): {eta}. Sleeping {mins} min.",
        "pt": "[sleep] Próximo evento ({kind}): {eta}. A dormir {mins} min.",
    },
    "sleep_kind_transport": {
        "en": "transport arriving at a city waiting to build",
        "pt": "transporte a chegar a cidade à espera de construir",
    },
    "sleep_kind_spy": {
        "en": "spy",
        "pt": "espião",
    },
    "sleep_kind_farm": {
        "en": "farm",
        "pt": "farm",
    },
    "queue_sleep_until_hours": {
        "en": "[sleep] Outside active hours. Sleeping {mins} min until {start}h.",
        "pt": "[sleep] Fora das horas activas. A dormir {mins} min até às {start}h.",
    },
    "queue_movements_refresh": {
        "en": "[build] Transport dispatched — refreshing movements for ETA tracking.",
        "pt": "[build] Transporte enviado — a actualizar movimentos para rastreio de ETA.",
    },
    "scan_outside_hours": {
        "en": "[sleep] Outside active hours ({start}h–{end}h). Sleeping {mins} min (night interval).",
        "pt": "[sleep] Fora das horas activas ({start}h–{end}h). A dormir {mins} min (intervalo nocturno).",
    },
    # ── supervisor (bot_launcher) ──
    "supervisor_worker_exited": {
        "en": "[supervisor] worker empireFunction exited (code={code}, uptime={uptime}s) — respawning in {wait}s",
        "pt": "[supervisor] worker empireFunction terminou (code={code}, uptime={uptime}s) — a relançar em {wait}s",
    },
    "supervisor_session_expired": {
        "en": "[supervisor] game session expired (sent to the lobby — logged in elsewhere?) — restarting the bot in {minutes} min with a fresh login",
        "pt": "[supervisor] sessão do jogo expirou (enviado para o lobby — login noutro sítio?) — o bot reinicia daqui a {minutes} min com login novo",
    },
    "supervisor_restarting_container": {
        "en": "[supervisor] restarting the container to log in again",
        "pt": "[supervisor] a reiniciar o container para voltar a fazer login",
    },
    "supervisor_worker_respawned": {
        "en": "[supervisor] worker empireFunction respawned (pid={pid})",
        "pt": "[supervisor] worker empireFunction relançado (pid={pid})",
    },
    # ── login world (bot_launcher) ──
    "launcher_logged_in_world": {
        "en": "[login] Logged in to world {world} (server {server})",
        "pt": "[login] Sessão iniciada no mundo {world} (servidor {server})",
    },
    "launcher_world_mismatch": {
        "en": "[login] IKABOT_WORLD is '{expected}' but the login landed on world '{actual}'. Set IKABOT_WORLD to the world name shown in the lobby.",
        "pt": "[login] IKABOT_WORLD é '{expected}' mas o login entrou no mundo '{actual}'. Define IKABOT_WORLD com o nome do mundo que aparece no lobby.",
    },
    "launcher_world_not_set": {
        "en": "[login] This account has more than one world and IKABOT_WORLD is not set. Set it to the world's number or name: {available}",
        "pt": "[login] Esta conta tem mais do que um mundo e o IKABOT_WORLD não está definido. Define-o com o número ou o nome do mundo: {available}",
    },
    "launcher_world_ambiguous": {
        "en": "[login] More than one world is called '{world}' (IKABOT_WORLD): {matches}. Set IKABOT_WORLD to the number instead.",
        "pt": "[login] Há mais do que um mundo chamado '{world}' (IKABOT_WORLD): {matches}. Define o IKABOT_WORLD com o número.",
    },
    "launcher_config_error_wait": {
        "en": "[login] Waiting {mins} min before exiting, so the container does not log in again in a loop. Fix IKABOT_WORLD and restart it.",
        "pt": "[login] A esperar {mins} min antes de sair, para o container não voltar a fazer login em ciclo. Corrige o IKABOT_WORLD e reinicia-o.",
    },
    "launcher_world_not_found": {
        "en": "[login] World '{world}' (IKABOT_WORLD) is not among this account's worlds: {available}",
        "pt": "[login] O mundo '{world}' (IKABOT_WORLD) não está entre os mundos desta conta: {available}",
    },
    # ── subsystems, config, downtime (empire_utils) ──
    "subsystem_failed": {
        "en": "[{subsystem}] failed",
        "pt": "[{subsystem}] falhou",
    },
    "config_espionage_migration_failed": {
        "en": "[config] espionage_settings migration failed",
        "pt": "[config] migração de espionage_settings falhou",
    },
    "config_garrison_threshold_migrated": {
        "en": "[config] espionage_settings: garrisonThresholds (legacy) → garrisonThresholdTotal={total}",
        "pt": "[config] espionage_settings: garrisonThresholds (legado) → garrisonThresholdTotal={total}",
    },
    "config_unknown_key": {
        "en": "unknown key '{name}' — typo? (ignored, the default is used)",
        "pt": "chave desconhecida '{name}' — typo? (ignorada, usa-se o default)",
    },
    "config_wrong_type": {
        "en": "'{name}' is {got}, expected {expected}",
        "pt": "'{name}' é {got}, esperado {expected}",
    },
    "config_warning": {
        "en": "[config] {file}: {warning}",
        "pt": "[config] {file}: {warning}",
    },
    "requests_hour_summary": {
        "en": "[requests] {hour}h: {total} game requests (GET {get}, POST {post}, +~{tokens} token GET) — {detail}",
        "pt": "[pedidos] {hour}h: {total} pedidos ao jogo (GET {get}, POST {post}, +~{tokens} GET de token) — {detail}",
    },
    "requests_no_detail": {
        "en": "no detail",
        "pt": "sem detalhe",
    },
    "downtime_window_recorded": {
        "en": "[downtime] offline window of {mins} min recorded (timeouts will discount it)",
        "pt": "[downtime] janela offline de {mins} min registada (timeouts vão descontá-la)",
    },
    # ── espionage: safehouse counts and parsers (spy_counts, espionage_parsers) ──
    "espionage_safehouse_get_failed": {
        "en": "[espionage] GET safehouse {city} failed: {error}",
        "pt": "[espionage] GET safehouse {city} falhou: {error}",
    },
    "espionage_safehouse_no_html": {
        "en": "[espionage] safehouse {city}: no HTML in changeView (types: {types})",
        "pt": "[espionage] safehouse {city}: sem HTML no changeView (tipos: {types})",
    },
    "espionage_safehouse_counts_missing": {
        "en": "[espionage] safehouse {city}: inDefense/deployed missing. Relevant text: {snippet}",
        "pt": "[espionage] safehouse {city}: faltam inDefense/deployed. Texto relevante: {snippet}",
    },
    "espionage_snippet_none": {
        "en": "(none)",
        "pt": "(nenhum)",
    },
    "espionage_active_unknown_status": {
        "en": "[espionage] active: spyinfo block with unknown status — skipping",
        "pt": "[espionage] activa: bloco spyinfo com status desconhecido — a saltar",
    },
    "espionage_active_no_city": {
        "en": "[espionage] active: block without cityId/coords — skipping",
        "pt": "[espionage] activa: bloco sem cityId/coords — a saltar",
    },
    "espionage_active_found": {
        "en": "[espionage] active: {state} x={x} y={y} cityId={city_id} countdown={countdown}",
        "pt": "[espionage] activa: {state} x={x} y={y} cityId={city_id} countdown={countdown}",
    },
    "espionage_active_count": {
        "en": "[espionage] {n} active spy(ies) detected in the safehouse",
        "pt": "[espionage] {n} espião(ões) activo(s) detectado(s) no safehouse",
    },
    "espionage_reports_none": {
        "en": "[espionage] _parse_reports_from_html: no reports found in the HTML",
        "pt": "[espionage] _parse_reports_from_html: nenhum relatório encontrado no HTML",
    },
    "espionage_reports_found": {
        "en": "[espionage] _parse_reports_from_html: {n} report(s) found",
        "pt": "[espionage] _parse_reports_from_html: {n} relatório(s) encontrado(s)",
    },
    # ── spy training (spy_builder) ──
    "spy_build_counts_stale": {
        "en": "[spy-build] spy counts are {age}min old — skipping",
        "pt": "[spy-build] contagens dos espiões com {age}min — a saltar",
    },
    "spy_build_dry": {
        "en": "[spy-build][dry] would train {n} spy(ies) in {city} ({gold} gold, {crystal} crystal)",
        "pt": "[spy-build][dry] treinaria {n} espião(ões) em {city} ({gold} ouro, {crystal} cristal)",
    },
    "spy_build_ordered": {
        "en": "[spy-build] {n} spy(ies) in training in {city} ({gold} gold, {crystal} crystal)",
        "pt": "[spy-build] {n} espião(ões) em treino em {city} ({gold} ouro, {crystal} cristal)",
    },
    "spy_build_refused": {
        "en": "[spy-build] training refused in {city}: {reason}",
        "pt": "[spy-build] treino recusado em {city}: {reason}",
    },
    # Why a town got fewer spies than it needs (spy_build_status.json "notes").
    "spy_build_note_per_pass": {
        "en": "per-pass limit",
        "pt": "limite por passagem",
    },
    "spy_build_note_crystal": {
        "en": "crystal at the floor",
        "pt": "cristal no piso",
    },
    "spy_build_note_gold": {
        "en": "gold at the floor",
        "pt": "ouro no piso",
    },
    # ── building costs (costs_collector) ──
    "costs_table_unreadable": {
        "en": "[costs] cost table for {building} unreadable",
        "pt": "[costs] tabela de custos de {building} ilegível",
    },
    "costs_no_city_read": {
        "en": "[costs] no city read — previous costs kept",
        "pt": "[costs] nenhuma cidade lida — custos anteriores mantidos",
    },
    "costs_not_updated": {
        "en": "[costs] {city}: costs not updated this cycle — previous ones kept",
        "pt": "[costs] {city}: custos não actualizados neste ciclo — mantidos os anteriores",
    },
    # ── world scan and watchlist (scan_collector) ──
    "scan_write_failed": {
        "en": "[scan] writing world_scan.json failed",
        "pt": "[scan] escrita do world_scan.json falhou",
    },
    "watchlist_write_failed": {
        "en": "[watchlist] failed to save world_scan.json",
        "pt": "[watchlist] falha ao gravar world_scan.json",
    },
    "watchlist_rescanned": {
        "en": "[watchlist] {n} target island(s) rescanned",
        "pt": "[watchlist] {n} ilha(s) de alvos re-escaneada(s)",
    },
    # ── empire collector: alerts, loot, stale cities, military ──
    "alert_attack_incoming": {
        "en": "⚠️ [alert] incoming attack: {origin} → {destination} in ~{mins}min",
        "pt": "⚠️ [alert] ataque a chegar: {origin} → {destination} em ~{mins}min",
    },
    "loot_returned": {
        "en": "💰 [loot] {city} ({player}){coords} → {to}: {resources} = {total}, arrives at {at}",
        "pt": "💰 [loot] {city} ({player}){coords} → {to}: {resources} = {total}, chega às {at}",
    },
    "loot_alert_failed": {
        "en": "[loot] failed to send the Telegram alert",
        "pt": "[loot] falha a enviar alerta Telegram",
    },
    "loot_returns_summary": {
        "en": "💰 [loot] {n} return(s) with loot ({new} new)",
        "pt": "💰 [loot] {n} regresso(s) com saque ({new} novo(s))",
    },
    "loot_log_failed": {
        "en": "[loot] failed to record loot",
        "pt": "[loot] falha ao registar saque",
    },
    "loot_empty_return": {
        "en": "[loot] {city} ({player}) → {to}: plunder returns EMPTY (bounce or empty warehouse), arrives at {at}",
        "pt": "[loot] {city} ({player}) → {to}: pilhagem regressa VAZIA (ricochete ou armazém vazio), chega às {at}",
    },
    "loot_empty_log_failed": {
        "en": "[loot] failed to record empty return",
        "pt": "[loot] falha ao registar regresso vazio",
    },
    "empire_city_failed_no_previous": {
        "en": "[empire] city {city} failed and there is no previous data to keep",
        "pt": "[empire] cidade {city} falhou e não há dados anteriores para manter",
    },
    "empire_city_stale": {
        "en": "[empire] {city}: read failed this cycle — keeping the previous data (from {since})",
        "pt": "[empire] {city}: leitura falhou neste ciclo — a manter os dados anteriores (de {since})",
    },
    "military_city_counts": {
        "en": "[military] {city}: {troops} troop(s), {fleets} fleet(s)",
        "pt": "[military] {city}: {troops} tropa(s), {fleets} frota(s)",
    },
    "military_city_error": {
        "en": "[military] error {city}",
        "pt": "[military] erro {city}",
    },
    "military_write_failed": {
        "en": "[military] error writing military.json",
        "pt": "[military] erro ao escrever military.json",
    },
    "military_live_refresh_failed": {
        "en": "[military] live refresh of {city} failed",
        "pt": "[military] refresh ao vivo de {city} falhou",
    },
    "military_live_counts": {
        "en": "[military] {city} (live): {troops} troop(s), {fleets} fleet(s)",
        "pt": "[military] {city} (ao vivo): {troops} tropa(s), {fleets} frota(s)",
    },
    "db_empire_snapshot_failed": {
        "en": "[db] empire snapshot/history was not saved",
        "pt": "[db] snapshot/histórico do império não ficou gravado",
    },
    # ── build queue and smart_sleep (queue_processor) ──
    "queue_dropped_reason": {
        "en": "{n} failed attempts in a row",
        "pt": "{n} tentativas falhadas seguidas",
    },
    "queue_read_failed": {
        "en": "[build] reading the build queue failed",
        "pt": "[build] leitura da fila de construção falhou",
    },
    "smart_sleep_step_failed": {
        "en": "[{subsystem}] smart_sleep step failed",
        "pt": "[{subsystem}] passo do smart_sleep falhou",
    },
    "smart_sleep_due_check_failed": {
        "en": "[{subsystem}] pending-work check failed",
        "pt": "[{subsystem}] verificação de trabalho pendente falhou",
    },
    "force_military_done": {
        "en": "[force] military update done (requested by the UI)",
        "pt": "[força] actualização militar concluída (pedido pela UI)",
    },
    "force_military_failed": {
        "en": "military refresh failed",
        "pt": "military refresh falhou",
    },
    "force_costs_done": {
        "en": "[force] building costs updated (requested by the UI)",
        "pt": "[força] custos de edifícios actualizados (pedido pela UI)",
    },
    "force_costs_failed": {
        "en": "costs refresh failed",
        "pt": "costs refresh falhou",
    },
    "force_wine_buy_done": {
        "en": "[force] wine-buy preview generated (requested by the UI)",
        "pt": "[força] preview de compra de vinho gerado (pedido pela UI)",
    },
    "force_wine_buy_failed": {
        "en": "wine-buy preview failed",
        "pt": "wine-buy preview falhou",
    },
    "force_spy_build_done": {
        "en": "[force] spy-training preview generated (requested by the UI)",
        "pt": "[força] preview do treino de espiões gerado (pedido pela UI)",
    },
    "force_spy_build_failed": {
        "en": "spy-build preview failed",
        "pt": "spy-build preview falhou",
    },
    "force_import_reports_failed": {
        "en": "import_existing_reports failed",
        "pt": "import_existing_reports falhou",
    },
    "force_recall_unused_failed": {
        "en": "mass recall failed",
        "pt": "recall em massa falhou",
    },
    "queue_item_dropped": {
        "en": "      -> [warning] {n} consecutive failed attempts for {building}. Removing from the queue.",
        "pt": "      -> [aviso] {n} tentativas falhadas consecutivas para {building}. A remover da fila.",
    },
    # ── scheduled transports (transport_manager) ──
    "transport_dropped_reason": {
        "en": "failed {n} times: {error}",
        "pt": "falhou {n} vezes: {error}",
    },
    "transport_queue_read_failed": {
        "en": "[transport] reading the queue failed",
        "pt": "[transport] leitura da fila falhou",
    },
    "transport_paused": {
        "en": "[pause] paused — transport queue skipped",
        "pt": "[pause] em pausa — fila de transportes ignorada",
    },
    "transport_db_unavailable": {
        "en": "[transport] db_manager unavailable",
        "pt": "[transport] db_manager indisponível",
    },
    "transport_sending": {
        "en": "[transport] sending {origin} → {dest}: {resources} ({ships} {kind})",
        "pt": "[transport] a enviar {origin} → {dest}: {resources} ({ships} {kind})",
    },
    "transport_kind_freighters": {
        "en": "freighters",
        "pt": "cargueiros",
    },
    "transport_kind_ships": {
        "en": "ships",
        "pt": "navios",
    },
    "transport_sent": {
        "en": "[transport] transport sent → {dest}",
        "pt": "[transport] transporte enviado → {dest}",
    },
    "transport_dropped": {
        "en": "[transport] failed {n} times ({error}) → removed from the queue",
        "pt": "[transport] falhou {n} vezes ({error}) → removido da fila",
    },
    "transport_retry": {
        "en": "[transport] failed ({error}) — attempt {n}/3, next in {mins} min",
        "pt": "[transport] falhou ({error}) — tentativa {n}/3, nova em {mins} min",
    },
    "transport_failure_record_failed": {
        "en": "[transport] could not record the failure: {error}",
        "pt": "[transport] não foi possível registar a falha: {error}",
    },
    # ── consolidation (transport_manager) ──
    "consolidate_dest_not_found": {
        "en": "[consolidate] destination city {city_id} not found",
        "pt": "[consolidate] cidade destino {city_id} não encontrada",
    },
    "consolidate_dest_no_island": {
        "en": "[consolidate] destination {city} has no islandId — waiting for the empire cycle",
        "pt": "[consolidate] destino {city} sem islandId — aguarda ciclo do império",
    },
    "consolidate_ships_unavailable": {
        "en": "[consolidate] could not get ships — skipping",
        "pt": "[consolidate] não foi possível obter navios — a saltar",
    },
    "consolidate_refused": {
        "en": "[consolidate] shipment from {city} ({kind}) refused by the server",
        "pt": "[consolidate] envio de {city} ({kind}) recusado pelo servidor",
    },
    "consolidate_sent": {
        "en": "[consolidate] {src} → {dest}: {resources} ({ships} {kind})",
        "pt": "[consolidate] {src} → {dest}: {resources} ({ships} {kind})",
    },
    "consolidate_nothing_sent": {
        "en": "[consolidate] there was surplus but nothing left (no ships?) — retrying in {mins} min",
        "pt": "[consolidate] havia excedente mas nada saiu (sem navios?) — nova tentativa em {mins} min",
    },
    "consolidate_round_done": {
        "en": "[consolidate] round done → {dest}: {summary}",
        "pt": "[consolidate] ronda concluída → {dest}: {summary}",
    },
    # ── wine balancer (transport_manager) ──
    "wine_ships_unavailable": {
        "en": "[wine] could not get ships — skipping",
        "pt": "[wine] não foi possível obter navios — a saltar",
    },
    "wine_sent": {
        "en": "[wine] {src} → {dest}: {amount} wine ({ships} ships, runway {hours}h)",
        "pt": "[wine] {src} → {dest}: {amount} vinho ({ships} navios, runway {hours}h)",
    },
    "wine_refused": {
        "en": "[wine] shipment {src} → {dest} refused",
        "pt": "[wine] envio de {src} → {dest} recusado",
    },
    # ── wine buyer (transport_manager) ──
    "wine_buy_blocked_gold_floor": {
        "en": "gold at the floor",
        "pt": "ouro no piso",
    },
    "wine_buy_blocked_gold_detail": {
        "en": "{gold} gold, floor {floor}",
        "pt": "{gold} ouro, piso {floor}",
    },
    "wine_buy_blocked_no_ships": {
        "en": "no free ships",
        "pt": "sem navios livres",
    },
    "wine_buy_blocked_kept_for_farm": {
        "en": "kept for the farm",
        "pt": "reservados para o farm",
    },
    "wine_buy_status_write_failed": {
        "en": "[wine-buy] failed to write status",
        "pt": "[wine-buy] falha a escrever status",
    },
    "wine_buy_no_market": {
        "en": "[wine-buy] no city with a trading post — skipping",
        "pt": "[wine-buy] nenhuma cidade com entreposto — a saltar",
    },
    "wine_buy_gold_floor": {
        "en": "[wine-buy] gold ({gold}) at/below the floor ({floor}) — skipping",
        "pt": "[wine-buy] ouro ({gold}) no/abaixo do piso ({floor}) — a saltar",
    },
    "wine_buy_ships_unavailable": {
        "en": "[wine-buy] could not get ships — skipping",
        "pt": "[wine-buy] não foi possível obter navios — a saltar",
    },
    "wine_buy_critical": {
        "en": "[wine-buy] critical wine shortage — also using the ships reserved for the farm",
        "pt": "[wine-buy] ruptura crítica de vinho — a usar também os navios reservados ao farm",
    },
    "wine_buy_no_free_ships": {
        "en": "[wine-buy] no free ships (reserved for the farm) — skipping",
        "pt": "[wine-buy] sem navios livres (reservados p/ farm) — a saltar",
    },
    "wine_buy_offers_failed": {
        "en": "[wine-buy] failed to get offers in {city}",
        "pt": "[wine-buy] falha a obter ofertas em {city}",
    },
    "wine_buy_dry": {
        "en": "[wine-buy][dry] would buy {amount} wine @{price} from {seller} ({seller_city}) → {city} ({cost} gold)",
        "pt": "[wine-buy][dry] compraria {amount} vinho @{price} a {seller} ({seller_city}) → {city} ({cost} ouro)",
    },
    "wine_buy_refused": {
        "en": "[wine-buy] purchase refused/error",
        "pt": "[wine-buy] compra recusada/erro",
    },
    "wine_buy_unconfirmed": {
        "en": "[wine-buy] purchase NOT confirmed: {amount} wine @{price} from {seller} ({seller_city}) — {reason}",
        "pt": "[wine-buy] compra NÃO confirmada: {amount} vinho @{price} a {seller} ({seller_city}) — {reason}",
    },
    "wine_buy_no_action_points": {
        "en": "[wine-buy] {city} has no action points left — skipping its other offers",
        "pt": "[wine-buy] {city} sem pontos de acção — as outras ofertas ficam para a próxima passagem",
    },
    "wine_buy_bought": {
        "en": "[wine-buy] bought {amount} wine @{price} from {seller} ({seller_city}) → {city} ({cost} gold)",
        "pt": "[wine-buy] comprei {amount} vinho @{price} a {seller} ({seller_city}) → {city} ({cost} ouro)",
    },
    # Status notes shown on the wine buyer card (wine_buy_status.json "note").
    "wine_buy_note_no_deficit": {
        "en": "no deficit — nothing to buy",
        "pt": "sem défice — nada a comprar",
    },
    "wine_buy_note_no_market": {
        "en": "no trading post",
        "pt": "sem entreposto comercial",
    },
    "wine_buy_note_dry": {
        "en": "plan (dry-run)",
        "pt": "plano (dry-run)",
    },
    "wine_buy_note_done": {
        "en": "purchase done",
        "pt": "compra executada",
    },
    "wine_buy_note_no_offers": {
        "en": "no offers within the price cap",
        "pt": "sem ofertas dentro do tecto de preço",
    },
    "wine_buy_note_nothing": {
        "en": "nothing bought",
        "pt": "nada comprado",
    },
    "wine_buy_note_unconfirmed": {
        "en": "{note} ({n} purchase(s) not confirmed by the game)",
        "pt": "{note} ({n} compra(s) não confirmada(s) pelo jogo)",
    },
    "wine_buy_summary": {
        "en": "[wine-buy] {label}: {amount} wine for {gold} gold (deficit {deficit}, average price {avg})",
        "pt": "[wine-buy] {label}: {amount} vinho por {gold} ouro (défice {deficit}, preço médio {avg})",
    },
    "wine_buy_label_dry": {
        "en": "dry-run",
        "pt": "dry-run",
    },
    "wine_buy_label_bought": {
        "en": "bought",
        "pt": "comprado",
    },
    # ── database (db_manager) ──
    "db_marks_migrated": {
        "en": "[db] player_marks.json merged into the database ({added} new marks, {updated} updated) and retired",
        "pt": "[db] player_marks.json fundido na base de dados ({added} marcas novas, {updated} actualizadas) e retirado",
    },
    # ── attacks: queue, senders and coupled waves (attack_manager) ──
    "attack_dropped_reason": {
        "en": "held back {n} times for lack of ships",
        "pt": "adiado {n} vezes por falta de navios",
    },
    "attack_queue_read_failed": {
        "en": "[attack] reading the queue failed",
        "pt": "[attack] leitura da fila falhou",
    },
    "attack_form_fetch_failed": {
        "en": "[attack] fetch form view={view} failed: {error}",
        "pt": "[attack] fetch form view={view} falhou: {error}",
    },
    "attack_plunder_form": {
        "en": "[attack] plunder form: {n} unit type(s), function={function}",
        "pt": "[attack] plunder form: {n} tipo(s) de unidade, function={function}",
    },
    "attack_plunder_form_failed": {
        "en": "[attack] _fetch_plunder_form failed: {error}",
        "pt": "[attack] _fetch_plunder_form falhou: {error}",
    },
    "attack_deployment_form": {
        "en": "[attack] deployment form: {n} unit type(s) with upkeep",
        "pt": "[attack] deployment form: {n} tipo(s) de unidade com upkeep",
    },
    "attack_deployment_form_failed": {
        "en": "[attack] failed to get the deployment form — continuing without upkeep",
        "pt": "[attack] falha ao obter deployment form — a continuar sem upkeep",
    },
    "attack_refused": {
        "en": "[attack] {function} refused types={types} — {feedback}",
        "pt": "[attack] {function} recusado types={types} — {feedback}",
    },
    "attack_no_feedback": {
        "en": "[attack] {function} without provideFeedback — raw: {raw}",
        "pt": "[attack] {function} sem provideFeedback — raw: {raw}",
    },
    "attack_log_write_failed": {
        "en": "[attack] writing to attack_log failed",
        "pt": "[attack] registo no attack_log falhou",
    },
    "attack_transporters_capped_reserve": {
        "en": "[attack] transporters capped at {capped} (requested {requested}, free {free}, reserved {reserved})",
        "pt": "[attack] transporters limitados a {capped} (pedidos {requested}, livres {free}, reservados {reserved})",
    },
    "attack_transporters_capped": {
        "en": "[attack] transporters capped at {capped} (requested {requested}, free {free})",
        "pt": "[attack] transporters limitados a {capped} (pedidos {requested}, livres {free})",
    },
    "attack_plunder_deferred_reserved": {
        "en": "[attack] plunder deferred — ships reserved (wine, or a wave whose blockade already left)",
        "pt": "[attack] pilhagem adiada — navios reservados (vinho ou vaga com bloqueio já a caminho)",
    },
    "attack_plunder_deferred_no_ships": {
        "en": "[attack] plunder deferred — 0 free ships (returning)",
        "pt": "[attack] pilhagem adiada — 0 navios livres (a regressar)",
    },
    "attack_plunder_deferred_min": {
        "en": "[attack] plunder deferred — {free} free ships, the wave needs at least {min} (requested {requested})",
        "pt": "[attack] pilhagem adiada — {free} navios livres, a vaga precisa de pelo menos {min} (pedidos {requested})",
    },
    "attack_army_sending": {
        "en": "[attack] {function} {origin} → {target}: {units} unit(s), transporter={transporters}",
        "pt": "[attack] {function} {origin} → {target}: {units} unidade(s), transporter={transporters}",
    },
    "attack_blockade_form_failed": {
        "en": "[attack] _fetch_blockade_form({view}) failed: {error}",
        "pt": "[attack] _fetch_blockade_form({view}) falhou: {error}",
    },
    "attack_blockade_form": {
        "en": "[attack] blockade form (view={view}): {n} unit type(s), function={function} — form ids: {ids}",
        "pt": "[attack] blockade form (view={view}): {n} tipo(s) de unidade, function={function} — ids do formulário: {ids}",
    },
    "attack_blockade_form_unexpected": {
        "en": "[attack] blockade form (view={view}) without the expected fields — inputs: {inputs}",
        "pt": "[attack] blockade form (view={view}) sem campos esperados — inputs: {inputs}",
    },
    "attack_fleet_sending": {
        "en": "[attack] {function} {origin} → {target}: {units} naval unit(s) | requested={requested} | form={form} | requested MISSING from the form={missing}",
        "pt": "[attack] {function} {origin} → {target}: {units} unidade(s) naval(is) | pedidos={requested} | form={form} | pedidos AUSENTES do form={missing}",
    },
    "attack_none": {
        "en": "none",
        "pt": "nenhum",
    },
    "attack_blockade_ids_missing": {
        "en": "[attack] blockade: ship id(s) {missing} not in the form — the server will ignore them (likely a view↔mission id mismatch)",
        "pt": "[attack] bloqueio: ship id(s) {missing} não existem no formulário — serão ignorados pelo servidor (prov. mismatch de id vista↔missão)",
    },
    "attack_deploy_no_match": {
        "en": "[attack] deploy: no requested unit matches the form — form ids={form}, requested={requested}",
        "pt": "[attack] deploy: nenhuma unidade pedida bate com o formulário — form ids={form}, pedidos={requested}",
    },
    "attack_deploy_sending": {
        "en": "[attack] {function} {origin} → {target}: {units} unit(s)",
        "pt": "[attack] {function} {origin} → {target}: {units} unidade(s)",
    },
    "attack_stationing": {
        "en": "[attack] stationing {mission} → own city {city}",
        "pt": "[attack] a estacionar {mission} → cidade própria {city}",
    },
    "attack_dispatching_army": {
        "en": "[attack] dispatching army → {city} ({player})",
        "pt": "[attack] a despachar army → {city} ({player})",
    },
    "attack_dispatching_fleet": {
        "en": "[attack] dispatching fleet → {city} ({player})",
        "pt": "[attack] a despachar fleet → {city} ({player})",
    },
    "attack_blockade_ships_unknown": {
        "en": "[attack] {city}: free ships unknown — the blockade goes ahead without confirming the army wave's ships",
        "pt": "[attack] {city}: navios livres desconhecidos — o bloqueio segue sem confirmar os navios da vaga de tropas",
    },
    "attack_blockade_held": {
        "en": "[attack] {city}: blockade held — the troops need {needed} trade ships and only {usable} are usable ({free} free, {reserved} reserved); both waves wait together",
        "pt": "[attack] {city}: bloqueio retido — as tropas precisam de {needed} navios de comércio e só há {usable} utilizáveis ({free} livres, {reserved} reservados); as duas vagas esperam juntas",
    },
    "attack_blockade_wasted": {
        "en": "[attack] {city} ({player}): blockade WASTED — the troops were deferred {n} times without trade ships and left the queue",
        "pt": "[attack] {city} ({player}): bloqueio DESPERDIÇADO — as tropas foram adiadas {n} vezes sem navios de comércio e saíram da fila",
    },
    "attack_orphan_wave_cancelled": {
        "en": "[attack] {player} ({city}): this wave's blockade never left — troops CANCELLED (they don't go without a blockade)",
        "pt": "[attack] {player} ({city}): o bloqueio desta vaga nunca saiu — tropas CANCELADAS (não seguem sem bloqueio)",
    },
    "attack_release_farm_target_failed": {
        "en": "[attack] releasing the farm target after cancelling the wave failed",
        "pt": "[attack] libertar o alvo do farm após cancelar a vaga falhou",
    },
    "attack_troops_released": {
        "en": "[attack] blockade on its way to {city} — troops released, leaving in {mins}min",
        "pt": "[attack] bloqueio a caminho de {city} — tropas libertadas, saem em {mins}min",
    },
    "attack_retime_failed": {
        "en": "[attack] re-timing the enemy fleet's return failed",
        "pt": "[attack] re-temporizar o regresso da frota inimiga falhou",
    },
    "attack_farm_target_vacation": {
        "en": "[farm] {city}: player on vacation — target skipped for 24h, queue moves on",
        "pt": "[farm] {city}: jogador de férias — alvo saltado 24h, fila avança",
    },
    "attack_paused": {
        "en": "[pause] paused — attack queue skipped",
        "pt": "[pause] em pausa — fila de ataques ignorada",
    },
    "attack_db_unavailable": {
        "en": "[attack] db_manager unavailable — queue not processed",
        "pt": "[attack] db_manager indisponível — fila não processada",
    },
    "attack_wait_before_next": {
        "en": "[attack] waiting {secs}s before the next attack",
        "pt": "[attack] aguardar {secs}s antes do próximo ataque",
    },
    "attack_deferred_dropped": {
        "en": "[attack] {player} deferred {n} times (no ships) — removed from the queue",
        "pt": "[attack] {player} adiado {n} vezes (sem navios) — removido da fila",
    },
    "attack_deferred_retry": {
        "en": "[attack] {player} deferred (no ships) — retrying in {mins} min",
        "pt": "[attack] {player} adiado (sem navios) — nova tentativa em {mins} min",
    },
    "attack_dispatched": {
        "en": "⚔️ [attack] attack dispatched → {player} ({city})",
        "pt": "⚔️ [attack] ataque despachado → {player} ({city})",
    },
    "attack_target_vacation": {
        "en": "[attack] {player} is on vacation — the game refuses attacks; item removed without retries",
        "pt": "[attack] {player} está de férias — o jogo recusa ataques; item removido sem novas tentativas",
    },
    "attack_dispatch_dropped": {
        "en": "[attack] dispatch failed {n} times for {player} — removed from the queue",
        "pt": "[attack] dispatch falhou {n} vezes para {player} — removido da fila",
    },
    "attack_dispatch_retry": {
        "en": "[attack] dispatch failed for {player} (attempt {n}/3) — retrying in {mins} min",
        "pt": "[attack] dispatch falhou para {player} (tentativa {n}/3) — nova tentativa em {mins} min",
    },
    # ── farm (farm_manager) ──
    "farm_player_active": {
        "en": "[farm] {city}: player is no longer inactive — target paused until a world scan sees the player inactive again",
        "pt": "[farm] {city}: jogador já não está inactivo — alvo pausado até o world scan o ver de novo inactivo",
    },
    "farm_player_inactive_again": {
        "en": "[farm] {city}: the world scan sees the player inactive again — target back on (full scout first)",
        "pt": "[farm] {city}: o world scan vê o jogador de novo inactivo — alvo reactivado (varrimento completo primeiro)",
    },
    "farm_player_active_write_failed": {
        "en": "[farm] could not write farm_player_active.json",
        "pt": "[farm] não foi possível gravar o farm_player_active.json",
    },
    "farm_player_vacation": {
        "en": "[farm] {city}: player in vacation mode — the game refuses attacks; target skipped for 24h",
        "pt": "[farm] {city}: jogador em modo de férias — o jogo recusa ataques; alvo saltado por 24h",
    },
    "farm_port_blocked": {
        "en": "[farm] {city}: port blocked by {blocker} — troops would bounce; target skipped for {hours}h",
        "pt": "[farm] {city}: porto bloqueado por {blocker} — tropas fariam ricochete; alvo saltado por {hours}h",
    },
    "farm_dead_target_removed": {
        "en": "[farm] {city}: account missing from the world scan for >{days}d — dead target removed",
        "pt": "[farm] {city}: conta ausente do world scan há >{days}d — alvo morto removido",
    },
    "farm_ship_reserve": {
        "en": "[{label}] {reserved} trade ships reserved for the farm — {usable} free for logistics",
        "pt": "[{label}] {reserved} navios de comércio reservados p/ o farm — {usable} livres p/ logística",
    },
    "farm_parallel_held": {
        "en": "[farm] {city}: only {free} free ships (< {floor}) — attack scheduled for the return (~{mins}min)",
        "pt": "[farm] {city}: só {free} navios livres (< {floor}) — ataque agendado para o regresso (~{mins}min)",
    },
    "farm_targets_read_failed": {
        "en": "[farm] reading targets failed",
        "pt": "[farm] leitura de alvos falhou",
    },
    "farm_cleanup_read_failed": {
        "en": "[farm] reading targets for cleanup failed",
        "pt": "[farm] leitura de alvos para limpeza falhou",
    },
    "farm_port_blocked_write_failed": {
        "en": "[farm] could not save farm_port_blocked.json",
        "pt": "[farm] não consegui gravar farm_port_blocked.json",
    },
    "farm_loot_capped": {
        "en": "[farm] {city}: estimated loot {loot} > per-raid cap {cap} — ships sized to the cap",
        "pt": "[farm] {city}: saque estimado {loot} > tecto por vaga {cap} — navios dimensionados ao tecto",
    },
    "farm_raid_held_ships": {
        "en": "[farm] {city}: the wave needs {needed} ships and only {free} are free (minimum {min}) — raid deferred until the fleet returns",
        "pt": "[farm] {city}: a vaga pede {needed} navios e só há {free} livres (mínimo {min}) — raide adiado até a frota regressar",
    },
    "farm_raid_blockade_and_troops": {
        "en": "[farm] {city}: blockade+troops from {origin} (loot ~{loot}, {ships} ships) — fleet arrives in {fleet_mins}min, troops {lead_mins}min later; enemy back ~{enemy_hours}h later",
        "pt": "[farm] {city}: bloqueio+tropas de {origin} (saque ~{loot}, {ships} navios) — frota chega em {fleet_mins}min, tropas {lead_mins}min depois; inimigo volta ~{enemy_hours}h depois",
    },
    "farm_island_fetch_failed": {
        "en": "[farm] {city}: island fetch to confirm inactivity failed — trying the cached world scan",
        "pt": "[farm] {city}: fetch da ilha para confirmar inactividade falhou — a tentar o world scan em cache",
    },
    "farm_raid_held_troops": {
        "en": "[farm] {city}: {origin} only has {fielded} troops (< {pct}% of the configured load, {wanted}) — raid deferred until the troops return",
        "pt": "[farm] {city}: {origin} só tem {fielded} tropas (< {pct}% da carga configurada, {wanted}) — raide adiado até as tropas regressarem",
    },
    "farm_raid_held_no_blockade_fleet": {
        "en": "[farm] {city}: {origin} has no combat fleet for the blockade — raid deferred",
        "pt": "[farm] {city}: {origin} sem frota de combate para o bloqueio — raide adiado",
    },
    "farm_travel_times_failed": {
        "en": "[farm] {city}: reading the real travel times failed — using the estimate",
        "pt": "[farm] {city}: leitura de tempos reais falhou — a usar estimativa",
    },
    "farm_raid_troops_only": {
        "en": "[farm] {city}: troops only from {origin} (port clear — enemy fleet dispersed until ~{dispersed_mins}min) (loot ~{loot}, {ships} ships)",
        "pt": "[farm] {city}: só tropas de {origin} (porto limpo — frota inimiga dispersa até ~{dispersed_mins}min) (saque ~{loot}, {ships} navios)",
    },
    "farm_raid_scheduled": {
        "en": "⚔️ [farm] {city}: attack scheduled from {origin} (loot ~{loot}, {ships} ships)",
        "pt": "⚔️ [farm] {city}: ataque agendado de {origin} (saque ~{loot}, {ships} navios)",
    },
    "farm_respy_garrison_only": {
        "en": "[farm] {city}: estimated warehouse {est} (inactive, no production) — re-scouting the garrison only",
        "pt": "[farm] {city}: armazém estimado {est} (inactivo, sem produção) — re-espionagem só da guarnição",
    },
    "farm_no_spy_city": {
        "en": "[farm] {city}: no city with spies — retrying in 1h",
        "pt": "[farm] {city}: sem cidade com espiões — nova tentativa em 1h",
    },
    "farm_respy_stationed": {
        "en": "[farm] {city}: re-running on the spies already stationed{tag}",
        "pt": "[farm] {city}: re-execução nos espiões já estacionados{tag}",
    },
    "farm_respy_sent": {
        "en": "[farm] {city}: re-scout sent ({spies} spy(ies)){tag}",
        "pt": "[farm] {city}: re-espionagem enviada ({spies} espião(s)){tag}",
    },
    "farm_target_drained": {
        "en": "[farm] {city}: loot {loot} < {min_loot} — drained, target disabled",
        "pt": "[farm] {city}: saque {loot} < {min_loot} — drenado, alvo desactivado",
    },
    "farm_too_many_warships": {
        "en": "[farm] {city}: {ships} warships > maximum {max} — target skipped + alert",
        "pt": "[farm] {city}: {ships} navios de combate > máximo {max} — alvo saltado + alerta",
    },
    "farm_became_fleet_target": {
        "en": "[farm] {city}: ships in port ({ships}) — becomes a fleet target (full sweep before each attack)",
        "pt": "[farm] {city}: navios no porto ({ships}) — passa a alvo de frota (varrimento completo antes de cada ataque)",
    },
    "farm_report_ready_no_ships": {
        "en": "[farm] {city}: report ready but 0 ships — attack scheduled for the return (~{mins}min)",
        "pt": "[farm] {city}: relatório pronto mas 0 navios — ataque agendado para o regresso (~{mins}min)",
    },
    "farm_report_ready_no_units": {
        "en": "[farm] {city}: report ready but no free troops/ships — retrying in ~{mins}min",
        "pt": "[farm] {city}: relatório pronto mas sem tropas/navios livres — nova tentativa ~{mins}min",
    },
    "farm_troops_returned": {
        "en": "[farm] {city}: troops returned — next round in {mins}min ({action})",
        "pt": "[farm] {city}: tropas regressaram — próxima ronda em {mins}min ({action})",
    },
    "farm_raid_held_blockade_ships": {
        "en": "[farm] {city}: {origin} only has {fielded} of the {wanted} ships of the configured blockade fleet — raid deferred until they return",
        "pt": "[farm] {city}: {origin} só tem {fielded} dos {wanted} navios da frota de bloqueio configurada — raide adiado até regressarem",
    },
    "farm_inactivity_unconfirmed": {
        "en": "[farm] {city}: inactivity not confirmed live — re-scouting before attacking",
        "pt": "[farm] {city}: inactividade não confirmada em tempo real — a re-espiar antes de atacar",
    },
    "farm_no_units_retry": {
        "en": "[farm] {city}: no free troops/ships at the origin — retrying in ~{mins}min",
        "pt": "[farm] {city}: sem tropas/navios livres na origem — nova tentativa ~{mins}min",
    },
    "farm_drained_respy": {
        "en": "[farm] {city}: {why} < {min_loot} (drained) — re-scouting instead of attacking the last wave for crumbs",
        "pt": "[farm] {city}: {why} < {min_loot} (drenado) — a re-espiar em vez de atacar a última vaga por migalhas",
    },
    "farm_manual_scout_used": {
        "en": "[farm] {city}: full manual scout {mins}min ago (warehouse+garrison+movements) — evaluating without re-scouting",
        "pt": "[farm] {city}: scout manual completo há {mins}min (armazém+guarnição+movimentos) — a avaliar sem re-espiar",
    },
    "farm_warehouse_report_round_skipped": {
        "en": "[farm] {city}: warehouse report unusable {tries}x — round skipped ({rounds} in a row, {hours}h; the target is NOT treated as drained)",
        "pt": "[farm] {city}: relatório de armazém inutilizável {tries}x — ronda saltada ({rounds}ª seguida, {hours}h; o alvo NÃO é dado como drenado)",
    },
    "farm_warehouse_report_invalid": {
        "en": "[farm] {city}: warehouse report without valid data ({tries}/{max}) — new scout in {mins}min",
        "pt": "[farm] {city}: relatório de armazém sem dados válidos ({tries}/{max}) — nova espionagem em {mins}min",
    },
    "farm_flee_time_adjusted": {
        "en": "[farm] {city}: enemy fleet came back {delta:+d}min vs forecast — flee time adjusted {old}min → {new}min",
        "pt": "[farm] {city}: frota inimiga voltou {delta:+d}min face ao previsto — tempo de fuga ajustado {old}min → {new}min",
    },
    "farm_reclassified_fleet_target": {
        "en": "[farm] {city}: movements show the enemy fleet returning — reclassified as a fleet target (no direct attack)",
        "pt": "[farm] {city}: movimentos revelam frota inimiga a regressar — reclassificado como alvo de frota (sem ataque directo)",
    },
    "farm_sweep_round_skipped": {
        "en": "[farm] {city}: incomplete sweep {tries}x ({why}) — round skipped ({rounds} in a row, {hours}h), not risking troops against an unconfirmed fleet",
        "pt": "[farm] {city}: varrimento incompleto {tries}x ({why}) — ronda saltada ({rounds}ª seguida, {hours}h), não arrisco tropas contra frota não confirmada",
    },
    "farm_sweep_incomplete": {
        "en": "[farm] {city}: incomplete sweep ({why}) — re-scouting in {mins}min before attacking",
        "pt": "[farm] {city}: varrimento incompleto ({why}) — re-espionagem em {mins}min antes de atacar",
    },
    "farm_wave_still_queued": {
        "en": "[farm] {city}: the wave is still in the attack queue (did not leave) — return re-estimated to ~{mins}min",
        "pt": "[farm] {city}: a vaga ainda está na fila de ataques (não saiu) — regresso reestimado para ~{mins}min",
    },
    "farm_troops_already_home": {
        "en": "[farm] {city}: troops already home (no movement in progress) — the return estimate was too long, unblocking the queue",
        "pt": "[farm] {city}: tropas já em casa (sem movimento em curso) — estimativa de regresso era longa demais, a desbloquear a fila",
    },
    "farm_early_respy": {
        "en": "[farm] {city}: early re-scout while the troops return ({spy}{scope})",
        "pt": "[farm] {city}: re-espionagem antecipada enquanto as tropas regressam ({spy}{scope})",
    },
    "farm_early_respy_no_spies": {
        "en": "[farm] {city}: no spies for the early re-scout — left for after the return",
        "pt": "[farm] {city}: sem espiões para a re-espionagem antecipada — fica para depois do regresso",
    },
    "farm_empty_return": {
        "en": "[farm] {city}: the plunder came back EMPTY (naval bounce or empty warehouse) — target treated as a fleet target; full re-scout in {mins}min",
        "pt": "[farm] {city}: a pilhagem regressou VAZIA (ricochete naval ou armazém vazio) — alvo tratado como de frota; re-espionagem completa em {mins}min",
    },
    "farm_attack_never_left": {
        "en": "[farm] {city}: the attack never left (deferred/removed from the attack queue) — not a bounce; retrying in {mins}min",
        "pt": "[farm] {city}: o ataque nunca saiu (adiado/removido da fila de ataques) — não é ricochete; nova tentativa em {mins}min",
    },
    "farm_return_not_observed": {
        "en": "[farm] {city}: return not observed (no loot record and no empty-return record) — full sweep before the next attack, without marking the target as a fleet target; in {mins}min",
        "pt": "[farm] {city}: regresso não observado (sem registo de saque nem de regresso vazio) — varrimento completo antes do próximo ataque, sem marcar o alvo como de frota; em {mins}min",
    },
    "farm_evaluating_early_report": {
        "en": "[farm] {city}: troops home — evaluating the early report",
        "pt": "[farm] {city}: tropas em casa — a avaliar o relatório antecipado",
    },
    "loop_next_wave": {
        "en": "[loop] {city}: next wave in {secs}s ({action})",
        "pt": "[loop] {city}: próxima vaga em {secs}s ({action})",
    },
    "farm_direct_attack": {
        "en": "⚔️ [farm] {city}: direct attack (~{est} estimated, no re-scout)",
        "pt": "⚔️ [farm] {city}: ataque directo (~{est} estimado, sem re-espionagem)",
    },
    "farm_stale_respy": {
        "en": "[farm] {city}: last scout {mins}min ago (> freshness) — re-scouting before the next direct attack",
        "pt": "[farm] {city}: último scout há {mins}min (> frescura) — a re-espiar antes do próximo ataque directo",
    },
    "farm_scout_round_skipped": {
        "en": "[farm] {city}: scouting failed {fails}x in a row ({reason}) — round skipped ({rounds} in a row), retrying in {hours}h with fresh spies",
        "pt": "[farm] {city}: espionagem falhou {fails}x seguidas ({reason}) — ronda saltada ({rounds}ª seguida), nova tentativa em {hours}h com espiões novos",
    },
    "farm_spy_never_left": {
        "en": "[farm] {city}: spy never left — new scout in {mins}min",
        "pt": "[farm] {city}: espião não chegou a partir — nova espionagem em {mins}min",
    },
    "farm_fleet_target_demoted": {
        "en": "[farm] {city}: {streak} full sweeps in a row with a clear port — no longer a fleet target (back to direct attacks)",
        "pt": "[farm] {city}: {streak} varrimentos completos seguidos com o porto limpo — deixa de ser alvo de frota (volta ao ataque directo)",
    },
    "farm_empty_returns_paused": {
        "en": "[farm] {city}: {empties} EMPTY returns in a row despite clean sweeps — target PAUSED (the spies don't see what makes the troops come back; check the combat report in the game before re-enabling it)",
        "pt": "[farm] {city}: {empties} regressos VAZIOS seguidos apesar de varrimentos limpos — alvo PAUSADO (os espiões não vêem o que faz as tropas voltar; ver o relatório de combate no jogo antes de o reactivar)",
    },
    "farm_early_report_stale": {
        "en": "[farm] {city}: early report is stale (fleet may have returned / scout {mins}min old) — full re-scout before attacking",
        "pt": "[farm] {city}: relatório antecipado obsoleto (frota pode ter regressado / scout com {mins}min) — re-espionagem completa antes de atacar",
    },
    "loop_low_return": {
        "en": "[loop] {city}: return {loot} < {min_loot} ({low}/{strikes} to dry up)",
        "pt": "[loop] {city}: regresso {loot} < {min_loot} ({low}/{strikes} para secar)",
    },
    "farm_scout_failed_kept": {
        "en": "[farm] {city}: mission failed without losing agents ({fails}/{max}) — retrying in {mins}min",
        "pt": "[farm] {city}: missão falhou sem perder agentes ({fails}/{max}) — nova tentativa em {mins}min",
    },
    "farm_scout_failed": {
        "en": "[farm] {city}: spy failed ({fails}/{max}) — new scout in {mins}min",
        "pt": "[farm] {city}: espião falhou ({fails}/{max}) — nova espionagem em {mins}min",
    },
    "farm_spy_stuck": {
        "en": "[farm] {city}: spy stuck for >13h — releasing (backstop)",
        "pt": "[farm] {city}: espião preso há >13h — a libertar (backstop)",
    },
    "loop_target_dry": {
        "en": "[loop] {city}: {low} returns in a row < {min_loot} — target dry, loop ended",
        "pt": "[loop] {city}: {low} regressos seguidos < {min_loot} — alvo seco, loop terminado",
    },
    "farm_reason_kept_agents": {
        "en": "mission failed without losing agents",
        "pt": "missão falhada sem perder agentes",
    },
    "farm_reason_spies_rejected": {
        "en": "spies rejected / counter-espionage",
        "pt": "espiões rejeitados / contra-espionagem",
    },
    "farm_scope_warehouse_only": {
        "en": ", warehouse only",
        "pt": ", só armazém",
    },
    "farm_tag_warehouse_only": {
        "en": " (warehouse only)",
        "pt": " (só armazém)",
    },
    "farm_why_last_return": {
        "en": "last real return {loot}",
        "pt": "último regresso real {loot}",
    },
    "farm_why_estimated": {
        "en": "estimated warehouse {loot}",
        "pt": "armazém estimado {loot}",
    },
    "farm_why_garrison_rejected": {
        "en": "garrison rejected",
        "pt": "guarnição rejeitada",
    },
    "farm_why_movements_not_run": {
        "en": "movements not run",
        "pt": "movimentos não corridos",
    },
    "farm_why_movements_low_odds": {
        "en": "movement odds below the minimum",
        "pt": "hipóteses dos movimentos abaixo do mínimo",
    },
    # ── espionage: missions, dispatch, safehouses, reports (espionage_manager, part 1) ──
    "espionage_spy_counts_quiet": {
        "en": "[espionage] Spy counts are {age}min old and nothing uses them (no live mission, queue, farm raid or free slot) — next read in ~{next}min",
        "pt": "[espionage] Contagens dos espiões com {age}min e nada as usa (sem missões, filas, farm ou vagas livres) — próxima leitura daqui a ~{next}min",
    },
    "espionage_safehouses_summary": {
        "en": "[espionage] Safehouses: {deployed} spy(ies) deployed, {defense} in defence ({cities} cities)",
        "pt": "[espionage] Safehouses: {deployed} espião(ões) destacado(s), {defense} em defesa ({cities} cidades)",
    },
    "espionage_dispatched": {
        "en": "[espionage] {n} spy(ies) dispatched → {player} ({city})",
        "pt": "[espionage] {n} espião(s) despachado(s) → {player} ({city})",
    },
    "espionage_loadout_capped": {
        "en": "[espionage] {city}: {leg} with {agents} agent(s) instead of {wanted} — only {stationed} stationed",
        "pt": "[espionage] {city}: {leg} com {agents} agente(s) em vez de {wanted} — só {stationed} estacionado(s)",
    },
    "espionage_agents_lost_left": {
        "en": "[espionage] {city}: {lost} of {sent} agent(s) lost — {left} left",
        "pt": "[espionage] {city}: {lost} de {sent} agente(s) perdido(s) — ficam {left}",
    },
    "espionage_safehouse_counts": {
        "en": "[espionage] safehouse {city}: {defense} in defence, {deployed} deployed, {training} in training",
        "pt": "[espionage] safehouse {city}: {defense} em defesa, {deployed} destacado(s), {training} em treino",
    },
    "espionage_processing_disabled": {
        "en": "[espionage] spy processing disabled — ignoring the dispatch queue",
        "pt": "[espionage] processamento de espias desactivado — a ignorar dispatch queue",
    },
    "espionage_spy_already_active": {
        "en": "[espionage] spy already active for {player} ({city}) — dispatch skipped",
        "pt": "[espionage] espião já activo para {player} ({city}) — dispatch ignorado",
    },
    "espionage_dispatch_failed_saved": {
        "en": "[espionage] dispatch failed → saved as FAILED for {player}: {result}",
        "pt": "[espionage] dispatch falhou → guardado como FAILED para {player}: {result}",
    },
    "espionage_loadout": {
        "en": "[espionage] {city}: {leg} with {agents} agent(s){decoys} — success {success}%, risk {risk:.1f}% ({stationed} stationed)",
        "pt": "[espionage] {city}: {leg} com {agents} agente(s){decoys} — sucesso {success}%, risco {risk:.1f}% ({stationed} estacionado(s))",
    },
    "espionage_execute_no_feedback": {
        "en": "[espionage] executeMission type={mission} without feedback (re-render, mission did not run) — raw: {raw}",
        "pt": "[espionage] executeMission tipo={mission} sem feedback (re-render, missão não executou) — raw: {raw}",
    },
    "espionage_reports_tab_no_html": {
        "en": "[espionage] reports tab: no HTML in changeView",
        "pt": "[espionage] reports tab: sem HTML no changeView",
    },
    "espionage_reports_page_read": {
        "en": "[espionage] reports tab: page {page} read (baseline id {baseline} not reached yet)",
        "pt": "[espionage] aba de relatórios: página {page} lida (id-base {baseline} ainda não alcançado)",
    },
    "espionage_auto_ignore": {
        "en": "[espionage] auto-ignore {player} ({city_id}) — {note} [strike {strike}/{max}, {mode}]",
        "pt": "[espionage] auto-ignorar {player} ({city_id}) — {note} [strike {strike}/{max}, {mode}]",
    },
    "espionage_auto_mark_failed": {
        "en": "[espionage] _auto_mark_ignored failed",
        "pt": "[espionage] _auto_mark_ignored falhou",
    },
    "espionage_missions_read_failed": {
        "en": "[espionage] reading the missions failed",
        "pt": "[espionage] leitura das missões falhou",
    },
    "espionage_dispatch_queue_read_failed": {
        "en": "[espionage] reading the dispatch queue failed",
        "pt": "[espionage] leitura da fila de dispatch falhou",
    },
    "espionage_recall_queue_read_failed": {
        "en": "[espionage] reading the recall queue failed",
        "pt": "[espionage] leitura da fila de recall falhou",
    },
    "espionage_recall_enqueue_failed": {
        "en": "[espionage] queueing the recall failed",
        "pt": "[espionage] enfileirar recall falhou",
    },
    "espionage_own_cities_missing": {
        "en": "[espionage] own_cities.json not found — skipping fetch_spy_counts",
        "pt": "[espionage] own_cities.json não encontrado — a saltar fetch_spy_counts",
    },
    "espionage_no_safehouse": {
        "en": "[espionage] {city} has no espionage position — skipping",
        "pt": "[espionage] {city} sem posição de espionagem — a saltar",
    },
    "espionage_wait_before_safehouse": {
        "en": "[espionage] waiting {secs}s before checking the safehouse of {city}",
        "pt": "[espionage] aguardar {secs}s antes de consultar safehouse de {city}",
    },
    "espionage_wait_before_dispatch": {
        "en": "[espionage] waiting {secs}s before the next dispatch",
        "pt": "[espionage] aguardar {secs}s antes do próximo dispatch",
    },
    "espionage_dispatch_cancelled": {
        "en": "[espionage] {player} ({city}): {reason} — dispatch cancelled",
        "pt": "[espionage] {player} ({city}): {reason} — dispatch cancelado",
    },
    "espionage_dispatch_fewer_agents": {
        "en": "[espionage] {player} ({city}): {requested} agents requested, only {available} in the city — sending {sending}",
        "pt": "[espionage] {player} ({city}): pedidos {requested} agentes, só há {available} na cidade — a enviar com {sending}",
    },
    "espionage_precheck_failed": {
        "en": "[espionage] pre-check failed for {player}: {error}",
        "pt": "[espionage] pre-check falhou para {player}: {error}",
    },
    "espionage_spy_counts_invalidated": {
        "en": "[espionage] spy_counts invalidated for city {city_id} after type=11",
        "pt": "[espionage] spy_counts invalidados para cidade {city_id} após type=11",
    },
    "espionage_dispatch_failed": {
        "en": "[espionage] dispatch failed for {player} ({city}) — types={types} reason: {reason}",
        "pt": "[espionage] dispatch falhou para {player} ({city}) — types={types} motivo: {reason}",
    },
    "espionage_spy_missions_get_failed": {
        "en": "[espionage] GET spyMissions {origin}→{target} failed: {error}",
        "pt": "[espionage] GET spyMissions {origin}→{target} falhou: {error}",
    },
    "espionage_mission_params_unreadable": {
        "en": "[espionage] mission parameters unreadable",
        "pt": "[espionage] parâmetros da missão ilegíveis",
    },
    "espionage_execute_rejected": {
        "en": "[espionage] executeMission type={mission} rejected — types={types} reason: {reason}",
        "pt": "[espionage] executeMission tipo={mission} rejeitado — types={types} motivo: {reason}",
    },
    "espionage_agents_lost_report": {
        "en": "[espionage] {city}: {lost} of {sent} agent(s) lost — {subject}",
        "pt": "[espionage] {city}: {lost} de {sent} agente(s) perdido(s) — {subject}",
    },
    "espionage_reports_tab_get_failed": {
        "en": "[espionage] GET reports tab failed: {error}",
        "pt": "[espionage] GET reports tab falhou: {error}",
    },
    "espionage_old_agents_on_site": {
        "en": "[espionage] {city}: {n} old agent(s) on site, the new ones arrive in {mins}m",
        "pt": "[espionage] {city}: {n} agente(s) antigo(s) no local, os novos chegam em {mins}m",
    },
    "espionage_auto_ignore_not_saved": {
        "en": "[espionage] auto-ignore {player} ({city_id}) was not saved",
        "pt": "[espionage] auto-ignorar {player} ({city_id}) não ficou gravado",
    },
    "espionage_sync_manual_spy": {
        "en": "[espionage] sync: manual spy detected → {city} [{x}:{y}] state={state}",
        "pt": "[espionage] sync: espião manual detectado → {city} [{x}:{y}] estado={state}",
    },
    "espionage_dispatch_item_invalid": {
        "en": "[espionage] dispatch queue item invalid or failing — removed: {item!r}",
        "pt": "[espionage] item da fila de dispatch inválido ou a falhar — removido: {item!r}",
    },
    "espionage_inactivity_check_failed": {
        "en": "[espionage] inactivity check failed for {city} — continuing",
        "pt": "[espionage] confirmação de inactividade falhou para {city} — a continuar",
    },
    "espionage_arrival_eta": {
        "en": "[espionage] arrival at {city} in ~{mins}m → run in {total_mins}m total",
        "pt": "[espionage] chegada de {city} em ~{mins}m → executar em {total_mins}m total",
    },
    "espionage_countdown_not_found": {
        "en": "[espionage] countdown not found in the HTML — will use normal polling",
        "pt": "[espionage] countdown não encontrado na HTML — usará polling normal",
    },
    "espionage_post_dispatch_fetch_failed": {
        "en": "[espionage] post-dispatch fetch failed: {error}",
        "pt": "[espionage] fetch pós-dispatch falhou: {error}",
    },
    "espionage_execute_cheating": {
        "en": "[espionage] executeMission type={mission} ({agents} agent(s)) flagged as CHEATING by the game — the request will not be repeated: {feedback}",
        "pt": "[espionage] executeMission tipo={mission} ({agents} agente(s)) marcado como BATOTA pelo jogo — pedido não será repetido: {feedback}",
    },
    "espionage_spies_arrived": {
        "en": "[espionage] spies arrived at {city} (spy_id={spy_id}) — running in {mins}min",
        "pt": "[espionage] espiões chegaram a {city} (spy_id={spy_id}) — executar em {mins}min",
    },
    "espionage_dispatch_item_remove_failed": {
        "en": "[espionage] removing the dispatch queue item failed",
        "pt": "[espionage] remoção do item da fila de dispatch falhou",
    },
    "espionage_sync_countdown": {
        "en": "[espionage] sync: countdown for {city}: +{mins}m",
        "pt": "[espionage] sync: countdown para {city}: +{mins}m",
    },
    "espionage_ignore_permanent": {
        "en": "permanent",
        "pt": "permanente",
    },
    "espionage_ignore_reassess": {
        "en": "reassessed in {days}d",
        "pt": "reavalia em {days}d",
    },
    "espionage_decoys": {
        "en": " + {n} decoy(s)",
        "pt": " + {n} isca(s)",
    },
    # ── espionage: mission state machine, recalls, report import (espionage_manager, part 2) ──
    "espionage_view_not_loaded": {
        "en": "[espionage] {city}: espionage view did not load ({fails}/{max}) — retrying in {secs}s",
        "pt": "[espionage] {city}: vista da espionagem não carregou ({fails}/{max}) — nova tentativa em {secs}s",
    },
    "espionage_mass_recall_queued": {
        "en": "[espionage] mass recall: {queued} spy(ies) queued ({farm} kept for the farm, {busy} on a mission)",
        "pt": "[espionage] recall em massa: {queued} espião(s) enfileirado(s) ({farm} de farm mantidos, {busy} em missão)",
    },
    "espionage_import_wait": {
        "en": "[espionage] waiting {secs}s before fetching reports ({city})",
        "pt": "[espionage] aguardar {secs}s antes de buscar relatórios ({city})",
    },
    "espionage_import_reports_found": {
        "en": "[espionage] {n} report(s) found",
        "pt": "[espionage] {n} relatório(s) encontrado(s)",
    },
    "espionage_import_done": {
        "en": "[espionage] import_existing_reports: {imported} imported, {skipped} skipped (failed={failed}, no_coords={no_coords}, off_scan={no_scan}, no_cityId={no_city_id})",
        "pt": "[espionage] import_existing_reports: {imported} importado(s), {skipped} ignorado(s) (falhados={failed}, sem_coords={no_coords}, fora_scan={no_scan}, sem_cityId={no_city_id})",
    },
    "espionage_reuse_worse_odds": {
        "en": "[espionage] {city}: only {n} spy(ies) stationed (there were {before}) — worse odds than the {success}% of the last attempt, not reusing them",
        "pt": "[espionage] {city}: só {n} espião(ões) estacionado(s) (eram {before}) — hipóteses piores que os {success}% da última tentativa, não reutilizo",
    },
    "espionage_import_no_safehouse": {
        "en": "[espionage] import_existing_reports: no city with a safehouse",
        "pt": "[espionage] import_existing_reports: nenhuma cidade com safehouse",
    },
    "espionage_import_no_reports": {
        "en": "[espionage] import_existing_reports: no reports found",
        "pt": "[espionage] import_existing_reports: nenhum relatório encontrado",
    },
    "espionage_import_synthetic_removed": {
        "en": "[espionage] import: {n} synthetic mission(s) without intel removed",
        "pt": "[espionage] import: {n} missão(ões) sintética(s) sem intel removida(s)",
    },
    "espionage_warehouse_skipped": {
        "en": "[espionage] {city}: warehouse skipped (farm estimate) — garrison next",
        "pt": "[espionage] {city}: armazém dispensado (estimativa do farm) — guarnição a seguir",
    },
    "espionage_spy_vanished": {
        "en": "[espionage] {city}: spy vanished → FAILED",
        "pt": "[espionage] {city}: espião desapareceu → FAILED",
    },
    "espionage_waiting_for_agents": {
        "en": "[espionage] {city}: only {n} of {wanted} agent(s) on site, the rest arrive in {mins}m — waiting",
        "pt": "[espionage] {city}: só {n} de {wanted} agente(s) no local, resto chega em {mins}m — a aguardar",
    },
    "espionage_warehouse_executed": {
        "en": "[espionage] warehouse mission run → {city}",
        "pt": "[espionage] missão armazém executada → {city}",
    },
    "espionage_warehouse_error": {
        "en": "[espionage] warehouse {city} → {error}",
        "pt": "[espionage] armazém {city} → {error}",
    },
    "espionage_report_missing_failed": {
        "en": "[espionage] {city}: report missing after 2h → FAILED",
        "pt": "[espionage] {city}: relatório ausente após 2h → FAILED",
    },
    "espionage_spy_back_before_garrison": {
        "en": "[espionage] {city}: spy returned before the garrison — DONE (warehouse only)",
        "pt": "[espionage] {city}: espião regressou antes da garrison — DONE (só armazém)",
    },
    "espionage_garrison_executed": {
        "en": "[espionage] garrison mission run → {city}",
        "pt": "[espionage] missão garrison executada → {city}",
    },
    "espionage_garrison_rejected": {
        "en": "[espionage] {city}: garrison rejected → DONE with warehouse only",
        "pt": "[espionage] {city}: garrison rejeitada → DONE com só armazém",
    },
    "espionage_garrison_summary": {
        "en": "[espionage] garrison {city}: {summary}",
        "pt": "[espionage] garrison {city}: {summary}",
    },
    "espionage_garrison_report_missing": {
        "en": "[espionage] {city}: garrison report missing after 2h → DONE with warehouse only",
        "pt": "[espionage] {city}: relatório garrison ausente após 2h → DONE com só armazém",
    },
    "espionage_spy_back_before_movements": {
        "en": "[espionage] {city}: spy returned before the movements — DONE (no ETA)",
        "pt": "[espionage] {city}: espião regressou antes dos movimentos — DONE (sem ETA)",
    },
    "espionage_movements_low_odds": {
        "en": "[espionage] {city}: movements not run — success {success}% below the minimum of {floor}% (spies stay stationed)",
        "pt": "[espionage] {city}: movimentos não executados — sucesso {success}% abaixo do mínimo de {floor}% (espiões ficam estacionados)",
    },
    "espionage_movements_executed": {
        "en": "[espionage] movements mission run → {city}",
        "pt": "[espionage] missão movimentos executada → {city}",
    },
    "espionage_movements_rejected": {
        "en": "[espionage] {city}: movements rejected → DONE (no fleet ETA)",
        "pt": "[espionage] {city}: movimentos rejeitados → DONE (sem ETA da frota)",
    },
    "espionage_movements_enemy_returning": {
        "en": "[espionage] movements {city}: enemy fleet returns in ~{mins}min",
        "pt": "[espionage] movimentos {city}: frota inimiga regressa em ~{mins}min",
    },
    "espionage_movements_port_clear": {
        "en": "[espionage] movements {city}: no enemy fleet returning (port clear)",
        "pt": "[espionage] movimentos {city}: sem frota inimiga a regressar (porto limpo)",
    },
    "espionage_reuse_no_odds": {
        "en": "[espionage] {city}: stationed spies have no odds on the movements (origin without decoys) — not reusing them",
        "pt": "[espionage] {city}: espiões estacionados sem hipóteses nos movimentos (origem sem iscas) — não reutilizo",
    },
    "espionage_rerun_stationed": {
        "en": "[espionage] re-running on the stationed spies ({state}) → {city}, starting from: {leg}",
        "pt": "[espionage] re-execução nos espiões estacionados ({state}) → {city}, a partir de: {leg}",
    },
    "espionage_recalled": {
        "en": "[espionage] recall {city} — RECALLED{suffix}",
        "pt": "[espionage] recall {city} — RECALLED{suffix}",
    },
    "espionage_mass_recall_no_cities": {
        "en": "[espionage] mass recall: own_cities.json not found",
        "pt": "[espionage] recall em massa: own_cities.json não encontrado",
    },
    "espionage_recall_reschedule_failed": {
        "en": "[espionage] rescheduling the recall failed",
        "pt": "[espionage] reagendar recall falhou",
    },
    "espionage_import_no_cities": {
        "en": "[espionage] import_existing_reports: own_cities.json not found",
        "pt": "[espionage] import_existing_reports: own_cities.json não encontrado",
    },
    "espionage_view_unreachable_failed": {
        "en": "[espionage] {city}: view unreachable {n}x → FAILED (spy reusable)",
        "pt": "[espionage] {city}: vista inacessível {n}x → FAILED (espião reutilizável)",
    },
    "espionage_warehouse_failed": {
        "en": "[espionage] warehouse {city} → failed",
        "pt": "[espionage] armazém {city} → falhou",
    },
    "espionage_view_unreachable_warehouse_only": {
        "en": "[espionage] {city}: view unreachable {n}x → DONE with warehouse only",
        "pt": "[espionage] {city}: vista inacessível {n}x → DONE com só armazém",
    },
    "espionage_garrison_ships_in_port": {
        "en": "[espionage] garrison {city}: {ships} ship(s) in port — movements skipped (blockade goes first)",
        "pt": "[espionage] garrison {city}: {ships} navio(s) no porto — movimentos dispensados (bloqueio vai primeiro)",
    },
    "espionage_view_unreachable_no_movements": {
        "en": "[espionage] {city}: view unreachable {n}x → DONE (no movements)",
        "pt": "[espionage] {city}: vista inacessível {n}x → DONE (sem movimentos)",
    },
    "espionage_movements_report_missing": {
        "en": "[espionage] {city}: movements report missing after 2h → DONE (no ETA)",
        "pt": "[espionage] {city}: relatório de movimentos ausente após 2h → DONE (sem ETA)",
    },
    "espionage_movements_failed_report": {
        "en": "[espionage] movements {city} → {error} (port not confirmed)",
        "pt": "[espionage] movimentos {city} → {error} (porto não confirmado)",
    },
    "espionage_mass_recall_parser_miss": {
        "en": "[espionage] mass recall: {city} has {deployed} deployed but the parser saw none — HTML saved to {dump}",
        "pt": "[espionage] recall em massa: {city} tem {deployed} destacado(s) mas o parser não viu nenhum — HTML gravado em {dump}",
    },
    "espionage_mass_recall_no_city_id": {
        "en": "[espionage] mass recall: entry without cityId ({city}) — skipping",
        "pt": "[espionage] recall em massa: entrada sem cityId ({city}) — a saltar",
    },
    "espionage_recall_exception": {
        "en": "[espionage] recall exception → {city}",
        "pt": "[espionage] recall excepção → {city}",
    },
    "espionage_recall_queue_cleanup_failed": {
        "en": "[espionage] cleaning the recall queue failed",
        "pt": "[espionage] limpeza da fila de recall falhou",
    },
    "espionage_step_failed": {
        "en": "[espionage] {step} failed",
        "pt": "[espionage] {step} falhou",
    },
    "espionage_no_arrival_failed": {
        "en": "[espionage] {city}: no arrival after 3h → FAILED",
        "pt": "[espionage] {city}: sem chegada após 3h → FAILED",
    },
    "espionage_warehouse_not_run": {
        "en": "[espionage] {city}: warehouse did not run (re-render without feedback) → FAILED (spy still stationed, reusable)",
        "pt": "[espionage] {city}: warehouse não executou (re-render sem feedback) → FAILED (espião continua estacionado, reutilizável)",
    },
    "espionage_garrison_ready": {
        "en": "[espionage] garrison {city} ready — movements in {secs}s (fleet ETA)",
        "pt": "[espionage] garrison {city} pronta — movimentos em {secs}s (ETA da frota)",
    },
    "espionage_movements_report_not_seen": {
        "en": "[espionage] {city}: movements report did not show up in 2h → DONE (no movements)",
        "pt": "[espionage] {city}: relatório de movimentos não apareceu em 2h → DONE (sem movimentos)",
    },
    "espionage_recall_html_failed": {
        "en": "[espionage] recall: error getting the HTML of {city}",
        "pt": "[espionage] recall: erro ao obter HTML de {city}",
    },
    "espionage_recall_sent_unparsed": {
        "en": "[espionage] recall sent (unparseable answer) → {city}",
        "pt": "[espionage] recall enviado (resposta não parseável) → {city}",
    },
    "espionage_warehouse_rejected_failed": {
        "en": "[espionage] {city}: warehouse rejected {n}x → FAILED",
        "pt": "[espionage] {city}: warehouse rejeitado {n}x → FAILED",
    },
    "espionage_warehouse_rejected_retry": {
        "en": "[espionage] {city}: warehouse rejected (attempt {n}/{max}) — new attempt in {secs}s (spy stationed)",
        "pt": "[espionage] {city}: warehouse rejeitado (tentativa {n}/{max}) — novo attempt em {secs}s (espião estacionado)",
    },
    "espionage_warehouse_done_safe": {
        "en": "[espionage] warehouse {city}: total {total} — warehouse only (safe target), DONE",
        "pt": "[espionage] armazém {city}: total {total} — só-armazém (alvo seguro), DONE",
    },
    "espionage_warehouse_threshold_met": {
        "en": "[espionage] warehouse {city}: total {total} — threshold met, garrison in {secs}s",
        "pt": "[espionage] armazém {city}: total {total} — threshold atingido, garrison em {secs}s",
    },
    "espionage_warehouse_below_farm": {
        "en": "[espionage] warehouse {city}: total {total} — below the threshold, farm target: the farm decides",
        "pt": "[espionage] armazém {city}: total {total} — abaixo do limiar, alvo do farm: decisão fica com o farm",
    },
    "espionage_warehouse_below_done": {
        "en": "[espionage] warehouse {city}: total {total} — threshold not met, DONE",
        "pt": "[espionage] armazém {city}: total {total} — threshold não atingido, DONE",
    },
    "espionage_recall_error": {
        "en": "[espionage] recall error → {city}: {error}",
        "pt": "[espionage] recall erro → {city}: {error}",
    },
    "espionage_still_travelling": {
        "en": "[espionage] {city} still travelling — arrival updated: +{mins}m",
        "pt": "[espionage] {city} ainda em viagem — chegada actualizada: +{mins}m",
    },
    "espionage_recall_below_threshold": {
        "en": "[espionage] recall queued → {city} (threshold not met)",
        "pt": "[espionage] recall queued → {city} (threshold não atingido)",
    },
    "espionage_recall_accepted": {
        "en": "[espionage] recall accepted → {city} (spy={spy})",
        "pt": "[espionage] recall aceite → {city} (spy={spy})",
    },
    "espionage_recall_no_feedback_dropped": {
        "en": "[espionage] recall: no provideFeedback after {n} attempts → {city} — removing",
        "pt": "[espionage] recall: sem provideFeedback após {n} tentativas → {city} — a remover",
    },
    "espionage_recall_no_feedback": {
        "en": "[espionage] recall without provideFeedback → {city} raw={raw}",
        "pt": "[espionage] recall sem provideFeedback → {city} raw={raw}",
    },
    "espionage_recall_already_home": {
        "en": "[espionage] recall: spy already home → {city}",
        "pt": "[espionage] recall: espião já em casa → {city}",
    },
    "espionage_recall_too_many_attempts": {
        "en": "[espionage] recall: too many attempts → {city} types={types} — removing",
        "pt": "[espionage] recall: demasiadas tentativas → {city} types={types} — a remover",
    },
    "espionage_recall_refused": {
        "en": "[espionage] recall refused → {city} types={types} (attempt {n})",
        "pt": "[espionage] recall recusado → {city} types={types} (tentativa {n})",
    },
    "espionage_garrison_units": {
        "en": "{units} unit(s) in {types} type(s)",
        "pt": "{units} unidade(s) em {types} tipo(s)",
    },
    "espionage_garrison_no_troops": {
        "en": "no troops",
        "pt": "sem tropas",
    },
    "espionage_recall_queued_suffix": {
        "en": ", recall game request queued",
        "pt": ", recall game request queued",
    },
    "espionage_recall_no_origin_suffix": {
        "en": " (no origin/position)",
        "pt": " (sem origin/position)",
    },
    "espionage_leg_warehouse": {
        "en": "warehouse",
        "pt": "armazém",
    },
    "espionage_leg_garrison": {
        "en": "garrison",
        "pt": "guarnição",
    },
    "espionage_leg_movements": {
        "en": "movements",
        "pt": "movimentos",
    },
    "queue_paused": {
        "en": "[pause] paused — build queue skipped",
        "pt": "[pause] em pausa — fila de construção ignorada",
    },
    # ── espionage: mission errors (data saved on the mission, shown in the dashboard) ──
    # Some of these mean the spies are gone: espionage_manager._SPY_GONE_MARKERS (and its
    # copy in app.py) must match them in BOTH languages — see test_spy_error_texts.py.
    "espionage_err_dispatch_exception": {
        "en": "Dispatch failed: {error}",
        "pt": "Despacho falhou: {error}",
    },
    "espionage_err_vacation": {
        "en": "Player on vacation — infiltration refused by the game",
        "pt": "Jogador em férias — infiltração recusada pelo jogo",
    },
    "espionage_err_not_inactive": {
        "en": "Player is no longer inactive — spies not sent (they would have been captured)",
        "pt": "Jogador já não está inactivo — espiões não enviados (teriam sido capturados)",
    },
    "espionage_err_not_enough_spies": {
        "en": "Not enough spies: {available} in the town, {requested} requested",
        "pt": "Espiões insuficientes: {available} na cidade, {requested} pedidos",
    },
    "espionage_err_dispatch_rejected": {
        "en": "Server rejected the dispatch (types {types}): {reason}",
        "pt": "Servidor rejeitou o dispatch (tipos {types}): {reason}",
    },
    "espionage_err_no_text": {
        "en": "no text",
        "pt": "sem texto",
    },
    "espionage_err_no_detail": {
        "en": "no detail",
        "pt": "sem detalhe",
    },
    "espionage_err_no_arrival": {
        "en": "No arrival detected after 3h — possibly captured",
        "pt": "Sem chegada detectada após 3h — possivelmente capturado",
    },
    "espionage_err_view_unreachable": {
        "en": "Espionage view unreachable ({n}x) — mission abandoned (spy still stationed)",
        "pt": "Vista da espionagem inacessível ({n}x) — missão abandonada (espião continua estacionado)",
    },
    "espionage_err_spy_vanished": {
        "en": "Spy not found when trying to execute — possibly detected",
        "pt": "Espião não encontrado ao tentar executar — possivelmente detectado",
    },
    "espionage_err_cheat_flag": {
        "en": "executeMission flagged as cheating by the game — not repeated (spy still stationed)",
        "pt": "executeMission marcado como batota pelo jogo — não repetido (espião continua estacionado)",
    },
    "espionage_err_no_feedback": {
        "en": "executeMission without feedback — the mission did not run (spy still stationed)",
        "pt": "executeMission sem feedback — missão não executou (espião continua estacionado)",
    },
    "espionage_err_rejected": {
        "en": "executeMission rejected by the server ({n}x) — spy may still be stationed{reason}",
        "pt": "executeMission rejeitado pelo servidor ({n}x) — espião pode continuar estacionado{reason}",
    },
    "espionage_err_reason_suffix": {
        "en": " — reason: {reason}",
        "pt": " — motivo: {reason}",
    },
    "espionage_err_rejected_retry": {
        "en": "executeMission rejected — retry {n}/{max} in {secs}s",
        "pt": "executeMission rejeitado — retry {n}/{max} em {secs}s",
    },
    "espionage_err_report_all_lost": {
        "en": "Mission failed in the game — {lost}/{sent} agents lost (possibly captured)",
        "pt": "Missão falhada no jogo — {lost}/{sent} agentes perdidos (possivelmente capturado)",
    },
    "espionage_err_report_some_lost": {
        "en": "Mission failed in the game — {lost}/{sent} agents lost, spy still stationed",
        "pt": "Missão falhada no jogo — {lost}/{sent} agentes perdidos, espião continua estacionado",
    },
    "espionage_err_report_no_data": {
        "en": "Mission failed in the game (report without data)",
        "pt": "Missão falhada no jogo (relatório sem dados)",
    },
    "espionage_err_mission_failed": {
        "en": "Spy mission failed",
        "pt": "Missão de espionagem falhou",
    },
    "espionage_err_report_missing": {
        "en": "Report not found after 2h",
        "pt": "Relatório não encontrado após 2h",
    },
    "espionage_err_garrison_view_unreachable": {
        "en": "espionage view unreachable",
        "pt": "vista da espionagem inacessível",
    },
    "espionage_err_garrison_rejected": {
        "en": "executeMission garrison rejected",
        "pt": "executeMission garrison rejeitado",
    },
    "espionage_err_garrison_report_missing": {
        "en": "Garrison report not found after 2h",
        "pt": "Relatório garrison não encontrado após 2h",
    },
    # ── Exception and diagnostic lines (P13.32: the last fixed-English log texts) ──
    "city_read_failed": {
        "en": "[empire] city {city_id} failed after 3 attempts — skipping",
        "pt": "[empire] cidade {city_id} falhou após 3 tentativas — a saltar",
    },
    "attack_exception": {
        "en": "[attack] {function} exception: {error}",
        "pt": "[attack] excepção em {function}: {error}",
    },
    "retry_attempt": {
        "en": "[retry] {label}: {error} — retrying in {delay}s ({n}/{total})",
        "pt": "[retry] {label}: {error} — nova tentativa em {delay}s ({n}/{total})",
    },
    "queue_start_failed_diag": {
        "en": "      -> [diag] pos={pos} level={level} canUpgrade={can_upgrade} isMaxLevel={is_max} isBusy={is_busy} building={building}",
        "pt": "      -> [diag] pos={pos} nível={level} canUpgrade={can_upgrade} isMaxLevel={is_max} isBusy={is_busy} edifício={building}",
    },
    "espionage_sync_waiting": {
        "en": "[espionage] sync: {city}→WAITING_AT_CITY ({player})",
        "pt": "[espionage] sincronização: {city}→WAITING_AT_CITY ({player})",
    },
    "espionage_dispatch_exception": {
        "en": "[espionage] dispatch exception: {error}",
        "pt": "[espionage] excepção no envio: {error}",
    },
    "espionage_execute_exception": {
        "en": "[espionage] executeMission exception: {error}",
        "pt": "[espionage] excepção no executeMission: {error}",
    },
    "espionage_garrison_failed": {
        "en": "[espionage] garrison {city} → {error}",
        "pt": "[espionage] guarnição {city} → {error}",
    },
}


def lm(key, **kwargs):
    """Return log message in current LOG_LANG (fallback to English)."""
    msg = _LM[key].get(LOG_LANG, _LM[key]["en"])
    return msg.format(**kwargs) if kwargs else msg


def lm_int(value):
    """What '%d' printed, for an lm() argument: a number is truncated to int (5.9 → 5), and
    anything else is passed through unchanged. Never raises, so converting a '%d' log line
    can't turn a bad value into an exception — with '%d' it only made logging complain."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return value


def with_retry(fn, attempts=3, delay=30, label="", retryable=None):
    """Call fn(), retrying up to `attempts` times on exception with `delay` s between tries.
    `retryable`: tuple of exception types to retry (default None = all exceptions).
    Non-retryable exceptions are re-raised immediately without consuming attempts."""
    import time as _time
    last_exc = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if retryable is not None and not isinstance(exc, retryable):
                raise
            last_exc = exc
            if i < attempts - 1:
                logger.warning(lm("retry_attempt", label=label, error=exc, delay=delay,
                                  n=i + 1, total=attempts - 1))
                _time.sleep(delay)
    raise last_exc


# ── Subsystem health (P5.2): make silent failures visible ───────────────────────
# ~150 `except Exception` swallow errors across the bot, so it can be "alive but useless"
# (a dispatch failing every cycle, a parser returning {} after a game HTML change). Each
# subsystem records success/failure here; N consecutive failures raise a Telegram alert
# (once), cleared on recovery. Flask reads health.json to surface it in the UI.
HEALTH_JSON_PATH = os.path.join(LOGS_DIR, "health.json")
_HEALTH_ALERT_THRESHOLD = 3


def _load_health():
    try:
        with open(HEALTH_JSON_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_health(data):
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        atomic_write_json(HEALTH_JSON_PATH, data)
    except Exception:
        pass


def record_success(subsystem):
    """Mark a subsystem's cycle successful: reset its failure streak and, if it had alerted
    as down, send a recovery notification."""
    data = _load_health()
    rec = data.get(subsystem, {})
    was_alerted = bool(rec.get("alerted"))
    rec.update({"consecutiveFailures": 0, "lastSuccessAt": int(time.time()),
                "lastError": None, "alerted": False})
    data[subsystem] = rec
    _save_health(data)
    if was_alerted:
        try:
            from telegram_notifier import notify_subsystem_recovered
            notify_subsystem_recovered(subsystem)
        except Exception:
            pass


def record_failure(subsystem, error):
    """Increment a subsystem's failure streak; alert once when it reaches the threshold."""
    data = _load_health()
    rec = data.get(subsystem, {})
    streak = int(rec.get("consecutiveFailures", 0)) + 1
    rec.update({"consecutiveFailures": streak, "lastError": str(error)[:300],
                "lastFailureAt": int(time.time()),
                "totalFailures": int(rec.get("totalFailures", 0)) + 1})
    should_alert = streak >= _HEALTH_ALERT_THRESHOLD and not rec.get("alerted")
    if should_alert:
        rec["alerted"] = True
    data[subsystem] = rec
    _save_health(data)
    if should_alert:
        try:
            from telegram_notifier import notify_subsystem_down
            notify_subsystem_down(subsystem, streak, str(error)[:200])
        except Exception:
            pass


@contextlib.contextmanager
def health_guard(subsystem, swallow=True):
    """Wrap a subsystem's work and record success/failure for observability. Swallows the
    exception by default (so the other subsystems still run); `swallow=False` re-raises after
    recording (the full empire cycle, where failure must abort the iteration). Never swallows
    SystemExit/KeyboardInterrupt — those are fatal and handled by the main loop (P5.1)."""
    try:
        yield
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as exc:
        logger.warning(lm("subsystem_failed", subsystem=subsystem), exc_info=True)
        record_failure(subsystem, f"{type(exc).__name__}: {exc}")
        if not swallow:
            raise
    else:
        record_success(subsystem)


def atomic_write_json(path, data, **dump_kwargs):
    """Write JSON via a temp file + os.replace, so a concurrent reader (the Flask dashboard,
    the healthcheck) never sees a half-written file."""
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(data, f, **dump_kwargs)
    os.replace(tmp, path)


# ── Real-response captures (P13.43) ─────────────────────────────────────────────
# The parsers were all written against hand-typed HTML. Keep the LAST real response of each
# kind on the shared volume (overwritten in place, a few hundred KB in total) so parser fixes
# and test fixtures can be built from what the game actually sends.
CAPTURES_DIR = os.path.join(LOGS_DIR, "captures")


def save_capture(name, text):
    """Best-effort dump of a raw game response to captures/<name>. Never raises."""
    try:
        os.makedirs(CAPTURES_DIR, exist_ok=True)
        tmp = os.path.join(CAPTURES_DIR, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text if isinstance(text, str) else json.dumps(text))
        os.replace(tmp, os.path.join(CAPTURES_DIR, name))
    except Exception:
        pass


# ── Request accounting (P13.23) ─────────────────────────────────────────────────
# Anti-detection is about how many requests the game sees, and until now nothing counted
# them. Every get/post through the throttled session is tallied per hour and per kind
# (function=/view=/action= of the request) in request_stats.json; the previous hour is
# logged when the hour turns. Note the stock session fetches a fresh token with one extra
# GET before EVERY post (Session.__token) — that GET never passes through this wrapper, so
# it is reported as an estimate ("tokenGets" == posts), not counted in "get".
REQUEST_STATS_PATH = os.path.join(LOGS_DIR, "request_stats.json")
_REQUEST_STATS_KEEP_HOURS = 72
_REQ_KIND_RE = re.compile(r'(?:^|[?&])(function|view|action)=([A-Za-z0-9_]+)')


def _request_kind(args, kwargs):
    """Short label for a game request: 'function:x' > 'view:x' > 'action:x' > 'other'."""
    found = {}
    params = kwargs.get("params")
    if isinstance(params, dict):
        for k in ("function", "view", "action"):
            if params.get(k):
                found[k] = str(params[k])
    url = args[0] if args and isinstance(args[0], str) else kwargs.get("url")
    if isinstance(url, str):
        for k, v in _REQ_KIND_RE.findall(url):
            found.setdefault(k, v)
    for k in ("function", "view", "action"):
        if k in found:
            return "%s:%s" % (k, found[k])
    return "other"


def load_request_stats():
    try:
        with open(REQUEST_STATS_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("hours"), dict) else {"hours": {}}
    except (FileNotFoundError, OSError, ValueError):
        return {"hours": {}}


def _summarise_hour(hour_key, st):
    kinds = sorted((st.get("kinds") or {}).items(), key=lambda kv: -kv[1])[:5]
    return lm("requests_hour_summary", hour=hour_key[-2:],
              total=int(st.get("get", 0) + st.get("post", 0)), get=int(st.get("get", 0)),
              post=int(st.get("post", 0)), tokens=int(st.get("post", 0)),
              detail=", ".join("%s %d" % kv for kv in kinds) or lm("requests_no_detail"))


# ── Central anti-detection throttle (P5.3) ──────────────────────────────────────
# Rule #1: every game request needs a delay. That was enforced by scattered time.sleep()
# calls — easy to forget on a new code path. ThrottledSession wraps the game session so
# EVERY get/post is guaranteed a minimum spacing from the previous one: a floor, not an
# additive sleep. Where local code already slept (5-15s) the elapsed time already exceeds the
# floor → no extra wait; where a path forgot, the floor (≈1.5-3.5s) still applies. Set
# IKABOT_NO_THROTTLE=1 to disable (escape hatch if it ever interferes in-game).
_THROTTLE_MIN_INTERVAL = 1.5   # seconds; minimum gap between any two game requests
_THROTTLE_JITTER = 2.0         # random 0..this added on top of the minimum


class ThrottledSession:
    """Transparent proxy over an ikabot Session enforcing a minimum spacing between game
    requests. Every non-get/post attribute is delegated to the wrapped session."""

    def __init__(self, inner, min_interval=_THROTTLE_MIN_INTERVAL, jitter=_THROTTLE_JITTER):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_min_interval", min_interval)
        object.__setattr__(self, "_jitter", jitter)
        object.__setattr__(self, "_last_request", 0.0)
        object.__setattr__(self, "_last_beat", 0.0)
        object.__setattr__(self, "_stats", load_request_stats())
        object.__setattr__(self, "_stats_hour", time.strftime("%Y%m%d%H"))
        object.__setattr__(self, "_stats_flushed", 0.0)

    def _count(self, method, args, kwargs):
        """Tally one request (never raises — accounting must not break a game call)."""
        try:
            hour = time.strftime("%Y%m%d%H")
            hours = self._stats["hours"]
            if hour != self._stats_hour:
                prev = hours.get(self._stats_hour)
                if prev:
                    logger.info(_summarise_hour(self._stats_hour, prev))
                object.__setattr__(self, "_stats_hour", hour)
            st = hours.setdefault(hour, {"get": 0, "post": 0, "kinds": {}})
            st[method] = st.get(method, 0) + 1
            kind = _request_kind(args, kwargs)
            st["kinds"][kind] = st["kinds"].get(kind, 0) + 1
            now = time.time()
            if now - self._stats_flushed >= 30:
                object.__setattr__(self, "_stats_flushed", now)
                for old in sorted(hours)[:-_REQUEST_STATS_KEEP_HOURS]:
                    del hours[old]
                atomic_write_json(REQUEST_STATS_PATH, self._stats)
        except Exception:
            pass

    def _heartbeat(self):
        # Every game request proves the bot is alive, so long WORK phases (building costs,
        # world scan — tens of minutes with no smart_sleep) keep last_alive.json fresh and the
        # container healthcheck/autoheal (P5.1) don't false-restart mid-work. Gated to ~15s so
        # request-heavy phases don't hammer the disk. A genuine hang still stops beats → restart.
        now = time.time()
        if now - self._last_beat < 15:
            return
        object.__setattr__(self, "_last_beat", now)
        try:
            atomic_write_json(LAST_ALIVE_JSON_PATH, {"lastAlive": int(now)})
        except Exception:
            pass

    def _throttle(self):
        floor = self._min_interval + random.uniform(0, self._jitter)
        elapsed = time.time() - self._last_request
        if elapsed < floor:
            time.sleep(floor - elapsed)
        object.__setattr__(self, "_last_request", time.time())
        self._heartbeat()

    def get(self, *args, **kwargs):
        self._throttle()
        self._count("get", args, kwargs)
        return self._inner.get(*args, **kwargs)

    def post(self, *args, **kwargs):
        self._throttle()
        self._count("post", args, kwargs)
        return self._inner.post(*args, **kwargs)

    def __getattr__(self, name):
        # only reached when `name` isn't found normally → delegate to the wrapped session
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __setattr__(self, name, value):
        setattr(object.__getattribute__(self, "_inner"), name, value)


def throttle_session(session):
    """Wrap a session so all downstream game I/O is rate-limited. Idempotent; honours the
    IKABOT_NO_THROTTLE escape hatch."""
    if os.getenv("IKABOT_NO_THROTTLE") == "1" or isinstance(session, ThrottledSession):
        return session
    return ThrottledSession(session)


# ── Config schema validation (P5.8) ─────────────────────────────────────────────
# Settings loaders fall back to defaults on any error, so a typo'd key (e.g. "spyAgent"
# instead of "spyAgents") is silently ignored — the bot uses the default and the user never
# knows their setting did nothing. validate_configs() checks the known config files against
# their authoritative schemas (the keys the Flask writers actually produce) and warns on
# unknown keys / wrong types, surfacing it in the log, config_warnings.json and the UI.
CONFIG_WARNINGS_PATH = os.path.join(LOGS_DIR, "config_warnings.json")

_CONFIG_SCHEMAS = {
    "telegram_settings.json": {"botToken": str, "chatId": str, "discordWebhook": str,
                               "telegramMinLevel": str, "discordMinLevel": str,
                               "telegramMuted": list, "discordMuted": list,
                               "digest": str, "digestHour": int},
}


# Files declared in the shared registry are validated from it: farm, espionage, world scan,
# alerts, wine, wine buyer, consolidation and spy training.
try:
    import settings_registry as _settings_registry
    for _name, _spec in _settings_registry.SPECS.items():
        _CONFIG_SCHEMAS[_spec["file"]] = _settings_registry.schema(_name)
except Exception:      # the registry is a plain module; never let its absence stop the bot
    pass


def _type_ok(value, expected):
    if expected is int:                 # bool is an int subclass — keep them distinct
        return isinstance(value, int) and not isinstance(value, bool)
    if expected is bool:
        return isinstance(value, bool)
    if expected is float:               # a whole number is a fine value for a float setting
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, expected)


def migrate_legacy_configs():
    """Rewrite config files that still use superseded keys so they stop being silently ignored
    (and stop tripping validate_configs). Run BEFORE validate_configs so the warning clears on
    the same start. Currently: espionage's per-resource `garrisonThresholds` (replaced by the
    single `garrisonThresholdTotal` the code now reads) — the old key was dead config."""
    path = os.path.join(LOGS_DIR, "espionage_settings.json")
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return
    if not (isinstance(data, dict) and "garrisonThresholds" in data):
        return
    legacy = data.pop("garrisonThresholds")   # always drop the dead key
    if "garrisonThresholdTotal" not in data:   # …and seed the total from it only if absent
        try:
            total = sum(int(v) for v in legacy.values()) if isinstance(legacy, dict) else 0
        except (ValueError, TypeError):
            total = 0
        data["garrisonThresholdTotal"] = total or 50000
    try:
        atomic_write_json(path, data, indent=2)
        logger.info(lm("config_garrison_threshold_migrated",
                       total=int(data["garrisonThresholdTotal"])))
    except Exception:
        logger.warning(lm("config_espionage_migration_failed"), exc_info=True)


def validate_configs():
    """Check known config files against their schemas. Returns {filename: [warnings]}, logs
    each warning and writes config_warnings.json for the dashboard."""
    warnings = {}
    for fname, schema in _CONFIG_SCHEMAS.items():
        path = os.path.join(LOGS_DIR, fname)
        try:
            with open(path) as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        file_warnings = []
        for key, value in data.items():
            if key not in schema:
                file_warnings.append(lm("config_unknown_key", name=key))
            elif not _type_ok(value, schema[key]):
                file_warnings.append(lm("config_wrong_type", name=key, got=type(value).__name__,
                                        expected=schema[key].__name__))
        if file_warnings:
            warnings[fname] = file_warnings
            for w in file_warnings:
                logger.warning(lm("config_warning", file=fname, warning=w))
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        atomic_write_json(CONFIG_WARNINGS_PATH, warnings)
    except Exception:
        pass
    return warnings



# ── Downtime-aware timeouts (B7) ──────────────────────────────────────────────
# Espionage timeouts (12h no-arrival, 2h no-report) are wall-clock. If the bot was
# offline for hours, that wall-clock elapsed without the bot doing anything, and a
# still-live mission would be failed on resume (the Polis case). Record offline
# windows and let timeouts discount the time the bot spent down.
_DOWNTIME_MIN_GAP = 300            # ignore gaps under 5 min (normal cadence noise)
_dt_cache = {"ts": 0.0, "windows": None}


def _load_downtime_windows():
    try:
        with open(DOWNTIME_WINDOWS_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, OSError, ValueError):
        return []


def _get_downtime_windows():
    """Cached read (≤60s) — active_elapsed is called per-mission in the espionage loop."""
    now = time.time()
    if _dt_cache["windows"] is None or now - _dt_cache["ts"] > 60:
        _dt_cache["windows"] = _load_downtime_windows()
        _dt_cache["ts"] = now
    return _dt_cache["windows"]


def record_startup_downtime():
    """Call ONCE at bot startup, before the heartbeat overwrites last_alive.json. If the
    previous run's last heartbeat is more than a few minutes old the bot was offline —
    record that window so espionage timeouts can discount it."""
    try:
        with open(LAST_ALIVE_JSON_PATH) as f:
            prev = int(json.load(f).get("lastAlive", 0))
    except (FileNotFoundError, OSError, ValueError):
        return
    now = int(time.time())
    if prev <= 0 or now - prev < _DOWNTIME_MIN_GAP:
        return
    windows = _load_downtime_windows()
    windows.append({"start": prev, "end": now})
    cutoff = now - 14 * 86400          # nothing older than any mission lifetime matters
    windows = [w for w in windows if int(w.get("end", 0)) >= cutoff][-200:]
    try:
        atomic_write_json(DOWNTIME_WINDOWS_PATH, windows)
    except OSError:
        pass
    _dt_cache["windows"] = windows
    _dt_cache["ts"] = time.time()
    logger.info(lm("downtime_window_recorded", mins=(now - prev) // 60))


def active_elapsed(since_ts, now=None):
    """Wall-clock elapsed since `since_ts` MINUS the recorded downtime overlapping
    [since_ts, now]. Use instead of `now - since_ts` for timeouts that must not fire on
    time the bot spent offline."""
    if now is None:
        now = time.time()
    since_ts = int(since_ts or 0)
    if since_ts <= 0:
        return now - since_ts
    down = 0
    for w in _get_downtime_windows():
        lo = max(int(w.get("start", 0)), since_ts)
        hi = min(int(w.get("end", 0)), now)
        if hi > lo:
            down += hi - lo
    return (now - since_ts) - down


def detach_from_terminal():
    """The worker is fully autonomous and must NEVER read the interactive terminal.

    bot_launcher spawns us sharing PID 1's tty, so any stock path that calls enter()/input()
    from inside the worker (notably session.__printSessionRotated() when the game rotates our
    session) would block on the SAME tty the operator's `docker attach` menu uses.

    /dev/null as stdin covers input(). It does not cover the stock enter(): that is
    getpass(), which opens /dev/tty directly and ignores stdin, so an expired session waited
    for an [Enter] nobody pressed and never reached the close that lets the supervisor
    restart us. A session of our own has no controlling terminal: opening /dev/tty fails and
    getpass() falls back to stdin, which is EOF. Only this process is affected; PID 1's menu
    keeps the terminal, and stdout/stderr stay on it so logs show under `docker attach`."""
    try:
        os.setsid()
    except OSError:
        pass    # already a session leader
    try:
        devnull = open(os.devnull, "r")
        os.dup2(devnull.fileno(), 0)
        sys.stdin = devnull
    except Exception:
        pass
