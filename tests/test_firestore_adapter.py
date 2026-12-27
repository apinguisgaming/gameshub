"""Unit tests for the zero-native-dependency Firestore REST storage adapter."""
import copy
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import pytest

import storage as storage_pkg
from storage.base import OptimisticLockError
from storage.firestore_adapter import (
    FirestoreStorage,
    METADATA_PROJECT_URL,
    METADATA_TOKEN_URL,
    _from_firestore_value,
)


class FakeFirestoreTransport:
    """In-memory fake Firestore REST API v1 + GCP Metadata Server transport."""

    def __init__(self, project_id: str = "test-project", token_expires_in: int = 3600):
        self.project_id = project_id
        self.token_expires_in = token_expires_in
        self.token_calls = 0
        self.project_calls = 0
        self.requests: List[Dict[str, Any]] = []

        # docs[(collection, doc_id)] = {"fields": {...}, "rev": int}
        self.docs: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._rev = 0
        self._tx_seq = 0
        self._txs: Dict[str, Dict[str, Any]] = {}
        self.fail_next_commits: int = 0

    def _next_rev(self) -> int:
        self._rev += 1
        return self._rev

    def _parse_doc_key(self, full_name: str) -> Tuple[str, str]:
        marker = "/documents/"
        idx = full_name.index(marker)
        rel = full_name[idx + len(marker):]
        col, doc_id = rel.split("/", 1)
        return col, urllib.parse.unquote(doc_id)

    def _make_doc_response(self, col: str, doc_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "name": f"projects/{self.project_id}/databases/(default)/documents/{col}/{doc_id}",
            "fields": copy.deepcopy(fields),
        }

    def __call__(
        self,
        method: str,
        url: str,
        body: Optional[Dict[str, Any]],
        headers: Dict[str, str],
    ) -> Tuple[int, Any]:
        self.requests.append({
            "method": method,
            "url": url,
            "body": copy.deepcopy(body),
            "headers": dict(headers),
        })

        # Metadata server endpoints
        if url == METADATA_TOKEN_URL:
            if headers.get("Metadata-Flavor") != "Google":
                return 403, {"error": "Missing Metadata-Flavor header"}
            self.token_calls += 1
            return 200, {
                "access_token": f"fake-token-{self.token_calls}",
                "expires_in": self.token_expires_in,
                "token_type": "Bearer",
            }
        if url == METADATA_PROJECT_URL:
            if headers.get("Metadata-Flavor") != "Google":
                return 403, "Missing Metadata-Flavor"
            self.project_calls += 1
            return 200, self.project_id

        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # RPC endpoints (:beginTransaction, :commit, :rollback, :runQuery)
        if path.endswith(":beginTransaction") and method == "POST":
            self._tx_seq += 1
            tx_id = f"tx-{self._tx_seq}"
            self._txs[tx_id] = {"reads": {}, "active": True}
            return 200, {"transaction": tx_id}

        if path.endswith(":rollback") and method == "POST":
            tx_id = (body or {}).get("transaction")
            if tx_id in self._txs:
                self._txs[tx_id]["active"] = False
            return 200, {}

        if path.endswith(":commit") and method == "POST":
            return self._handle_commit(body or {})

        if path.endswith(":runQuery") and method == "POST":
            return self._handle_run_query(body or {})

        # Document CRUD
        col, doc_id = self._parse_doc_key(path)
        key = (col, doc_id)

        if method == "GET":
            tx_id = qs.get("transaction", [None])[0]
            rec = self.docs.get(key)
            if tx_id and tx_id in self._txs:
                self._txs[tx_id]["reads"][key] = rec["rev"] if rec else 0
            if rec is None:
                return 404, {"error": {"code": 404, "status": "NOT_FOUND"}}
            return 200, self._make_doc_response(col, doc_id, rec["fields"])

        if method == "PATCH":
            req_exists = qs.get("currentDocument.exists", [None])[0]
            rec = self.docs.get(key)
            if req_exists == "true" and rec is None:
                return 404, {"error": {"code": 404, "status": "NOT_FOUND"}}
            if req_exists == "false" and rec is not None:
                return 409, {"error": {"code": 409, "status": "ALREADY_EXISTS"}}

            new_fields = copy.deepcopy((body or {}).get("fields", {}))
            mask = qs.get("updateMask.fieldPaths")
            if mask and rec is not None:
                merged = copy.deepcopy(rec["fields"])
                for field_path in mask:
                    if field_path in new_fields:
                        merged[field_path] = new_fields[field_path]
                final_fields = merged
            else:
                final_fields = new_fields

            self.docs[key] = {"fields": final_fields, "rev": self._next_rev()}
            return 200, self._make_doc_response(col, doc_id, final_fields)

        if method == "DELETE":
            self.docs.pop(key, None)
            return 200, {}

        return 400, {"error": f"Unhandled {method} {url}"}

    def _handle_commit(self, body: Dict[str, Any]) -> Tuple[int, Any]:
        tx_id = body.get("transaction")
        writes = body.get("writes", [])

        if self.fail_next_commits > 0:
            self.fail_next_commits -= 1
            if tx_id in self._txs:
                self._txs[tx_id]["active"] = False
            return 409, {"error": {"code": 409, "status": "ABORTED"}}

        if tx_id:
            tx = self._txs.get(tx_id)
            if not tx or not tx["active"]:
                return 400, {"error": "Invalid transaction"}
            for key, seen_rev in tx["reads"].items():
                curr = self.docs.get(key)
                curr_rev = curr["rev"] if curr else 0
                if curr_rev != seen_rev:
                    tx["active"] = False
                    return 409, {"error": {"code": 409, "status": "ABORTED"}}

        # Validate preconditions first for atomicity
        for w in writes:
            pre = w.get("currentDocument")
            if not pre:
                continue
            target_name = w["update"]["name"] if "update" in w else w.get("delete", "")
            key = self._parse_doc_key(target_name)
            exists = key in self.docs
            if pre.get("exists") is True and not exists:
                return 404, {"error": {"code": 404, "status": "NOT_FOUND"}}
            if pre.get("exists") is False and exists:
                return 409, {"error": {"code": 409, "status": "ALREADY_EXISTS"}}

        # Apply all writes atomically
        for w in writes:
            if "update" in w:
                upd = w["update"]
                key = self._parse_doc_key(upd["name"])
                self.docs[key] = {
                    "fields": copy.deepcopy(upd.get("fields", {})),
                    "rev": self._next_rev(),
                }
            elif "delete" in w:
                key = self._parse_doc_key(w["delete"])
                self.docs.pop(key, None)

        if tx_id in self._txs:
            self._txs[tx_id]["active"] = False
        return 200, {"writeResults": [{} for _ in writes]}

    def _eval_filter(self, decoded: Dict[str, Any], flt: Dict[str, Any]) -> bool:
        if "fieldFilter" in flt:
            ff = flt["fieldFilter"]
            field = ff["field"]["fieldPath"]
            op = ff["op"]
            expected = _from_firestore_value(ff["value"])
            actual = decoded.get(field)
            if op == "EQUAL":
                return actual == expected
            if op == "LESS_THAN":
                return actual is not None and actual < expected
            if op == "LESS_THAN_OR_EQUAL":
                return actual is not None and actual <= expected
            if op == "GREATER_THAN":
                return actual is not None and actual > expected
            if op == "GREATER_THAN_OR_EQUAL":
                return actual is not None and actual >= expected
            raise ValueError(f"Unsupported filter op: {op}")
        if "compositeFilter" in flt:
            cf = flt["compositeFilter"]
            subs = cf.get("filters", [])
            if cf.get("op") == "AND":
                return all(self._eval_filter(decoded, s) for s in subs)
        return True

    def _handle_run_query(self, body: Dict[str, Any]) -> Tuple[int, Any]:
        sq = body.get("structuredQuery", {})
        col = sq["from"][0]["collectionId"]
        where = sq.get("where")
        order_by = sq.get("orderBy", [])
        limit = sq.get("limit")

        matched: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
        for (c, doc_id), rec in self.docs.items():
            if c != col:
                continue
            decoded = {k: _from_firestore_value(v) for k, v in rec["fields"].items()}
            if where and not self._eval_filter(decoded, where):
                continue
            matched.append((doc_id, rec["fields"], decoded))

        for spec in reversed(order_by):
            field = spec["field"]["fieldPath"]
            desc = spec.get("direction", "ASCENDING") == "DESCENDING"
            matched.sort(key=lambda item: (item[2].get(field) is None, item[2].get(field, 0)), reverse=desc)

        if limit is not None:
            matched = matched[: int(limit)]

        if not matched:
            return 200, [{"readTime": "2026-01-01T00:00:00Z"}]
        return 200, [
            {"document": self._make_doc_response(col, doc_id, fields)}
            for doc_id, fields, _ in matched
        ]


@pytest.fixture
def transport():
    return FakeFirestoreTransport(project_id="gamehub-test")


@pytest.fixture
def fs(transport):
    return FirestoreStorage(
        project_id="gamehub-test",
        emulator_host="",
        requester=transport,
    )


# --- 1. Auth, Metadata Server & Emulator Mode ---
def test_metadata_auth_and_project_resolution():
    transport = FakeFirestoreTransport(project_id="meta-proj", token_expires_in=3600)
    store = FirestoreStorage(project_id="", emulator_host="", requester=transport)

    store.set_doc("misc", "k1", {"hello": "world"})
    store.get_doc("misc", "k1")

    assert transport.project_calls == 1
    assert transport.token_calls == 1  # cached across both requests
    firestore_reqs = [r for r in transport.requests if "firestore.googleapis.com" in r["url"]]
    assert len(firestore_reqs) == 2
    assert firestore_reqs[0]["headers"]["Authorization"] == "Bearer fake-token-1"


def test_metadata_token_refreshes_near_expiry():
    transport = FakeFirestoreTransport(project_id="meta-proj", token_expires_in=30)
    store = FirestoreStorage(project_id="meta-proj", emulator_host="", requester=transport)

    store.set_doc("misc", "k1", {"v": 1})
    store.get_doc("misc", "k1")
    # expires_in=30 is within the 60s refresh buffer, so second request refreshes token
    assert transport.token_calls == 2


def test_emulator_mode_omits_auth_header():
    transport = FakeFirestoreTransport(project_id="demo-gamehub")
    store = FirestoreStorage(
        project_id="",
        emulator_host="127.0.0.1:8080",
        requester=transport,
    )

    store.set_doc("misc", "k1", {"v": 42})
    assert store.get_doc("misc", "k1") == {"v": 42}
    assert transport.token_calls == 0
    assert transport.project_calls == 0
    assert all("Authorization" not in r["headers"] for r in transport.requests)
    assert all(r["url"].startswith("http://127.0.0.1:8080/v1/") for r in transport.requests)


# --- 2. Generic Docs, System Config & Secret Key ---
def test_generic_doc_crud_and_system_config(fs):
    assert fs.get_doc("ultrasong_data", "songs") is None
    fs.set_doc("ultrasong_data", "songs", {"count": 3, "items": ["a", "b", "c"], "active": True})
    loaded = fs.get_doc("ultrasong_data", "songs")
    assert loaded == {"count": 3, "items": ["a", "b", "c"], "active": True}

    fs.delete_doc("ultrasong_data", "songs")
    assert fs.get_doc("ultrasong_data", "songs") is None
    assert fs.get_system_config("missing") == {}


def test_get_or_create_secret_key_atomic_and_idempotent(fs, transport):
    # Pre-seed another config field to ensure secret_key creation merges cleanly
    fs.set_doc("system_config", "app", {"env": "prod"})
    transport.fail_next_commits = 1  # force one 409 retry

    key1 = fs.get_or_create_secret_key()
    assert isinstance(key1, str) and len(key1) == 64

    key2 = fs.get_or_create_secret_key()
    assert key2 == key1

    cfg = fs.get_system_config("app")
    assert cfg["secret_key"] == key1
    assert cfg["env"] == "prod"


# --- 3. Users, Case-Insensitive Lookup & Roles ---
def test_users_autoincrement_lookup_and_roles(fs):
    uid1 = fs.create_user("Alice", "hash_a", avatar="fox")
    uid2 = fs.create_user("Bob", "hash_b", avatar="owl")
    assert uid1 == 1
    assert uid2 == 2

    # Case-insensitive lookup
    alice = fs.get_user_by_username("aLiCe")
    assert alice is not None
    assert alice["id"] == 1
    assert alice["username"] == "Alice"
    assert alice["avatar"] == "fox"
    assert alice["role"] == "user"

    # Duplicate username rejected case-insensitively
    with pytest.raises(ValueError):
        fs.create_user("ALICE", "hash_dup")

    # update_user updates allowed fields and username_lower, ignores role
    fs.update_user(uid1, username="AlicePrime", avatar="crown", role="admin")
    updated = fs.get_user_by_id(uid1)
    assert updated["username"] == "AlicePrime"
    assert updated["avatar"] == "crown"
    assert updated["role"] == "user"
    assert fs.get_user_by_username("aliceprime")["id"] == uid1

    # set_user_role helper
    assert fs.set_user_role("ALICEPRIME", "admin") is True
    assert fs.get_user_by_id(uid1)["role"] == "admin"
    assert fs.set_user_role("nobody", "admin") is False


# --- 4. Sessions & Expiration Cleanup ---
def test_sessions_lifecycle_and_cleanup(fs):
    uid = fs.create_user("SessionUser", "hash")
    t1 = fs.create_session_token(uid)
    t2 = fs.create_session_token(uid)

    user = fs.get_user_by_token(t1)
    assert user is not None and user["id"] == uid

    # Age t1 beyond 30 days
    doc = fs.get_doc("user_sessions", t1)
    doc["created_at_ts"] = time.time() - (31 * 86400)
    fs.set_doc("user_sessions", t1, doc)

    removed = fs.cleanup_expired_sessions(max_age_days=30)
    assert removed == 1
    assert fs.get_user_by_token(t1) is None
    assert fs.get_user_by_token(t2)["id"] == uid

    fs.delete_session_token(t2)
    assert fs.get_user_by_token(t2) is None


# --- 5. Personal Game Saves ---
def test_personal_game_saves_nested_structures(fs):
    uid = fs.create_user("Saver", "hash")
    assert fs.load_game_state(uid, "tetris") is None

    # 2D nested array (Firestore forbids raw nested arrays, JSON string handles it cleanly)
    payload = {"grid": [[0, 1], [1, 0]], "score": 1250, "meta": {"level": 4}}
    fs.save_game_state(uid, "tetris", payload)
    assert fs.load_game_state(uid, "tetris") == payload


# --- 6. Multiplayer Lobbies, Optimistic Locking & Atomic Stats ---
def test_lobby_optimistic_locking_and_atomic_stats(fs, transport):
    u1 = fs.create_user("HostPlayer", "h1", avatar="knight")
    u2 = fs.create_user("GuestPlayer", "h2", avatar="mage")

    fs.save_lobby(
        game_id="tictactoe",
        room_code="ab12",
        state={"players": ["HostPlayer", "GuestPlayer"], "turn": 0},
        host_user_id=u1,
        player_count=2,
        status="playing",
    )

    state, ver = fs.load_versioned_lobby("tictactoe", "AB12")
    assert ver == 1
    assert state["turn"] == 0

    lobbies = fs.list_lobbies("tictactoe")
    assert len(lobbies) == 1
    assert lobbies[0]["room_code"] == "AB12"
    assert lobbies[0]["host_username"] == "HostPlayer"
    assert lobbies[0]["host_avatar"] == "knight"
    assert fs.find_player_room("tictactoe", "GuestPlayer") == "AB12"

    # Matching expected_version + atomic stats in SAME transaction
    commit_count_before = sum(1 for r in transport.requests if r["url"].endswith(":commit"))
    fs.save_lobby(
        game_id="tictactoe",
        room_code="AB12",
        state={"players": ["HostPlayer", "GuestPlayer"], "turn": 1, "winner": "HostPlayer"},
        player_count=2,
        status="finished",
        expected_version=1,
        stats=[
            {"user_id": u1, "game_id": "tictactoe", "games_played": 1, "wins": 1, "high_score": 100},
            {"user_id": u2, "game_id": "tictactoe", "games_played": 1, "losses": 1, "high_score": 40},
        ],
    )
    commit_count_after = sum(1 for r in transport.requests if r["url"].endswith(":commit"))
    assert commit_count_after == commit_count_before + 1  # single atomic commit!

    # Verify lobby version incremented and host metadata preserved
    state2, ver2 = fs.load_versioned_lobby("tictactoe", "AB12")
    assert ver2 == 2
    assert state2["winner"] == "HostPlayer"
    assert fs.list_lobbies("tictactoe")[0]["host_username"] == "HostPlayer"

    # Verify stats applied atomically
    s1 = fs.get_stats(u1, "tictactoe")
    s2 = fs.get_stats(u2, "tictactoe")
    assert s1["wins"] == 1 and s1["games_played"] == 1 and s1["high_score"] == 100
    assert s1["username"] == "HostPlayer" and s1["avatar"] == "knight"
    assert s2["losses"] == 1 and s2["high_score"] == 40

    # Stale expected_version must raise OptimisticLockError and NOT modify stats
    with pytest.raises(OptimisticLockError):
        fs.save_lobby(
            game_id="tictactoe",
            room_code="AB12",
            state={"players": ["HostPlayer"], "turn": 99},
            expected_version=1,
            stats=[{"user_id": u1, "game_id": "tictactoe", "wins": 99}],
        )
    assert fs.get_stats(u1, "tictactoe")["wins"] == 1
    assert fs.load_versioned_lobby("tictactoe", "AB12")[1] == 2

    # delete_lobby optimistic locking
    with pytest.raises(OptimisticLockError):
        fs.delete_lobby("tictactoe", "AB12", expected_version=1)
    assert fs.load_lobby("tictactoe", "AB12") is not None

    fs.upsert_heartbeat("tictactoe", "AB12", "HostPlayer", time.time())
    fs.delete_lobby("tictactoe", "AB12", expected_version=2)
    assert fs.load_lobby("tictactoe", "AB12") is None
    assert fs.get_room_heartbeats("tictactoe", "AB12") == {}


def test_cleanup_inactive_lobbies_respects_heartbeats(fs):
    fs.save_lobby("chess", "STALE", {"players": ["A"]}, player_count=1)
    fs.save_lobby("chess", "ALIVE", {"players": ["B"]}, player_count=1)

    # Backdate both lobbies past 300s idle threshold
    for code in ("STALE", "ALIVE"):
        doc = fs.get_doc("game_lobbies", f"chess_{code}")
        doc["updated_at_ts"] = time.time() - 600
        fs.set_doc("game_lobbies", f"chess_{code}", doc)

    # Give ALIVE a fresh heartbeat
    fs.upsert_heartbeat("chess", "ALIVE", "B", time.time())

    deleted = fs.cleanup_inactive_lobbies(max_idle_seconds=300)
    assert deleted == 1
    assert fs.load_lobby("chess", "STALE") is None
    assert fs.load_lobby("chess", "ALIVE") is not None


# --- 7. Leaderboards & Stats ---
def test_leaderboard_ordering_and_metrics(fs, transport):
    u1 = fs.create_user("Alpha", "h", avatar="a1")
    u2 = fs.create_user("Beta", "h", avatar="a2")
    u3 = fs.create_user("Gamma", "h", avatar="a3")

    fs.update_stats(u1, "snake", games_played=5, wins=2, high_score=900)
    fs.update_stats(u2, "snake", games_played=3, wins=7, high_score=300)
    fs.update_stats(u3, "snake", games_played=8, wins=4, high_score=600)
    # Lower high_score should not overwrite higher existing high_score
    fs.update_stats(u1, "snake", games_played=1, high_score=200)

    assert fs.get_stats(u1, "snake")["high_score"] == 900
    assert fs.get_stats(u1, "snake")["games_played"] == 6

    by_wins = fs.get_leaderboard("snake", metric="wins", limit=2)
    assert [r["username"] for r in by_wins] == ["Beta", "Gamma"]
    assert by_wins[0]["avatar"] == "a2"

    by_score = fs.get_leaderboard("snake", metric="high_score", limit=10)
    assert [r["username"] for r in by_score] == ["Alpha", "Gamma", "Beta"]

    # Verify runQuery included orderBy DESCENDING
    query_reqs = [r for r in transport.requests if r["url"].endswith(":runQuery")]
    last_sq = query_reqs[-1]["body"]["structuredQuery"]
    assert last_sq["orderBy"] == [{"field": {"fieldPath": "high_score"}, "direction": "DESCENDING"}]


# --- 8. Quota-Saving In-Memory Stores (Zero Firestore Writes) ---
def test_in_memory_heartbeats_and_rate_limits_use_zero_firestore_calls(fs, transport):
    initial_calls = len(transport.requests)

    now = time.time()
    fs.upsert_heartbeat("impostor", "rm01", "Alice", now)
    fs.upsert_heartbeat("impostor", "RM01", "Bob", now - 400)
    assert fs.get_room_heartbeats("impostor", "RM01") == {"Alice": now, "Bob": now - 400}
    assert fs.has_active_heartbeats("impostor", "RM01", max_age_seconds=300) is True

    fs.delete_heartbeat("impostor", "RM01", "Alice")
    assert fs.has_active_heartbeats("impostor", "RM01", max_age_seconds=300) is False
    fs.delete_room_heartbeats("impostor", "RM01")
    assert fs.get_room_heartbeats("impostor", "RM01") == {}

    # Failed login rate limiting
    fs.record_failed_login("10.0.0.1")
    fs.record_failed_login("10.0.0.1")
    assert fs.count_recent_failures("10.0.0.1", window_seconds=60.0) == 2
    fs.clear_failed_logins("10.0.0.1")
    assert fs.count_recent_failures("10.0.0.1", window_seconds=60.0) == 0

    # Maps logs bounded ring buffer (maxlen=500) + recent activity
    for i in range(505):
        rec_id = fs.log_maps_request(
            username="GeoUser" if i % 2 == 0 else "OtherUser",
            ip_address="192.168.1.5",
            page="/geobingo",
            action="maps_sdk_init" if i >= 502 else "map_load",
            details={"idx": i},
        )
    assert rec_id == 505
    all_logs = fs.get_maps_logs(limit=600)
    assert len(all_logs) == 500
    assert all_logs[0]["id"] == 505  # newest first
    assert all_logs[-1]["id"] == 6

    filtered = fs.get_maps_logs(limit=10, username="geouser")
    assert len(filtered) == 10
    assert all(row["username"] == "GeoUser" for row in filtered)

    activity = fs.count_recent_maps_activity("GeoUser", "192.168.1.5", window_seconds=300)
    assert activity["sdk_inits"] == 3
    assert activity["total_requests"] == 500

    # Zero Firestore HTTP calls for all of the above!
    assert len(transport.requests) == initial_calls


# --- 9. Maps Penalties (Persisted in Firestore) ---
def test_maps_penalties_escalation_and_cascade_protection(fs):
    assert fs.check_maps_penalty("Spammer", "203.0.113.7")["blocked"] is False

    # Log activity before strike 1
    fs.log_maps_request("Spammer", "203.0.113.7", "/geobingo", action="maps_sdk_init")
    fs.log_maps_request("Spammer", "203.0.113.7", "/geobingo", action="maps_sdk_init")

    s1 = fs.record_maps_penalty_strike("Spammer", "203.0.113.7", reason="spam1")
    assert s1["strike_count"] == 1
    assert s1["duration_seconds"] == 60
    assert s1["is_permanent"] is False

    p1 = fs.check_maps_penalty("spammer", "203.0.113.7")
    assert p1["blocked"] is True
    assert p1["strike_count"] == 1
    assert p1["last_strike_at"] is not None

    # Cascade protection: requests before last_strike_at are excluded
    act_after = fs.count_recent_maps_activity(
        "Spammer", "203.0.113.7", after_timestamp=p1["last_strike_at"], window_seconds=300
    )
    assert act_after == {"sdk_inits": 0, "total_requests": 0}

    # Escalate through strikes 2, 3, and 4 (permanent)
    s2 = fs.record_maps_penalty_strike("Spammer", "203.0.113.7", reason="spam2")
    assert s2["strike_count"] == 2 and s2["duration_seconds"] == 300

    s3 = fs.record_maps_penalty_strike("Spammer", "203.0.113.7", reason="spam3")
    assert s3["strike_count"] == 3 and s3["duration_seconds"] == 3600

    s4 = fs.record_maps_penalty_strike("Spammer", "203.0.113.7", reason="spam4")
    assert s4["strike_count"] == 4 and s4["is_permanent"] is True and s4["duration_seconds"] == -1

    # Different username from same IP is also permanently blocked
    p_ip = fs.check_maps_penalty("AltAccount", "203.0.113.7")
    assert p_ip["blocked"] is True and p_ip["is_permanent"] is True


# --- 10. Storage Factory Wiring ---
def test_storage_factory_selects_firestore(monkeypatch):
    monkeypatch.setattr(storage_pkg, "_storage_instance", None)
    monkeypatch.setattr(storage_pkg, "STORAGE_BACKEND", "firestore")
    inst = storage_pkg.get_storage()
    assert isinstance(inst, FirestoreStorage)

    monkeypatch.setattr(storage_pkg, "_storage_instance", None)
    monkeypatch.setattr(storage_pkg, "STORAGE_BACKEND", "unknown_db")
    with pytest.raises(ValueError):
        storage_pkg.get_storage()
    monkeypatch.setattr(storage_pkg, "_storage_instance", None)


# --- 11. Lobby Cache, Coalesced Write-Through & Keep-Alive Pool ---
def test_lobby_cache_eliminates_redundant_gets_and_deep_copies():
    transport = FakeFirestoreTransport()
    store = FirestoreStorage(project_id="demo-test", requester=transport)
    uid = store.create_user("CacheHost", "pw")

    store.save_lobby(
        "connect_four", "CACH", {"players": ["CacheHost"], "board": [1, 2]},
        host_user_id=uid, player_count=1, status="lobby",
    )
    calls_before = len(transport.requests)

    s1, v1 = store.load_versioned_lobby("connect_four", "CACH")
    s1["board"].append(999)  # caller mutation must not leak into cache
    s2, v2 = store.load_versioned_lobby("connect_four", "CACH")
    store.touch_lobby("connect_four", "CACH")

    assert v1 == 1 and v2 == 1
    assert s2["board"] == [1, 2]
    assert len(transport.requests) == calls_before


def test_lobby_stats_commit_failure_rolls_back_cache():
    transport = FakeFirestoreTransport()
    store = FirestoreStorage(project_id="demo-test", requester=transport)
    uid = store.create_user("RollbackUser", "pw")

    store.save_lobby(
        "connect_four", "RBAK", {"players": ["RollbackUser"], "turn": 1},
        host_user_id=uid, player_count=1, status="playing",
    )
    # Conflict on stale expected_version
    with pytest.raises(OptimisticLockError):
        store.save_lobby(
            "connect_four", "RBAK", {"players": ["RollbackUser"], "turn": 9},
            expected_version=99,
        )

    # Force Firestore commit failure on stats write and verify cache rolls back to version 1
    orig_commit = store._commit_transaction
    store._commit_transaction = lambda tx_id, writes: (500, {"error": "boom"})
    try:
        with pytest.raises(RuntimeError):
            store.save_lobby(
                "connect_four", "RBAK", {"players": ["RollbackUser"], "turn": 2},
                player_count=1, status="finished", expected_version=1,
                stats=[{"user_id": uid, "game_id": "connect_four", "wins": 1}],
            )
    finally:
        store._commit_transaction = orig_commit

    st, ver = store.load_versioned_lobby("connect_four", "RBAK")
    assert ver == 1
    assert st["turn"] == 1


def test_async_coalesced_lobby_writes_merge_rapid_updates():
    import time as _time

    transport = FakeFirestoreTransport()
    store = FirestoreStorage(
        project_id="demo-test", requester=transport, sync_lobby_writes=False,
    )
    uid = store.create_user("BurstHost", "pw")
    # Seed user lookup before measuring lobby writes
    store.get_user_by_id(uid)
    calls_before = len(transport.requests)

    for i in range(1, 6):
        store.save_lobby(
            "secret_hitler", "BRST", {"players": ["BurstHost"], "step": i},
            host_user_id=uid, player_count=1, status="lobby",
            expected_version=None if i == 1 else i - 1,
        )

    # In-memory cache already has step 5 immediately
    st, ver = store.load_versioned_lobby("secret_hitler", "BRST")
    assert ver == 5 and st["step"] == 5

    # Wait briefly for daemon coalescing writer thread to flush
    deadline = _time.time() + 2.0
    while store._pending_lobby_writes and _time.time() < deadline:
        _time.sleep(0.02)
    store.flush_lobby_writes()

    lobby_writes = [
        c for c in transport.requests[calls_before:]
        if "game_lobbies/secret_hitler_BRST" in c["url"] and c["method"] in ("PATCH", "PUT")
    ]
    assert 1 <= len(lobby_writes) < 5


def test_keepalive_pool_retries_once_on_remote_disconnected():
    import http.client
    from storage.firestore_adapter import _KeepAlivePool

    pool = _KeepAlivePool()
    attempts = []

    class FakeResp:
        def __init__(self, status, data):
            self.status = status
            self._data = data
            self.will_close = False

        def read(self):
            return self._data

        def getheader(self, name):
            return None

    class FakeConn:
        def __init__(self, idx):
            self.idx = idx
            self.timeout = None
            self.closed = False

        def request(self, method, path, body=None, headers=None):
            attempts.append(self.idx)
            if self.idx == 0:
                raise http.client.RemoteDisconnected("stale socket")

        def getresponse(self):
            return FakeResp(200, b'{"ok": true}')

        def close(self):
            self.closed = True

    c0, c1 = FakeConn(0), FakeConn(1)
    pool._acquire = lambda key, timeout: c0 if not attempts else c1

    status, raw = pool.request("GET", "https://firestore.googleapis.com/v1/test", None, {}, 5.0)
    assert status == 200
    assert raw == '{"ok": true}'
    assert attempts == [0, 1]
    assert c0.closed is True
    assert c1.closed is False
