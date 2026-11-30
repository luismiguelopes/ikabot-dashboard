#! /usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import os
import sqlite3
import time

DB_PATH = "/tmp/ikalogs/ikabot.db"
_LOGS_DIR = "/tmp/ikalogs/"
_DB_INIT_DONE = False
_SCHEMA_VERSION = 11


def _connect():
    os.makedirs(_LOGS_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _add_column(conn, ddl):
    """Run an ALTER TABLE … ADD COLUMN, tolerating only "the column is already there".
    These used to sit in `except Exception: pass` followed by the version insert: any other
    error (locked database, typo, missing table) left the column missing for good, with the
    version recorded as applied."""
    try:
        conn.execute(ddl)
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def _run_migrations(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    current = row[0] if row[0] is not None else 0
    if current < 1:
        # v1 = baseline: all tables created by CREATE TABLE IF NOT EXISTS in init_db
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")
    if current < 2:
        # v2 = scan_last_updated key in empire_meta (no schema change, just a marker)
        conn.execute("INSERT INTO schema_version (version) VALUES (2)")
    if current < 3:
        # v3 = city_order column on queue_items for stable inter-city ordering
        conn.execute("ALTER TABLE queue_items ADD COLUMN city_order INTEGER DEFAULT 0")
        conn.execute("INSERT INTO schema_version (version) VALUES (3)")
    if current < 4:
        # v4 = shared_queue: attack/spy-dispatch/recall queues moved off racy JSON files
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shared_queue (
                queue TEXT NOT NULL,
                item_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at INTEGER,
                PRIMARY KEY (queue, item_id)
            )
        """)
        conn.execute("INSERT INTO schema_version (version) VALUES (4)")
    if current < 5:
        # v5 = attack_log: persistent record of every combat dispatch attempt
        conn.execute("""
            CREATE TABLE IF NOT EXISTS attack_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                origin_city TEXT,
                target_city TEXT,
                target_player TEXT,
                island_x INTEGER,
                island_y INTEGER,
                mission_type TEXT,
                target_type TEXT,
                source TEXT,
                units TEXT,
                transporters INTEGER,
                success INTEGER,
                error TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_attack_log_ts ON attack_log(ts)")
        conn.execute("INSERT INTO schema_version (version) VALUES (5)")
    if current < 6:
        # v6 = loot_log: actual plunder observed on returning own fleets (F1.b)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS loot_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                from_city TEXT,
                from_player TEXT,
                to_city TEXT,
                wood INTEGER DEFAULT 0,
                wine INTEGER DEFAULT 0,
                marble INTEGER DEFAULT 0,
                crystal INTEGER DEFAULT 0,
                sulfur INTEGER DEFAULT 0,
                return_key TEXT UNIQUE
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_loot_log_ts ON loot_log(ts)")
        conn.execute("INSERT INTO schema_version (version) VALUES (6)")
    if current < 7:
        # v7 = farm_targets: continuous spy→attack→repeat loop per target (F4)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS farm_targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_city_id TEXT UNIQUE,
                target_city_name TEXT,
                target_player TEXT,
                island_id TEXT,
                island_x INTEGER,
                island_y INTEGER,
                enabled INTEGER DEFAULT 1,
                interval_hours INTEGER DEFAULT 8,
                min_loot INTEGER DEFAULT 50000,
                max_enemy_ships INTEGER DEFAULT 0,
                state TEXT DEFAULT 'IDLE',
                next_run_at INTEGER DEFAULT 0,
                spy_dispatched_at INTEGER DEFAULT 0,
                attack_return_at INTEGER DEFAULT 0,
                last_spy_at INTEGER DEFAULT 0,
                last_attack_at INTEGER DEFAULT 0,
                last_loot INTEGER DEFAULT 0,
                total_raids INTEGER DEFAULT 0,
                total_loot INTEGER DEFAULT 0,
                note TEXT DEFAULT '',
                created_at INTEGER
            )
        """)
        conn.execute("INSERT INTO schema_version (version) VALUES (7)")
    if current < 8:
        # v8 = event-driven farm: travel-based cadence + periodic (not per-raid) re-spy
        for ddl in (
            "ALTER TABLE farm_targets ADD COLUMN respy_every INTEGER DEFAULT 3",
            "ALTER TABLE farm_targets ADD COLUMN raids_since_spy INTEGER DEFAULT 0",
            "ALTER TABLE farm_targets ADD COLUMN next_action TEXT DEFAULT 'spy'",
            "ALTER TABLE farm_targets ADD COLUMN last_transporters INTEGER DEFAULT 0",
            "ALTER TABLE farm_targets ADD COLUMN last_enemy_ships INTEGER DEFAULT 0",
        ):
            _add_column(conn, ddl)   # may already be present (fresh DB created at v8)
        conn.execute("INSERT INTO schema_version (version) VALUES (8)")
    if current < 9:
        # v9 = F4.b two-wave timing: minutes the troop wave should LAND after the
        # blockade fleet (the "clean port" window while the enemy fleet is dispersed).
        _add_column(conn, "ALTER TABLE farm_targets ADD COLUMN fleet_lead_min INTEGER DEFAULT 5")
        conn.execute("INSERT INTO schema_version (version) VALUES (9)")
    if current < 10:
        # v10 = pipelined re-spy: timestamp of a scout launched WHILE the troops are
        # returning (0 = none this cycle), so a re-spy round skips the post-return wait.
        _add_column(conn, "ALTER TABLE farm_targets ADD COLUMN respy_launched_at INTEGER DEFAULT 0")
        conn.execute("INSERT INTO schema_version (version) VALUES (10)")
    if current < 11:
        # v11 = F4.b fleet-flee handling: blockade first, then time troops into the clean
        # port; track when the driven-off enemy fleet returns so the next wave can skip the
        # blockade while the port is still clean.
        for ddl in (
            "ALTER TABLE farm_targets ADD COLUMN is_fleet_target INTEGER DEFAULT 0",
            "ALTER TABLE farm_targets ADD COLUMN disperse_min INTEGER DEFAULT 240",
            "ALTER TABLE farm_targets ADD COLUMN enemy_return_at INTEGER DEFAULT 0",
            "ALTER TABLE farm_targets ADD COLUMN last_troop_journey INTEGER DEFAULT 0",
        ):
            _add_column(conn, ddl)
        conn.execute("INSERT INTO schema_version (version) VALUES (11)")
    if current < 12:
        # v12 = loop mode (F12): a target set to mode='loop' is hammered aggressively
        # (short relaunch, no periodic re-spy) until it dries up. low_raids counts consecutive
        # real returns below min_loot so the loop auto-disables the target once it's drained.
        for ddl in (
            "ALTER TABLE farm_targets ADD COLUMN mode TEXT DEFAULT 'farm'",
            "ALTER TABLE farm_targets ADD COLUMN low_raids INTEGER DEFAULT 0",
        ):
            _add_column(conn, ddl)
        conn.execute("INSERT INTO schema_version (version) VALUES (12)")
    if current < 13:
        # v13 = scout_fail_count: consecutive garrison scouts that came back rejected/without
        # fleet intel on a fleet target. The farm re-scouts instead of raiding blind while this
        # is non-zero, and skips the round once it hits the cap (troops bounce off an unscouted
        # fleet — seen live at target D).
        _add_column(conn, "ALTER TABLE farm_targets ADD COLUMN scout_fail_count INTEGER DEFAULT 0")
        conn.execute("INSERT INTO schema_version (version) VALUES (13)")
    if current < 14:
        # v14 = force_fresh_spy: set after a fleet target's parked spies are rejected
        # _MAX_SCOUT_FAILS times in a row (counter-espionage / dead stationed spies). The next
        # re-scout then dispatches FRESH spies instead of re-arming the dead parked ones, so a
        # target that can't be scouted stops looping on its stationed spies and holding the
        # queue head (seen live at Jardim De Cima — starved every other farm target for ~12h).
        _add_column(conn, "ALTER TABLE farm_targets ADD COLUMN force_fresh_spy INTEGER DEFAULT 0")
        conn.execute("INSERT INTO schema_version (version) VALUES (14)")
    if current < 15:
        # v15 = tiered ignore: an auto/manual ignore is temporary (expires_at = when it lifts
        # for re-evaluation, NULL = permanent) and counts strikes (ignore_count). After N
        # strikes the ignore becomes permanent. Lets a city that briefly dipped below the loot
        # bar come back for another look instead of being hidden forever on the first miss.
        for ddl in (
            "ALTER TABLE marks ADD COLUMN expires_at INTEGER",
            "ALTER TABLE marks ADD COLUMN ignore_count INTEGER DEFAULT 0",
        ):
            _add_column(conn, ddl)
        conn.execute("INSERT INTO schema_version (version) VALUES (15)")
    if current < 16:
        # v16 = swept_at: when the target last passed a CONFIRMED full live sweep (garrison
        # success + completed movements leg) through the farm's SPYING gate. "First contact"
        # used to be last_spy_at == 0, but last_spy_at is stamped at DISPATCH — a first scout
        # that failed left it non-zero and the target dropped straight into the direct-raid
        # path without ever being swept (target G bounce, 10/11). swept_at is only ever written
        # by a verified sweep, so a direct raid now requires one. Backfill: a target whose
        # total_loot > 0 already passed the SPYING gate at least once (that path is the only
        # one that adds to total_loot) — keep it raidable; everything else re-sweeps once.
        _add_column(conn, "ALTER TABLE farm_targets ADD COLUMN swept_at INTEGER DEFAULT 0")
        conn.execute("UPDATE farm_targets SET swept_at = last_spy_at "
                     "WHERE total_loot > 0 AND last_spy_at > 0")
        conn.execute("INSERT INTO schema_version (version) VALUES (16)")
    if current < 17:
        # v17 = city ids on the logs, so the farm matches a return / a dispatch to its target
        # by id instead of by name substring (names collide: "Town-V" ⊂ "Town-VII", and one
        # player owns several targets). Old rows keep '' and fall back to an exact name match.
        for ddl in (
            "ALTER TABLE loot_log ADD COLUMN from_city_id TEXT DEFAULT ''",
            "ALTER TABLE attack_log ADD COLUMN target_city_id TEXT DEFAULT ''",
        ):
            _add_column(conn, ddl)
        conn.execute("INSERT INTO schema_version (version) VALUES (17)")
    if current < 18:
        # v18 = spy missions move out of spy_missions.json into one row per mission (P13.11).
        # `seq` keeps the append order the code relies on ("newest record last").
        conn.execute("""
            CREATE TABLE IF NOT EXISTS spy_missions (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT UNIQUE NOT NULL,
                payload TEXT NOT NULL
            )
        """)
        conn.execute("INSERT INTO schema_version (version) VALUES (18)")
    if current < 19:
        # v19 = clean_sweeps: consecutive full sweeps (garrison + movements) of a fleet target
        # that showed no ship and no returning fleet — lets is_fleet_target be earned back.
        _add_column(conn, "ALTER TABLE farm_targets ADD COLUMN clean_sweeps INTEGER DEFAULT 0")
        conn.execute("INSERT INTO schema_version (version) VALUES (19)")
    if current < 20:
        # v20 = scout_fail_rounds: consecutive farm rounds skipped because the scout kept
        # failing. Each one doubles the wait before the next attempt (capped), so a target
        # where the mission always fails stops costing three attempts every interval.
        _add_column(conn, "ALTER TABLE farm_targets ADD COLUMN scout_fail_rounds INTEGER DEFAULT 0")
        conn.execute("INSERT INTO schema_version (version) VALUES (20)")
    conn.commit()


def init_db():
    global _DB_INIT_DONE
    if _DB_INIT_DONE:
        return
    conn = _connect()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS history (
                ts INTEGER PRIMARY KEY,
                gold REAL,
                gold_production REAL,
                ships_avail INTEGER,
                ships_total INTEGER,
                wine_consumption REAL,
                citizens INTEGER,
                housing_space INTEGER,
                resources_avail TEXT,
                resources_prod TEXT
            );
            CREATE TABLE IF NOT EXISTS history_cities (
                ts INTEGER,
                city TEXT,
                wood INTEGER,
                wine INTEGER,
                marble INTEGER,
                crystal INTEGER,
                sulfur INTEGER,
                wine_runs_out INTEGER,
                PRIMARY KEY (ts, city)
            );
            CREATE INDEX IF NOT EXISTS idx_history_ts ON history(ts);
            CREATE INDEX IF NOT EXISTS idx_history_cities_ts ON history_cities(ts, city);

            CREATE TABLE IF NOT EXISTS marks (
                mark_key TEXT PRIMARY KEY,
                player_id TEXT,
                island_x TEXT,
                island_y TEXT,
                status TEXT DEFAULT 'novo',
                note TEXT DEFAULT '',
                updated_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS mark_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mark_key TEXT,
                ts INTEGER,
                text TEXT,
                FOREIGN KEY (mark_key) REFERENCES marks(mark_key)
            );
            CREATE INDEX IF NOT EXISTS idx_mark_actions_key ON mark_actions(mark_key);

            CREATE TABLE IF NOT EXISTS building_costs (
                city TEXT,
                building TEXT,
                level INTEGER,
                wood INTEGER DEFAULT 0,
                wine INTEGER DEFAULT 0,
                marble INTEGER DEFAULT 0,
                glass INTEGER DEFAULT 0,
                sulfur INTEGER DEFAULT 0,
                PRIMARY KEY (city, building, level)
            );
            CREATE TABLE IF NOT EXISTS building_costs_meta (
                city TEXT,
                building TEXT,
                current_level INTEGER,
                last_updated INTEGER,
                PRIMARY KEY (city, building)
            );
            CREATE TABLE IF NOT EXISTS empire_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS queue_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                city TEXT,
                building TEXT,
                target_level INTEGER,
                added_at INTEGER,
                position INTEGER,
                failed_attempts INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS queue_in_progress (
                city TEXT PRIMARY KEY,
                building TEXT,
                position INTEGER,
                from_level INTEGER,
                to_level INTEGER,
                started_at INTEGER,
                eta INTEGER
            );
            CREATE TABLE IF NOT EXISTS queue_transport_errors (
                city TEXT PRIMARY KEY,
                failed_at INTEGER,
                origin TEXT,
                resource TEXT
            );
            CREATE TABLE IF NOT EXISTS queue_state (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        conn.commit()
    finally:
        conn.close()
    conn2 = _connect()
    try:
        _run_migrations(conn2)
    finally:
        conn2.close()
    _DB_INIT_DONE = True
    _migrate_marks()
    _migrate_building_costs()
    _migrate_queue()
    _migrate_shared_queues()
    _migrate_spy_missions()


# ── Shared queues (attack, spy dispatch, spy recall) ──────────────────────────
# Single SQLite table replaces the JSON files that both containers wrote without
# locking. Items are JSON payloads keyed by (queue, item_id); processors remove
# items one by one right after handling them, so there is no save-back race.

_SHARED_QUEUE_JSON = {
    "attack":       "attack_queue.json",
    "spy_dispatch": "spy_dispatch_queue.json",
    "spy_recall":   "spy_recall_queue.json",
}


def queue_add(queue, item):
    """Insert/replace one item in a shared queue. Ensures item['id']; returns it."""
    import uuid
    init_db()
    item = dict(item)
    if not item.get("id"):
        item["id"] = uuid.uuid4().hex[:8]
    created = item.get("queuedAt") or item.get("addedAt") or int(time.time())
    conn = _connect()
    try:
        with conn:
            conn.execute("""
                INSERT OR REPLACE INTO shared_queue (queue, item_id, payload, created_at)
                VALUES (?, ?, ?, ?)
            """, (queue, item["id"], json.dumps(item), created))
    finally:
        conn.close()
    return item["id"]


def queue_items(queue):
    """Return all items of a shared queue, oldest first."""
    init_db()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT payload FROM shared_queue WHERE queue = ? ORDER BY created_at, rowid",
            (queue,)
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            out.append(json.loads(r["payload"]))
        except Exception:
            pass
    return out


def queue_remove(queue, item_ids):
    """Remove items by id. Returns number of rows deleted."""
    init_db()
    item_ids = [i for i in item_ids if i]
    if not item_ids:
        return 0
    conn = _connect()
    try:
        with conn:
            cur = conn.execute(
                "DELETE FROM shared_queue WHERE queue = ? AND item_id IN ({})".format(
                    ",".join("?" * len(item_ids))),
                (queue, *item_ids),
            )
            return cur.rowcount
    finally:
        conn.close()


# ── Spy missions (P13.11) ─────────────────────────────────────────────────────
# The mission store used to be spy_missions.json, rewritten whole by BOTH containers with a
# plain open("w"): the bot holds the list in memory for minutes while it works through HTTP
# calls and then saves it, the dashboard edits it on a click. Whoever saved last erased the
# other's change, and a read that caught the file mid-write returned an empty list which the
# next save then made permanent. Now: one row per mission, and the same merge-on-save as the
# building queue — missions_load() attaches a snapshot ("_base") and missions_save() writes
# only what the caller changed, FIELD BY FIELD, onto the row as it is in the database now.
# So the bot advancing a mission and the dashboard re-arming another (or touching a different
# field of the same one) no longer overwrite each other.

def _mission_dump(m):
    return json.dumps(m, sort_keys=True, ensure_ascii=False)


def missions_load():
    """→ {"missions": [...], "_base": {id: payload_json}} — oldest record first."""
    init_db()
    conn = _connect()
    try:
        rows = conn.execute("SELECT id, payload FROM spy_missions ORDER BY seq").fetchall()
    finally:
        conn.close()
    missions, base = [], {}
    for r in rows:
        try:
            m = json.loads(r["payload"])
        except Exception:
            continue
        m["id"] = r["id"]
        missions.append(m)
        base[r["id"]] = _mission_dump(m)
    return {"missions": missions, "_base": base}


def missions_save(data):
    """Persist the caller's changes to the missions it loaded (see the note above). A dict
    with no "_base" is a full replace (migration, tests). Missions without an "id" are new
    and get one. Rows removed from the list are deleted; rows the caller never saw stay."""
    import uuid
    init_db()
    missions = data.get("missions") or []
    base = data.get("_base")
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = set()
            for m in missions:
                if not m.get("id"):
                    m["id"] = uuid.uuid4().hex[:12]
                mid = m["id"]
                seen.add(mid)
                mine = _mission_dump(m)
                if base is None or mid not in base:
                    conn.execute(
                        "INSERT INTO spy_missions (id, payload) VALUES (?, ?) "
                        "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload", (mid, mine))
                elif mine != base[mid]:
                    row = conn.execute("SELECT payload FROM spy_missions WHERE id = ?",
                                       (mid,)).fetchone()
                    if row is None:
                        continue              # deleted meanwhile — don't resurrect it
                    if row["payload"] == base[mid]:
                        merged = mine         # nobody else touched it → take ours whole
                    else:
                        was, cur = json.loads(base[mid]), json.loads(row["payload"])
                        for k, v in m.items():
                            if k not in was or was[k] != v:
                                cur[k] = v    # only the fields WE changed
                        for k in was:
                            if k not in m:
                                cur.pop(k, None)
                        merged = _mission_dump(cur)
                    conn.execute("UPDATE spy_missions SET payload = ? WHERE id = ?", (merged, mid))
            if base is None:
                ids = [r[0] for r in conn.execute("SELECT id FROM spy_missions")]
                gone = [i for i in ids if i not in seen]
            else:
                gone = [i for i in base if i not in seen]
            for i in range(0, len(gone), 400):
                chunk = gone[i:i + 400]
                conn.execute("DELETE FROM spy_missions WHERE id IN (%s)" % ",".join("?" * len(chunk)),
                             chunk)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()
    data["_base"] = {m["id"]: _mission_dump(m) for m in missions}


def _migrate_spy_missions():
    """One-time import of spy_missions.json. Runs inside a write transaction so the two
    containers starting together can't both import it; the file is renamed afterwards."""
    import uuid
    path = os.path.join(_LOGS_DIR, "spy_missions.json")
    if not os.path.exists(path):
        return
    try:
        with open(path) as f:
            missions = json.load(f).get("missions", [])
    except Exception:
        return                     # unreadable right now — leave it for the next start
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT COUNT(*) FROM spy_missions").fetchone()[0] == 0:
            for m in missions:
                if not isinstance(m, dict):
                    continue
                mid = m.get("id") or uuid.uuid4().hex[:12]
                m["id"] = mid
                conn.execute("INSERT OR IGNORE INTO spy_missions (id, payload) VALUES (?, ?)",
                             (mid, _mission_dump(m)))
        conn.commit()
    except Exception:
        conn.rollback()
        return
    finally:
        conn.close()
    try:
        os.rename(path, path + ".migrated")
    except Exception:
        pass


# ── Attack log ────────────────────────────────────────────────────────────────

def log_attack(entry):
    """Record one combat dispatch attempt.
    entry keys: ts, originCity, targetCity, targetPlayer, islandX, islandY,
    missionType, targetType, source ('manual'|'auto'), units (dict),
    transporters, success (bool), error (str|None)."""
    init_db()
    conn = _connect()
    try:
        with conn:
            conn.execute("""
                INSERT INTO attack_log
                (ts, origin_city, target_city, target_player, island_x, island_y,
                 mission_type, target_type, source, units, transporters, success, error,
                 target_city_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                entry.get("ts") or int(time.time()),
                entry.get("originCity", ""),
                entry.get("targetCity", ""),
                entry.get("targetPlayer", ""),
                entry.get("islandX"),
                entry.get("islandY"),
                entry.get("missionType", "army"),
                entry.get("targetType", "enemy"),
                entry.get("source", "manual"),
                json.dumps(entry.get("units") or {}),
                int(entry.get("transporters") or 0),
                1 if entry.get("success") else 0,
                entry.get("error"),
                str(entry.get("targetCityId", "") or ""),
            ))
    finally:
        conn.close()


def get_attack_log(limit=100, target=None):
    """Return recent dispatch attempts, newest first. Optional filter by
    target city or player name (substring, case-insensitive)."""
    init_db()
    limit = max(1, min(int(limit), 1000))
    conn = _connect()
    try:
        if target:
            pat = f"%{target.lower()}%"
            rows = conn.execute("""
                SELECT * FROM attack_log
                WHERE lower(target_city) LIKE ? OR lower(target_player) LIKE ?
                ORDER BY ts DESC, id DESC LIMIT ?
            """, (pat, pat, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM attack_log ORDER BY ts DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["units"] = json.loads(d.get("units") or "{}")
        except Exception:
            d["units"] = {}
        d["success"] = bool(d["success"])
        out.append(d)
    return out


# ── Farm targets (F4 — continuous spy→attack loop) ────────────────────────────

_FARM_UPDATE_COLS = {
    "target_city_name", "target_player", "island_id", "island_x", "island_y",
    "enabled", "interval_hours", "min_loot", "max_enemy_ships", "state",
    "next_run_at", "spy_dispatched_at", "attack_return_at", "last_spy_at",
    "last_attack_at", "last_loot", "total_raids", "total_loot", "note",
    "respy_every", "raids_since_spy", "next_action", "last_transporters",
    "last_enemy_ships", "fleet_lead_min", "respy_launched_at",
    "is_fleet_target", "disperse_min", "enemy_return_at", "last_troop_journey",
    "mode", "low_raids", "scout_fail_count", "force_fresh_spy", "swept_at", "clean_sweeps",
    "scout_fail_rounds",
}


def _farm_row_to_dict(row):
    d = dict(row)
    d["enabled"] = bool(d.get("enabled"))
    return d


def farm_add(target):
    """Insert a farm target (idempotent on target_city_id). Refreshes identity/config
    fields if it already exists; never resets accumulated stats or runtime state."""
    init_db()
    now = int(time.time())
    conn = _connect()
    try:
        with conn:
            conn.execute("""
                INSERT INTO farm_targets
                (target_city_id, target_city_name, target_player, island_id,
                 island_x, island_y, enabled, interval_hours, min_loot, max_enemy_ships,
                 respy_every, fleet_lead_min, disperse_min, mode, state, next_run_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'IDLE', 0, ?)
                ON CONFLICT(target_city_id) DO UPDATE SET
                    target_city_name=excluded.target_city_name,
                    target_player=excluded.target_player,
                    island_id=excluded.island_id,
                    island_x=excluded.island_x,
                    island_y=excluded.island_y,
                    enabled=excluded.enabled,
                    interval_hours=excluded.interval_hours,
                    min_loot=excluded.min_loot,
                    max_enemy_ships=excluded.max_enemy_ships,
                    respy_every=excluded.respy_every,
                    fleet_lead_min=excluded.fleet_lead_min,
                    disperse_min=excluded.disperse_min,
                    mode=excluded.mode
            """, (
                str(target["targetCityId"]), target.get("targetCityName", ""),
                target.get("targetPlayer", ""), str(target.get("islandId", "")),
                int(target.get("islandX", 0)), int(target.get("islandY", 0)),
                1 if target.get("enabled", True) else 0,
                int(target.get("intervalHours", 8)),
                int(target.get("minLoot", 50000)),
                int(target.get("maxEnemyShips", 0)),
                int(target.get("respyEvery", 3)),
                int(target.get("fleetLeadMin", 5)),
                int(target.get("disperseMin", 240)),
                "loop" if str(target.get("mode", "farm")) == "loop" else "farm",
                now,
            ))
    finally:
        conn.close()


def _farm_real_loot(conn, targets):
    """Fill total_loot / loot_returns on each target dict from what actually came home
    (loot_log). The stored total_loot column summed the SCOUTED warehouse of every
    spy-then-raid round — target A showed 8.3M after 5 raids capped at ~207k each.
    A row is matched by city id; rows from before ids were logged (no from_city_id) fall back
    to the exact city name + player."""
    if not targets:
        return targets
    try:
        rows = conn.execute(
            "SELECT from_city_id, from_city, from_player, "
            "SUM(wood + wine + marble + crystal + sulfur) AS total, COUNT(*) AS n "
            "FROM loot_log GROUP BY from_city_id, from_city, from_player").fetchall()
    except sqlite3.OperationalError:
        return targets
    by_id, by_name = {}, {}
    norm = lambda v: str(v or "").strip().casefold()
    for r in rows:
        cid = str(r["from_city_id"] or "")
        total, n = int(r["total"] or 0), int(r["n"] or 0)
        if cid:
            t0, n0 = by_id.get(cid, (0, 0))
            by_id[cid] = (t0 + total, n0 + n)
        else:
            key = (norm(r["from_city"]), norm(r["from_player"]))
            t0, n0 = by_name.get(key, (0, 0))
            by_name[key] = (t0 + total, n0 + n)
    for t in targets:
        a = by_id.get(str(t.get("target_city_id") or ""), (0, 0))
        b = by_name.get((norm(t.get("target_city_name")), norm(t.get("target_player"))), (0, 0))
        t["total_loot"] = a[0] + b[0]
        t["loot_returns"] = a[1] + b[1]
    return targets


def farm_list():
    init_db()
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM farm_targets ORDER BY created_at").fetchall()
        return _farm_real_loot(conn, [_farm_row_to_dict(r) for r in rows])
    finally:
        conn.close()


def farm_get(target_city_id):
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM farm_targets WHERE target_city_id = ?",
                           (str(target_city_id),)).fetchone()
        return _farm_real_loot(conn, [_farm_row_to_dict(row)])[0] if row else None
    finally:
        conn.close()


def farm_update(target_city_id, fields):
    """Update whitelisted columns for one farm target."""
    init_db()
    cols = {k: v for k, v in fields.items() if k in _FARM_UPDATE_COLS}
    if not cols:
        return
    assignments = ", ".join(f"{k} = ?" for k in cols)
    conn = _connect()
    try:
        with conn:
            conn.execute(
                f"UPDATE farm_targets SET {assignments} WHERE target_city_id = ?",
                (*cols.values(), str(target_city_id)),
            )
    finally:
        conn.close()


def farm_remove(target_city_id):
    init_db()
    conn = _connect()
    try:
        with conn:
            cur = conn.execute("DELETE FROM farm_targets WHERE target_city_id = ?",
                               (str(target_city_id),))
            return cur.rowcount
    finally:
        conn.close()


# ── Loot log (F1.b — actual plunder from returning fleets) ────────────────────

def log_loot(entry):
    """Record loot observed on a returning own fleet. Deduped by return_key
    (origin|destination|arrivalTime), so re-seeing the same return across movement
    snapshots is a no-op. entry: ts, fromCity, fromPlayer, toCity, resources (5-array),
    returnKey."""
    init_db()
    r = entry.get("resources") or [0, 0, 0, 0, 0]
    conn = _connect()
    try:
        with conn:
            cur = conn.execute("""
                INSERT OR IGNORE INTO loot_log
                (ts, from_city, from_player, to_city, wood, wine, marble, crystal, sulfur,
                 return_key, from_city_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                entry.get("ts") or int(time.time()),
                entry.get("fromCity", ""), entry.get("fromPlayer", ""),
                entry.get("toCity", ""),
                int(r[0]), int(r[1]), int(r[2]), int(r[3]), int(r[4]),
                entry.get("returnKey", ""),
                str(entry.get("fromCityId", "") or ""),
            ))
            return cur.rowcount > 0   # True = newly recorded (not a duplicate return)
    finally:
        conn.close()


def get_loot_log(limit=100, target=None):
    """Recent loot returns, newest first; optional substring filter on city/player."""
    init_db()
    limit = max(1, min(int(limit), 1000))
    conn = _connect()
    try:
        if target:
            pat = f"%{target.lower()}%"
            rows = conn.execute("""
                SELECT * FROM loot_log
                WHERE lower(from_city) LIKE ? OR lower(from_player) LIKE ?
                ORDER BY ts DESC, id DESC LIMIT ?
            """, (pat, pat, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM loot_log ORDER BY ts DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def get_loot_stats():
    """Aggregate loot per source player: total resources, raid count, last raid ts.
    Sorted by total desc."""
    init_db()
    conn = _connect()
    try:
        rows = conn.execute("""
            SELECT from_player,
                   COUNT(*)        AS raids,
                   MAX(ts)         AS last_ts,
                   SUM(wood)       AS wood,
                   SUM(wine)       AS wine,
                   SUM(marble)     AS marble,
                   SUM(crystal)    AS crystal,
                   SUM(sulfur)     AS sulfur
            FROM loot_log
            GROUP BY from_player
        """).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["total"] = (d["wood"] or 0) + (d["wine"] or 0) + (d["marble"] or 0) + (d["crystal"] or 0) + (d["sulfur"] or 0)
        out.append(d)
    out.sort(key=lambda x: x["total"], reverse=True)
    return out


# Every raid comes home with about the same total whatever the fleet size (a game rule tied to
# the army). When the best recent returns sit within a few percent of each other, that total
# is the ceiling of one wave. Shared by the farm (ship sizing) and the dashboard (ship hint).
LOOT_CAP_WINDOW_SECS = 7 * 86400
LOOT_CAP_MIN_SAMPLES = 3
LOOT_CAP_CLUSTER_TOL = 0.05     # top returns within 5% of each other = a hard ceiling
LOOT_CAP_HEADROOM = 1.25


def learned_loot_cap(now=None):
    """Loot one wave can bring home, learned from the recent real returns, or None."""
    now = int(now or time.time())
    try:
        rows = get_loot_log(limit=200)
    except Exception:
        return None
    totals = sorted((sum(int(r.get(k, 0) or 0) for k in ("wood", "wine", "marble", "crystal", "sulfur"))
                     for r in rows if now - int(r.get("ts", 0) or 0) <= LOOT_CAP_WINDOW_SECS),
                    reverse=True)
    if len(totals) < LOOT_CAP_MIN_SAMPLES or totals[0] <= 0:
        return None
    top = totals[:LOOT_CAP_MIN_SAMPLES]
    if top[-1] < top[0] * (1 - LOOT_CAP_CLUSTER_TOL):
        return None    # no ceiling visible — returns are just whatever the targets held
    return int(top[0] * LOOT_CAP_HEADROOM)


def get_loot_stats_by_city():
    """Aggregate loot per source CITY: what was actually plundered from each city, not the sum of
    every city its owner has. Rows are matched by the city id (P13.39) — a renamed city stays one
    city and shows its latest name; rows logged before ids were recorded fall back to
    (player, city), because city names repeat across players ("Polis" is everywhere).
    Sorted by total desc."""
    init_db()
    conn = _connect()
    try:
        # bare from_player/from_city next to MAX(ts): SQLite takes them from the newest row
        rows = conn.execute("""
            SELECT COALESCE(from_city_id, '') AS from_city_id,
                   from_player, from_city,
                   COUNT(*)        AS raids,
                   MAX(ts)         AS last_ts,
                   SUM(wood)       AS wood,
                   SUM(wine)       AS wine,
                   SUM(marble)     AS marble,
                   SUM(crystal)    AS crystal,
                   SUM(sulfur)     AS sulfur
            FROM loot_log
            GROUP BY CASE WHEN COALESCE(from_city_id, '') <> '' THEN 'id:' || from_city_id
                          ELSE 'name:' || from_player || '|' || from_city END
        """).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["total"] = sum((d[k] or 0) for k in ("wood", "wine", "marble", "crystal", "sulfur"))
        out.append(d)
    out.sort(key=lambda x: x["total"], reverse=True)
    return out


def _migrate_shared_queues():
    """One-time import of pending items from the legacy JSON queue files.
    The file is renamed to .migrated afterwards so stale copies of the old code
    cannot resurrect already-processed items."""
    for queue, fname in _SHARED_QUEUE_JSON.items():
        path = os.path.join(_LOGS_DIR, fname)
        if not os.path.exists(path):
            continue
        conn = _connect()
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM shared_queue WHERE queue = ?", (queue,)
            ).fetchone()[0]
        finally:
            conn.close()
        if count == 0:
            try:
                with open(path) as f:
                    pending = json.load(f).get("pending", [])
            except Exception:
                pending = []
            for item in pending:
                try:
                    queue_add(queue, item)
                except Exception:
                    pass
        try:
            os.rename(path, path + ".migrated")
        except Exception:
            pass


# ── Empire snapshot ───────────────────────────────────────────────────────────

def save_empire_snapshot(written_at, empire_data, resources_data, status_summary):
    """Persist current empire state to SQLite so Flask can read without file mtime hacks."""
    init_db()
    conn = _connect()
    try:
        with conn:
            for key, value in (
                ("snapshot_written_at", str(written_at)),
                ("empire_json",         json.dumps(empire_data)),
                ("resources_json",      json.dumps(resources_data)),
                ("status_json",         json.dumps(status_summary)),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO empire_meta (key, value) VALUES (?, ?)",
                    (key, value),
                )
    finally:
        conn.close()


def get_empire_snapshot():
    """Return (written_at, empire_data, resources_data, status_summary) or None if not found."""
    init_db()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT key, value FROM empire_meta WHERE key IN "
            "('snapshot_written_at','empire_json','resources_json','status_json')"
        ).fetchall()
    finally:
        conn.close()

    kv = {r["key"]: r["value"] for r in rows}
    if len(kv) < 4:
        return None
    try:
        return (
            int(kv["snapshot_written_at"]),
            json.loads(kv["empire_json"]),
            json.loads(kv["resources_json"]),
            json.loads(kv["status_json"]),
        )
    except Exception:
        return None


# ── History ───────────────────────────────────────────────────────────────────

def insert_history(ts, status_summary, resources_data):
    init_db()
    gold = status_summary.get("gold", {})
    ships = status_summary.get("ships", {})
    housing = status_summary.get("housing", {})
    resources = status_summary.get("resources", {})
    conn = _connect()
    try:
        with conn:
            conn.execute("""
                INSERT OR REPLACE INTO history
                (ts, gold, gold_production, ships_avail, ships_total,
                 wine_consumption, citizens, housing_space, resources_avail, resources_prod)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ts,
                gold.get("total", 0), gold.get("production", 0),
                ships.get("available", 0), ships.get("total", 0),
                status_summary.get("wine_consumption", 0),
                housing.get("citizens", 0), housing.get("space", 0),
                json.dumps(resources.get("available", [])),
                json.dumps(resources.get("production", [])),
            ))
            for city, city_data in resources_data.items():
                conn.execute("""
                    INSERT OR REPLACE INTO history_cities
                    (ts, city, wood, wine, marble, crystal, sulfur, wine_runs_out)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    ts, city,
                    city_data.get("Wood", 0),
                    city_data.get("Wine", 0),
                    city_data.get("Marble", 0),
                    city_data.get("Crystal", 0),
                    city_data.get("Sulfur", 0),
                    city_data.get("wineRunsOutIn", -1),
                ))
    finally:
        conn.close()


def get_history(days=7, city=None):
    init_db()
    cutoff = int(time.time()) - days * 86400
    conn = _connect()
    try:
        if city:
            rows = conn.execute("""
                SELECT ts, wood, wine, marble, crystal, sulfur, wine_runs_out
                FROM history_cities WHERE city = ? AND ts >= ? ORDER BY ts
            """, (city, cutoff)).fetchall()
            return [dict(r) for r in rows]
        rows = conn.execute("""
            SELECT ts, gold, gold_production, ships_avail, ships_total,
                   wine_consumption, citizens, housing_space, resources_avail, resources_prod
            FROM history WHERE ts >= ? ORDER BY ts
        """, (cutoff,)).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["resources_avail"] = json.loads(d.get("resources_avail") or "[]")
            d["resources_prod"] = json.loads(d.get("resources_prod") or "[]")
            result.append(d)
        return result
    finally:
        conn.close()


def get_history_cities():
    """Return sorted list of city names that have history data."""
    init_db()
    conn = _connect()
    try:
        rows = conn.execute("SELECT DISTINCT city FROM history_cities ORDER BY city").fetchall()
        return [r["city"] for r in rows]
    finally:
        conn.close()


# ── Player marks ──────────────────────────────────────────────────────────────

def _migrate_marks():
    """One-time merge of the legacy player_marks.json into the database, then retire the file.

    The file was not dead: the first migration only ran while the marks table was empty, and
    marks written to the file afterwards (the old fallback path, until June) never reached the
    database — 126 ignored cities lived only there, and the dashboard still merged the file
    over the database on every read, so it and the bot disagreed about what was ignored.
    Merge rule = what the dashboard was already showing: a mark only in the file is added; a
    mark in both takes the newer of the two. Then the file is renamed `.migrated` and nothing
    reads it again."""
    marks_path = os.path.join(_LOGS_DIR, "player_marks.json")
    if not os.path.exists(marks_path):
        return
    try:
        with open(marks_path) as f:
            marks = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(marks, dict):
        return
    added = updated = 0
    conn = _connect()
    try:
        with conn:
            existing = {r["mark_key"]: int(r["updated_at"] or 0)
                        for r in conn.execute("SELECT mark_key, updated_at FROM marks")}
            for mk, entry in marks.items():
                if not isinstance(entry, dict):
                    continue
                status = entry.get("status", "novo")
                stamp = int(entry.get("updatedAt") or 0)
                strikes = int(entry.get("ignoreCount") or (1 if status == "ignorar" else 0))
                if mk not in existing:
                    parts = mk.rsplit("_", 2)
                    pid, ix, iy = (parts if len(parts) == 3 else (mk, "", ""))
                    conn.execute("""
                        INSERT INTO marks (mark_key, player_id, island_x, island_y, status, note,
                                           updated_at, expires_at, ignore_count)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (mk, pid, ix, iy, status, entry.get("note", ""),
                          stamp or int(time.time()), entry.get("expiresAt"), strikes))
                    for action in entry.get("actions", []):
                        conn.execute("INSERT INTO mark_actions (mark_key, ts, text) VALUES (?, ?, ?)",
                                     (mk, action.get("ts", 0), action.get("text", "")))
                    added += 1
                elif stamp > existing[mk]:
                    conn.execute("""
                        UPDATE marks SET status = ?, note = ?, updated_at = ?, expires_at = ?,
                                         ignore_count = MAX(COALESCE(ignore_count, 0), ?)
                        WHERE mark_key = ?
                    """, (status, entry.get("note", ""), stamp, entry.get("expiresAt"), strikes, mk))
                    updated += 1
    except sqlite3.Error:
        return                      # leave the file in place; try again on the next start
    finally:
        conn.close()
    try:
        os.replace(marks_path, marks_path + ".migrated")
    except OSError:
        pass
    try:
        import logging
        # Lazy import: db_manager is also mounted in the GUI container, which has no
        # empire_utils. There the import fails and nothing is logged, as before (the
        # "ikabot" logger has no handlers in the GUI).
        from empire_utils import lm
        logging.getLogger("ikabot").info(
            lm("db_marks_migrated", added=int(added), updated=int(updated)))
    except Exception:
        pass


def get_all_marks():
    """Return dict {mark_key: {status, note, updatedAt, actions}}."""
    init_db()
    conn = _connect()
    try:
        marks_rows = conn.execute("SELECT * FROM marks").fetchall()
        actions_rows = conn.execute(
            "SELECT mark_key, ts, text FROM mark_actions ORDER BY ts"
        ).fetchall()
    finally:
        conn.close()
    actions_by_key = {}
    for row in actions_rows:
        actions_by_key.setdefault(row["mark_key"], []).append(
            {"ts": row["ts"], "text": row["text"]}
        )
    result = {}
    for row in marks_rows:
        mk = row["mark_key"]
        keys = row.keys()
        result[mk] = {
            "status": row["status"],
            "note": row["note"],
            "updatedAt": row["updated_at"],
            "actions": actions_by_key.get(mk, []),
            "expiresAt": row["expires_at"] if "expires_at" in keys else None,
            "ignoreCount": (row["ignore_count"] if "ignore_count" in keys else 0) or 0,
        }
    return result


def save_mark(mark_key, player_id, island_x, island_y, status, note,
              expires_at=None, ignore_count=0):
    init_db()
    conn = _connect()
    try:
        with conn:
            conn.execute("""
                INSERT OR REPLACE INTO marks
                (mark_key, player_id, island_x, island_y, status, note, updated_at,
                 expires_at, ignore_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (mark_key, player_id, island_x, island_y, status, note, int(time.time()),
                  expires_at, ignore_count))
    finally:
        conn.close()


def escalate_ignore(mark_key, player_id, island_x, island_y, note,
                    expiry_days=60, permanent_after=4):
    """Ignore a city/island with strike escalation. Each call bumps ignore_count; while it is
    below permanent_after the ignore is temporary (expires_at = now + expiry_days, so the
    target reappears for re-evaluation), and once it reaches permanent_after it becomes
    permanent (expires_at = NULL). Returns {count, permanent, expiresAt}."""
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT ignore_count FROM marks WHERE mark_key = ?", (mark_key,)).fetchone()
        prev = (row["ignore_count"] if row and row["ignore_count"] is not None else 0)
        count = int(prev) + 1
        permanent = count >= max(1, int(permanent_after))
        expires_at = None if permanent else int(time.time()) + max(1, int(expiry_days)) * 86400
        with conn:
            conn.execute("""
                INSERT OR REPLACE INTO marks
                (mark_key, player_id, island_x, island_y, status, note, updated_at,
                 expires_at, ignore_count)
                VALUES (?, ?, ?, ?, 'ignorar', ?, ?, ?, ?)
            """, (mark_key, player_id, island_x, island_y, note, int(time.time()),
                  expires_at, count))
    finally:
        conn.close()
    return {"count": count, "permanent": permanent, "expiresAt": expires_at}


def append_action(mark_key, player_id, island_x, island_y, text):
    init_db()
    ts = int(time.time())
    conn = _connect()
    try:
        with conn:
            conn.execute("""
                INSERT OR IGNORE INTO marks
                (mark_key, player_id, island_x, island_y, status, note, updated_at)
                VALUES (?, ?, ?, ?, 'novo', '', ?)
            """, (mark_key, player_id, island_x, island_y, ts))
            conn.execute(
                "UPDATE marks SET updated_at = ? WHERE mark_key = ?", (ts, mark_key)
            )
            conn.execute(
                "INSERT INTO mark_actions (mark_key, ts, text) VALUES (?, ?, ?)",
                (mark_key, ts, text),
            )
    finally:
        conn.close()


def get_mark_with_actions(mark_key):
    """Return {status, note, updatedAt, actions} or None."""
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM marks WHERE mark_key = ?", (mark_key,)).fetchone()
        if not row:
            return None
        actions = conn.execute(
            "SELECT ts, text FROM mark_actions WHERE mark_key = ? ORDER BY ts",
            (mark_key,),
        ).fetchall()
        return {
            "status": row["status"],
            "note": row["note"],
            "updatedAt": row["updated_at"],
            "actions": [{"ts": a["ts"], "text": a["text"]} for a in actions],
        }
    finally:
        conn.close()


# ── Building costs ────────────────────────────────────────────────────────────

def _migrate_building_costs():
    costs_path = os.path.join(_LOGS_DIR, "building_costs.json")
    if not os.path.exists(costs_path):
        return
    conn = _connect()
    try:
        count = conn.execute("SELECT COUNT(*) FROM building_costs").fetchone()[0]
    finally:
        conn.close()
    if count > 0:
        return
    try:
        with open(costs_path) as f:
            data = json.load(f)
        _write_building_costs_to_db(data)
    except Exception:
        pass


def _write_building_costs_to_db(data):
    last_updated = data.get("lastUpdated", int(time.time()))
    conn = _connect()
    try:
        with conn:
            conn.execute("DELETE FROM building_costs")
            conn.execute("DELETE FROM building_costs_meta")
            conn.execute("""
                INSERT OR REPLACE INTO empire_meta (key, value) VALUES ('costs_last_updated', ?)
            """, (str(last_updated),))
            for city, buildings in data.get("cities", {}).items():
                for building, bdata in buildings.items():
                    cur_lv = bdata.get("currentLevel", 0)
                    conn.execute("""
                        INSERT OR REPLACE INTO building_costs_meta
                        (city, building, current_level, last_updated)
                        VALUES (?, ?, ?, ?)
                    """, (city, building, cur_lv, last_updated))
                    for level_str, costs in bdata.get("costs", {}).items():
                        conn.execute("""
                            INSERT OR REPLACE INTO building_costs
                            (city, building, level, wood, wine, marble, glass, sulfur)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            city, building, int(level_str),
                            costs.get("wood", 0), costs.get("wine", 0),
                            costs.get("marble", 0), costs.get("glass", 0),
                            costs.get("sulfur", 0),
                        ))
    finally:
        conn.close()


def save_building_costs(data):
    """Save full building_costs dict to SQLite."""
    init_db()
    _write_building_costs_to_db(data)


def get_building_costs():
    """Return full building_costs dict (same shape as building_costs.json)."""
    init_db()
    conn = _connect()
    try:
        meta_row = conn.execute(
            "SELECT value FROM empire_meta WHERE key = 'costs_last_updated'"
        ).fetchone()
        last_updated = int(meta_row["value"]) if meta_row else 0
        meta_rows = conn.execute(
            "SELECT city, building, current_level FROM building_costs_meta"
        ).fetchall()
        cost_rows = conn.execute(
            "SELECT city, building, level, wood, wine, marble, glass, sulfur FROM building_costs"
        ).fetchall()
    finally:
        conn.close()
    cities = {}
    for row in meta_rows:
        cities.setdefault(row["city"], {})[row["building"]] = {
            "currentLevel": row["current_level"],
            "costs": {},
        }
    for row in cost_rows:
        city, building = row["city"], row["building"]
        if city in cities and building in cities[city]:
            cities[city][building]["costs"][str(row["level"])] = {
                "wood": row["wood"], "wine": row["wine"],
                "marble": row["marble"], "glass": row["glass"], "sulfur": row["sulfur"],
            }
    return {"lastUpdated": last_updated, "cities": cities}


def get_city_building_cost(city, building, level):
    """Return cost dict {wood,wine,marble,glass,sulfur} for one level or None."""
    init_db()
    conn = _connect()
    try:
        row = conn.execute("""
            SELECT wood, wine, marble, glass, sulfur FROM building_costs
            WHERE city = ? AND building = ? AND level = ?
        """, (city, building, level)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {
        "wood": row["wood"], "wine": row["wine"], "marble": row["marble"],
        "glass": row["glass"], "sulfur": row["sulfur"],
    }


def costs_last_updated():
    """Return building costs last_updated timestamp or 0."""
    init_db()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT value FROM empire_meta WHERE key = 'costs_last_updated'"
        ).fetchone()
    finally:
        conn.close()
    return int(row["value"]) if row else 0


def scan_last_updated():
    """Return world scan last_updated timestamp or 0."""
    init_db()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT value FROM empire_meta WHERE key = 'scan_last_updated'"
        ).fetchone()
    finally:
        conn.close()
    return int(row["value"]) if row else 0


def save_scan_timestamp(ts):
    """Persist world scan completion timestamp to empire_meta."""
    init_db()
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO empire_meta (key, value) VALUES ('scan_last_updated', ?)",
                (str(ts),),
            )
    finally:
        conn.close()


# ── Building queue ────────────────────────────────────────────────────────────

def _migrate_queue():
    """Retire the legacy building_queue.json (the queue has lived in the database since May).
    It is no longer imported: "the tables are empty" is not a sign that the migration never
    ran — an emptied queue looks the same — and importing then would bring a months-old
    queue back to life."""
    queue_path = os.path.join(_LOGS_DIR, "building_queue.json")
    if not os.path.exists(queue_path):
        return
    try:
        os.replace(queue_path, queue_path + ".migrated")
    except OSError:
        pass


def _write_queue_to_db(data):
    enabled = data.get("enabled", True)
    queues = data.get("queues", {})
    in_progress = data.get("inProgress", {})
    transport_errors = data.get("transportErrors", {})
    conn = _connect()
    try:
        with conn:
            conn.execute("""
                INSERT OR REPLACE INTO queue_state (key, value) VALUES ('enabled', ?)
            """, ("true" if enabled else "false",))
            conn.execute("DELETE FROM queue_items")
            for city_idx, (city, items) in enumerate(queues.items()):
                for pos, item in enumerate(items):
                    conn.execute("""
                        INSERT INTO queue_items
                        (city, building, target_level, added_at, position, city_order, failed_attempts)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (
                        city, item["building"], item.get("targetLevel", 0),
                        item.get("addedAt", 0), pos, city_idx,
                        item.get("failedAttempts", 0),
                    ))
            conn.execute("DELETE FROM queue_in_progress")
            for city, ip in in_progress.items():
                conn.execute("""
                    INSERT INTO queue_in_progress
                    (city, building, position, from_level, to_level, started_at, eta)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    city, ip.get("building", ""), ip.get("position", 0),
                    ip.get("fromLevel", 0), ip.get("toLevel", 0),
                    ip.get("startedAt", 0), ip.get("eta", 0),
                ))
            conn.execute("DELETE FROM queue_transport_errors")
            for city, err in transport_errors.items():
                conn.execute("""
                    INSERT INTO queue_transport_errors (city, failed_at, origin, resource)
                    VALUES (?, ?, ?, ?)
                """, (city, err.get("failedAt", 0), err.get("origin", ""),
                      err.get("resource", "")))
    finally:
        conn.close()


def _read_queue_from_db():
    conn = _connect()
    try:
        state_rows = conn.execute("SELECT key, value FROM queue_state").fetchall()
        item_rows = conn.execute("""
            SELECT id, city, building, target_level, added_at, position, failed_attempts
            FROM queue_items ORDER BY city_order, position, id
        """).fetchall()
        ip_rows = conn.execute("SELECT * FROM queue_in_progress").fetchall()
        err_rows = conn.execute("SELECT * FROM queue_transport_errors").fetchall()
    finally:
        conn.close()
    state = {r["key"]: r["value"] for r in state_rows}
    enabled = state.get("enabled", "true").lower() == "true"
    queues = {}
    for row in item_rows:
        city = row["city"]
        entry = {"id": row["id"], "building": row["building"],
                 "targetLevel": row["target_level"], "addedAt": row["added_at"]}
        if row["failed_attempts"]:
            entry["failedAttempts"] = row["failed_attempts"]
        queues.setdefault(city, []).append(entry)
    in_progress = {}
    for row in ip_rows:
        in_progress[row["city"]] = {
            "building": row["building"], "position": row["position"],
            "fromLevel": row["from_level"], "toLevel": row["to_level"],
            "startedAt": row["started_at"], "eta": row["eta"],
        }
    transport_errors = {}
    for row in err_rows:
        transport_errors[row["city"]] = {
            "failedAt": row["failed_at"], "origin": row["origin"],
            "resource": row["resource"],
        }
    data = {
        "enabled": enabled,
        "queues": queues,
        "inProgress": in_progress,
        "transportErrors": transport_errors,
    }
    data["_base"] = _queue_base(data)
    return data


# ── Building queue: merge-on-save (P13.12) ─────────────────────────────────────
# The queue is edited as a whole blob by two processes: the bot loads it at the start of a
# pass that takes minutes (one city view after another) and saves at the end; the dashboard
# loads/edits/saves on every click. Saving used to DELETE every row and reinsert the caller's
# copy, so whichever saved last silently erased the other's edits — an item added in the UI
# during a bot pass vanished. load_queue() now attaches a snapshot of what it returned
# ("_base"); save_queue() writes only what the caller actually CHANGED relative to that
# snapshot (rows it removed, fields it edited, rows it added, order it rearranged) and leaves
# everything else — including rows the other process added meanwhile — untouched. A blob
# with no "_base" (built by hand: tests, the legacy JSON migration) is still a full replace.

def _item_sig(item):
    return (item.get("building"), int(item.get("targetLevel", 0) or 0),
            int(item.get("failedAttempts", 0) or 0))


def _ip_sig(ip):
    return (ip.get("building", ""), ip.get("position", 0), ip.get("fromLevel", 0),
            ip.get("toLevel", 0), ip.get("startedAt", 0), ip.get("eta", 0))


def _err_sig(err):
    return (err.get("failedAt", 0), err.get("origin", ""), err.get("resource", ""))


def _queue_base(data):
    """Snapshot of what the caller holds, for save_queue() to diff against."""
    items, order = {}, {}
    for city, lst in (data.get("queues") or {}).items():
        ids = []
        for it in lst:
            if it.get("id") is not None:
                items[it["id"]] = _item_sig(it)
                ids.append(it["id"])
        order[city] = ids
    return {
        "enabled": bool(data.get("enabled", True)),
        "items": items,
        "order": order,
        "inProgress": {c: _ip_sig(v) for c, v in (data.get("inProgress") or {}).items()},
        "transportErrors": {c: _err_sig(v) for c, v in (data.get("transportErrors") or {}).items()},
    }


def _merge_queue_into_db(data, base):
    queues = data.get("queues") or {}
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            enabled = bool(data.get("enabled", True))
            if enabled != base["enabled"]:
                conn.execute("INSERT OR REPLACE INTO queue_state (key, value) VALUES ('enabled', ?)",
                             ("true" if enabled else "false",))

            kept = set()
            for city, lst in queues.items():
                for it in lst:
                    iid = it.get("id")
                    if iid is not None and iid in base["items"]:
                        kept.add(iid)
                        if _item_sig(it) != base["items"][iid]:
                            # No-op if the other process deleted the row meanwhile — a
                            # removed item is not resurrected by a stale edit.
                            conn.execute(
                                "UPDATE queue_items SET building = ?, target_level = ?, "
                                "failed_attempts = ? WHERE id = ?",
                                (it["building"], int(it.get("targetLevel", 0) or 0),
                                 int(it.get("failedAttempts", 0) or 0), iid))
                    elif iid is None:
                        row = conn.execute("SELECT MAX(position), MAX(city_order) FROM queue_items "
                                           "WHERE city = ?", (city,)).fetchone()
                        if row[0] is None:
                            top = conn.execute("SELECT MAX(city_order) FROM queue_items").fetchone()[0]
                            pos, city_order = 0, (0 if top is None else top + 1)
                        else:
                            pos, city_order = row[0] + 1, row[1] or 0
                        cur = conn.execute(
                            "INSERT INTO queue_items (city, building, target_level, added_at, "
                            "position, city_order, failed_attempts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (city, it["building"], int(it.get("targetLevel", 0) or 0),
                             int(it.get("addedAt", 0) or 0), pos, city_order,
                             int(it.get("failedAttempts", 0) or 0)))
                        it["id"] = cur.lastrowid
            removed = [i for i in base["items"] if i not in kept]
            if removed:
                conn.execute("DELETE FROM queue_items WHERE id IN (%s)" % ",".join("?" * len(removed)),
                             removed)

            # Order: rewrite a city's positions only if the caller rearranged the items it knew.
            for city, lst in queues.items():
                now_known = [it["id"] for it in lst if it.get("id") in kept]
                was_known = [i for i in base["order"].get(city, []) if i in kept]
                if now_known == was_known:
                    continue
                wanted = [it["id"] for it in lst if it.get("id") is not None]
                in_db = [r[0] for r in conn.execute(
                    "SELECT id FROM queue_items WHERE city = ? ORDER BY position, id", (city,))]
                seq = [i for i in wanted if i in in_db] + [i for i in in_db if i not in wanted]
                for pos, iid in enumerate(seq):
                    conn.execute("UPDATE queue_items SET position = ? WHERE id = ?", (pos, iid))

            ip_now = data.get("inProgress") or {}
            for city, ip in ip_now.items():
                if base["inProgress"].get(city) != _ip_sig(ip):
                    conn.execute(
                        "INSERT OR REPLACE INTO queue_in_progress "
                        "(city, building, position, from_level, to_level, started_at, eta) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", (city,) + _ip_sig(ip))
            for city in base["inProgress"]:
                if city not in ip_now:
                    conn.execute("DELETE FROM queue_in_progress WHERE city = ?", (city,))

            err_now = data.get("transportErrors") or {}
            for city, err in err_now.items():
                if base["transportErrors"].get(city) != _err_sig(err):
                    conn.execute(
                        "INSERT OR REPLACE INTO queue_transport_errors "
                        "(city, failed_at, origin, resource) VALUES (?, ?, ?, ?)",
                        (city,) + _err_sig(err))
            for city in base["transportErrors"]:
                if city not in err_now:
                    conn.execute("DELETE FROM queue_transport_errors WHERE city = ?", (city,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


def load_queue():
    """Return the queue dict (same shape as the old building_queue.json; items carry their
    row "id") plus the "_base" snapshot save_queue() needs to merge instead of replace."""
    init_db()
    return _read_queue_from_db()


def save_queue(data):
    """Persist the caller's CHANGES to the queue (see the merge note above) and touch a
    sentinel for SSE change detection."""
    init_db()
    base = data.get("_base")
    if isinstance(base, dict):
        _merge_queue_into_db(data, base)
    else:
        _write_queue_to_db(data)
        fresh = _read_queue_from_db()          # hand the new row ids back to the caller
        for city, lst in (data.get("queues") or {}).items():
            for it, row in zip(lst, fresh["queues"].get(city, [])):
                it["id"] = row["id"]
    data["_base"] = _queue_base(data)
    try:
        with open(os.path.join(_LOGS_DIR, ".queue_updated"), "w") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


# ── Daily backup (P6.3) ───────────────────────────────────────────────────────
# Everything that can't be regenerated (farm targets, attack/loot logs, marks,
# history) lives in this one SQLite file inside the shared docker volume; a stray
# `docker volume rm` wipes months of data. A host directory is bind-mounted at
# BACKUP_DIR and gets one online backup per day, rotated.

BACKUP_DIR = os.environ.get("IKABOT_BACKUP_DIR", "/backups")


def backup_db(dest_dir=None, keep=7):
    """Write today's backup of the DB into dest_dir (sqlite3 online-backup API — safe
    while the bot is writing) and prune to the newest `keep` files. Once per day: if
    today's file already exists it is left untouched. Returns the backup path, or None
    when the directory isn't mounted (backups disabled) or the copy fails."""
    dest_dir = dest_dir or BACKUP_DIR
    if not os.path.isdir(dest_dir):
        return None
    dest = os.path.join(dest_dir, "ikabot-%s.db" % time.strftime("%Y%m%d"))
    if os.path.exists(dest):
        _rotate_backups(dest_dir, keep)
        return dest
    init_db()
    try:
        src = _connect()
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    except Exception:
        try:
            if os.path.exists(dest):
                os.remove(dest)          # never leave a half-written backup behind
        except Exception:
            pass
        return None
    _rotate_backups(dest_dir, keep)
    return dest


def _rotate_backups(dest_dir, keep):
    backups = sorted(f for f in os.listdir(dest_dir)
                     if f.startswith("ikabot-") and f.endswith(".db"))
    for old in backups[:-keep]:
        try:
            os.remove(os.path.join(dest_dir, old))
        except Exception:
            pass
