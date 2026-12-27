"""Portable backup and restore utilities for GameHub SQLite databases."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, Optional, Union

from .sqlite_adapter import SQLiteStorage

BACKUP_FORMAT_VERSION = 1
DURABLE_ULTRASONG_KEYS = ('lib', 'lib_game', 'guest')

PathLike = Union[str, Path]


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _maybe_parse_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value


def _serialize_json_field(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value)


def export_sqlite_backup(
    db_path: PathLike,
    ultrasong_db_path: Optional[PathLike] = None,
) -> Dict[str, Any]:
    """Exports durable GameHub tables (and optional UltraSong kv docs) to a JSON-safe dict."""
    db_file = Path(db_path)
    if not db_file.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_file}")

    backup: Dict[str, Any] = {
        'format_version': BACKUP_FORMAT_VERSION,
        'exported_at': datetime.now(timezone.utc).isoformat(),
        'users': [],
        'user_game_saves': [],
        'game_stats': [],
        'maps_penalties': [],
        'ultrasong_kv': {},
    }

    conn = sqlite3.connect(str(db_file), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        if _table_exists(conn, 'users'):
            cols = _table_columns(conn, 'users')
            role_expr = "role" if 'role' in cols else "'user' AS role"
            rows = conn.execute(
                f"SELECT id, username, password_hash, avatar, created_at, last_login, {role_expr} "
                "FROM users ORDER BY id ASC"
            ).fetchall()
            backup['users'] = [dict(r) for r in rows]

        if _table_exists(conn, 'user_game_saves'):
            rows = conn.execute(
                "SELECT user_id, game_id, state_data, updated_at "
                "FROM user_game_saves ORDER BY user_id ASC, game_id ASC"
            ).fetchall()
            backup['user_game_saves'] = [
                {
                    'user_id': r['user_id'],
                    'game_id': r['game_id'],
                    'state_data': _maybe_parse_json(r['state_data']),
                    'updated_at': r['updated_at'],
                }
                for r in rows
            ]

        if _table_exists(conn, 'game_stats'):
            cols = _table_columns(conn, 'game_stats')
            losses_expr = "losses" if 'losses' in cols else "0 AS losses"
            meta_expr = "stats_meta" if 'stats_meta' in cols else "NULL AS stats_meta"
            rows = conn.execute(
                f"SELECT user_id, game_id, games_played, wins, {losses_expr}, high_score, {meta_expr} "
                "FROM game_stats ORDER BY user_id ASC, game_id ASC"
            ).fetchall()
            backup['game_stats'] = [
                {
                    'user_id': r['user_id'],
                    'game_id': r['game_id'],
                    'games_played': r['games_played'],
                    'wins': r['wins'],
                    'losses': r['losses'],
                    'high_score': r['high_score'],
                    'stats_meta': _maybe_parse_json(r['stats_meta']) if r['stats_meta'] is not None else None,
                }
                for r in rows
            ]

        if _table_exists(conn, 'maps_penalties'):
            rows = conn.execute(
                "SELECT identifier, strike_count, blocked_until, is_permanent, last_strike_at, reason "
                "FROM maps_penalties ORDER BY identifier ASC"
            ).fetchall()
            backup['maps_penalties'] = [dict(r) for r in rows]
    finally:
        conn.close()

    if ultrasong_db_path is not None:
        us_file = Path(ultrasong_db_path)
        if us_file.is_file():
            us_conn = sqlite3.connect(str(us_file), timeout=15.0)
            us_conn.row_factory = sqlite3.Row
            try:
                if _table_exists(us_conn, 'kv'):
                    placeholders = ','.join('?' for _ in DURABLE_ULTRASONG_KEYS)
                    rows = us_conn.execute(
                        f"SELECT k, v FROM kv WHERE k IN ({placeholders}) ORDER BY k ASC",
                        DURABLE_ULTRASONG_KEYS,
                    ).fetchall()
                    backup['ultrasong_kv'] = {
                        r['k']: _maybe_parse_json(r['v'])
                        for r in rows
                    }
            finally:
                us_conn.close()

    return backup


def restore_sqlite_backup(
    data: Dict[str, Any],
    db_path: PathLike,
    ultrasong_db_path: Optional[PathLike] = None,
) -> Dict[str, int]:
    """Restores a backup dict into target SQLite database(s), preserving IDs and roles."""
    if not isinstance(data, dict):
        raise ValueError("Backup payload must be a dictionary.")

    version = data.get('format_version', BACKUP_FORMAT_VERSION)
    if version != BACKUP_FORMAT_VERSION:
        raise ValueError(f"Unsupported backup format_version: {version}")

    db_file = Path(db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    # Initialize canonical schema and column migrations (role, losses, stats_meta, etc.)
    SQLiteStorage(db_file)

    users = data.get('users') or []
    saves = data.get('user_game_saves') or []
    stats = data.get('game_stats') or []
    penalties = data.get('maps_penalties') or []
    ultrasong_kv = data.get('ultrasong_kv') or {}

    conn = sqlite3.connect(str(db_file), timeout=15.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        with conn:
            conn.execute("DELETE FROM user_game_saves")
            conn.execute("DELETE FROM game_stats")
            conn.execute("DELETE FROM maps_penalties")
            conn.execute("DELETE FROM users")

            for user in users:
                conn.execute(
                    """
                    INSERT INTO users (id, username, password_hash, avatar, created_at, last_login, role)
                    VALUES (?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), COALESCE(?, CURRENT_TIMESTAMP), ?)
                    """,
                    (
                        user['id'],
                        user['username'],
                        user['password_hash'],
                        user.get('avatar', 'default'),
                        user.get('created_at'),
                        user.get('last_login'),
                        user.get('role', 'user'),
                    ),
                )

            if users and _table_exists(conn, 'sqlite_sequence'):
                max_id = max(int(u['id']) for u in users)
                cur = conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'users'", (max_id,))
                if cur.rowcount == 0:
                    conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('users', ?)", (max_id,))

            for save in saves:
                conn.execute(
                    """
                    INSERT INTO user_game_saves (user_id, game_id, state_data, updated_at)
                    VALUES (?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))
                    """,
                    (
                        save['user_id'],
                        save['game_id'],
                        _serialize_json_field(save['state_data']),
                        save.get('updated_at'),
                    ),
                )

            for stat in stats:
                conn.execute(
                    """
                    INSERT INTO game_stats (user_id, game_id, games_played, wins, losses, high_score, stats_meta)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stat['user_id'],
                        stat['game_id'],
                        stat.get('games_played', 0),
                        stat.get('wins', 0),
                        stat.get('losses', 0),
                        stat.get('high_score', 0),
                        _serialize_json_field(stat.get('stats_meta')),
                    ),
                )

            for penalty in penalties:
                conn.execute(
                    """
                    INSERT INTO maps_penalties
                        (identifier, strike_count, blocked_until, is_permanent, last_strike_at, reason)
                    VALUES (?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), ?)
                    """,
                    (
                        penalty['identifier'],
                        penalty.get('strike_count', 0),
                        penalty.get('blocked_until', 0),
                        int(bool(penalty.get('is_permanent', 0))),
                        penalty.get('last_strike_at'),
                        penalty.get('reason'),
                    ),
                )
    finally:
        conn.close()

    restored_kv = 0
    if ultrasong_db_path is not None:
        us_file = Path(ultrasong_db_path)
        us_file.parent.mkdir(parents=True, exist_ok=True)
        us_conn = sqlite3.connect(str(us_file), timeout=15.0)
        try:
            with us_conn:
                us_conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
                placeholders = ','.join('?' for _ in DURABLE_ULTRASONG_KEYS)
                us_conn.execute(
                    f"DELETE FROM kv WHERE k IN ({placeholders})",
                    DURABLE_ULTRASONG_KEYS,
                )
                for key in DURABLE_ULTRASONG_KEYS:
                    if key in ultrasong_kv:
                        us_conn.execute(
                            "INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)",
                            (key, json.dumps(ultrasong_kv[key])),
                        )
                        restored_kv += 1
        finally:
            us_conn.close()

    return {
        'users': len(users),
        'user_game_saves': len(saves),
        'game_stats': len(stats),
        'maps_penalties': len(penalties),
        'ultrasong_kv': restored_kv,
    }
