"""Tests for disposable SQLite backup/restore and backend deployment hygiene."""
import json
import sqlite3

from werkzeug.middleware.proxy_fix import ProxyFix

import config
import flask_app
from games.multiplayer.song_guesser import logic as song_logic
from storage.backup import export_sqlite_backup, restore_sqlite_backup
from storage.sqlite_adapter import SQLiteStorage


def _seed_ultrasong_db(path):
    conn = sqlite3.connect(str(path))
    with conn:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?)",
            ("lib", json.dumps({"version": 12, "files": 420, "bytes": 987654, "size": 3210, "kind": "lib"})),
        )
        conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?)",
            ("lib_game", json.dumps({"version": 3, "files": 18, "bytes": 55500, "size": 900, "kind": "game"})),
        )
        conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?)",
            ("guest", json.dumps({"code": "AbCd1234", "created": 1700000000.0})),
        )
        # Transient state that must NOT be part of durable backup
        conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?)",
            ("pc", json.dumps({"seen": 1700000005.0, "jobs": [{"id": 1}]})),
        )
    conn.close()


def test_sqlite_backup_and_restore_round_trip(tmp_path):
    src_db = tmp_path / "src_gamehub.db"
    src_us = tmp_path / "src_ultrasong.db"
    dst_db = tmp_path / "dst_gamehub.db"
    dst_us = tmp_path / "dst_ultrasong.db"

    src_storage = SQLiteStorage(src_db)
    admin_id = src_storage.create_user("Alice", "hash_alice", avatar="crown")
    user_id = src_storage.create_user("Bob", "hash_bob", avatar="fox")

    # Promote Alice to admin directly (matching set_role.py behavior)
    with sqlite3.connect(str(src_db)) as conn:
        conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (admin_id,))
        conn.execute(
            "UPDATE game_stats SET stats_meta = ? WHERE 1 = 0",
            (json.dumps({}),),
        )

    src_storage.save_game_state(admin_id, "nexus_dex", {"caught": [1, 4, 7], "badges": 8})
    src_storage.save_game_state(user_id, "pokemon_tower", {"wave": 15, "gold": 450})

    src_storage.update_stats(admin_id, "connect_four", games_played=5, wins=4, losses=1, high_score=40)
    src_storage.update_stats(user_id, "geo_bingo", games_played=3, wins=1, losses=2, high_score=250)
    with sqlite3.connect(str(src_db)) as conn:
        conn.execute(
            "UPDATE game_stats SET stats_meta = ? WHERE user_id = ? AND game_id = ?",
            (json.dumps({"streak": 3}), admin_id, "connect_four"),
        )

    src_storage.record_maps_penalty_strike("Bob", "203.0.113.9", reason="excessive_reloads")
    _seed_ultrasong_db(src_us)

    # Export and verify JSON round-trip
    exported = export_sqlite_backup(src_db, src_us)
    serialized = json.dumps(exported)
    reloaded = json.loads(serialized)

    assert reloaded["format_version"] == 1
    assert [u["username"] for u in reloaded["users"]] == ["Alice", "Bob"]
    assert reloaded["users"][0]["role"] == "admin"
    assert reloaded["users"][1]["role"] == "user"
    assert set(reloaded["ultrasong_kv"].keys()) == {"lib", "lib_game", "guest"}
    assert "pc" not in reloaded["ultrasong_kv"]

    # Restore into completely fresh disposable databases
    counts = restore_sqlite_backup(reloaded, dst_db, dst_us)
    assert counts == {
        "users": 2,
        "user_game_saves": 2,
        "game_stats": 2,
        "maps_penalties": 2,  # user:bob + ip:203.0.113.9
        "ultrasong_kv": 3,
    }

    dst_storage = SQLiteStorage(dst_db)
    restored_alice = dst_storage.get_user_by_id(admin_id)
    restored_bob = dst_storage.get_user_by_username("bob")
    assert restored_alice["username"] == "Alice"
    assert restored_alice["role"] == "admin"
    assert restored_alice["avatar"] == "crown"
    assert restored_bob["id"] == user_id
    assert restored_bob["role"] == "user"

    assert dst_storage.load_game_state(admin_id, "nexus_dex") == {"caught": [1, 4, 7], "badges": 8}
    assert dst_storage.load_game_state(user_id, "pokemon_tower") == {"wave": 15, "gold": 450}

    alice_stats = dst_storage.get_stats(admin_id, "connect_four")
    assert alice_stats["wins"] == 4
    assert alice_stats["losses"] == 1
    assert json.loads(alice_stats["stats_meta"]) == {"streak": 3}

    penalty = dst_storage.check_maps_penalty("Bob", "203.0.113.9")
    assert penalty["blocked"] is True
    assert penalty["strike_count"] == 1

    # Verify new users continue cleanly after restored IDs
    charlie_id = dst_storage.create_user("Charlie", "hash_charlie")
    assert charlie_id > max(admin_id, user_id)

    # Verify UltraSong durable kv restored cleanly
    with sqlite3.connect(str(dst_us)) as conn:
        rows = dict(conn.execute("SELECT k, v FROM kv").fetchall())
    assert set(rows.keys()) == {"lib", "lib_game", "guest"}
    assert json.loads(rows["lib"])["version"] == 12
    assert json.loads(rows["lib_game"])["version"] == 3
    assert json.loads(rows["guest"])["code"] == "AbCd1234"


def test_pythonanywhere_detection_avoids_container_false_positives():
    # Generic Linux container with /home and /var/www must NOT trigger PythonAnywhere proxy
    assert config.detect_pythonanywhere(
        env={},
        path_exists=lambda p: p in ("/home", "/var/www"),
    ) is False

    # Cloud Run (K_SERVICE) must always be False even if marker paths exist
    assert config.detect_pythonanywhere(
        env={"K_SERVICE": "gamehub", "PYTHONANYWHERE_DOMAIN": "pythonanywhere.com"},
        path_exists=lambda p: True,
    ) is False

    # Genuine PythonAnywhere markers still return True
    assert config.detect_pythonanywhere(
        env={"PYTHONANYWHERE_DOMAIN": "pythonanywhere.com"},
        path_exists=lambda p: False,
    ) is True
    assert config.detect_pythonanywhere(
        env={},
        path_exists=lambda p: p == "/home/gameshub",
    ) is True


def test_bundled_data_dir_and_proxy_and_static_cache():
    assert config.BUNDLED_DATA_DIR == config.BASE_DIR / "data"
    assert song_logic.DATA_FILE == str(config.BUNDLED_DATA_DIR / "song_data.json")
    assert isinstance(flask_app.app.wsgi_app, ProxyFix)

    assert flask_app._static_max_age("sprites/pikachu.png") == 86400
    assert flask_app._static_max_age("nexus_dex/EncounterData.json") == 86400
    assert flask_app._static_max_age("common/sdk.js") is None
    assert flask_app._static_max_age("common/theme.css") is None

    client = flask_app.app.test_client()
    resp = client.get(
        "/static/common/sdk.js",
        headers={"X-Forwarded-For": "198.51.100.7", "X-Forwarded-Proto": "https"},
    )
    assert resp.status_code == 200
    assert "max-age=86400" not in (resp.headers.get("Cache-Control") or "")
