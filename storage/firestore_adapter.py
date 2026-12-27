"""Zero-native-dependency Firestore REST API v1 storage adapter for GameHub.

Uses only Python standard library modules so the Cloud Run deployment bundle
stays minimal (no google-cloud-firestore or grpcio native wheels).
"""
from collections import deque
import copy
from datetime import datetime, timezone
import http.client
import json
import os
import queue
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

from .base import BaseStorage, OptimisticLockError

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/token"
)
METADATA_PROJECT_URL = (
    "http://metadata.google.internal/computeMetadata/v1/project/project-id"
)
FIRESTORE_PROD_BASE = "https://firestore.googleapis.com/v1"

RequesterFn = Callable[
    [str, str, Optional[Dict[str, Any]], Dict[str, str]],
    Tuple[int, Any],
]


def _utc_now_str() -> str:
    """Returns current UTC timestamp in lexicographically sortable ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _to_firestore_value(val: Any) -> Dict[str, Any]:
    """Encodes a Python value into a Firestore REST API Value object."""
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, str):
        return {"stringValue": val}
    if isinstance(val, datetime):
        dt = val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
        return {"timestampValue": dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    if isinstance(val, (list, tuple)):
        return {"arrayValue": {"values": [_to_firestore_value(item) for item in val]}}
    if isinstance(val, dict):
        return {
            "mapValue": {
                "fields": {str(k): _to_firestore_value(v) for k, v in val.items()}
            }
        }
    return {"stringValue": str(val)}


def _from_firestore_value(val: Dict[str, Any]) -> Any:
    """Decodes a Firestore REST API Value object into a Python value."""
    if not isinstance(val, dict):
        return val
    if "nullValue" in val:
        return None
    if "booleanValue" in val:
        return bool(val["booleanValue"])
    if "integerValue" in val:
        return int(val["integerValue"])
    if "doubleValue" in val:
        return float(val["doubleValue"])
    if "stringValue" in val:
        return str(val["stringValue"])
    if "timestampValue" in val:
        return str(val["timestampValue"])
    if "bytesValue" in val:
        return val["bytesValue"]
    if "arrayValue" in val:
        return [_from_firestore_value(v) for v in val["arrayValue"].get("values", [])]
    if "mapValue" in val:
        return {
            k: _from_firestore_value(v)
            for k, v in val["mapValue"].get("fields", {}).items()
        }
    return None


def _encode_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    return {str(k): _to_firestore_value(v) for k, v in data.items()}


def _decode_document(doc: Dict[str, Any]) -> Dict[str, Any]:
    fields = doc.get("fields") or {}
    return {k: _from_firestore_value(v) for k, v in fields.items()}


def _sanitize_doc_id(doc_id: str) -> str:
    return str(doc_id).replace("/", "_")


def _parse_timestamp_to_epoch(ts: Optional[str]) -> Optional[float]:
    """Parses ISO-8601 or SQLite-style UTC timestamp string to epoch seconds."""
    if not ts:
        return None
    s = str(ts).strip()
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


class _KeepAlivePool:
    """Thread-safe HTTP/HTTPS keep-alive connection pool using stdlib http.client."""

    RETRYABLE_ERRORS = (
        http.client.RemoteDisconnected,
        http.client.BadStatusLine,
        ConnectionResetError,
        BrokenPipeError,
    )

    def __init__(self, max_per_host: int = 16):
        self._max_per_host = max_per_host
        self._lock = threading.Lock()
        self._pools: Dict[Tuple[str, str, int], queue.LifoQueue] = {}

    def _get_queue(self, key: Tuple[str, str, int]) -> queue.LifoQueue:
        with self._lock:
            q = self._pools.get(key)
            if q is None:
                q = queue.LifoQueue(maxsize=self._max_per_host)
                self._pools[key] = q
            return q

    def _acquire(self, key: Tuple[str, str, int], timeout: float) -> http.client.HTTPConnection:
        q = self._get_queue(key)
        try:
            conn = q.get_nowait()
            conn.timeout = timeout
            return conn
        except queue.Empty:
            scheme, host, port = key
            if scheme == "https":
                return http.client.HTTPSConnection(host, port, timeout=timeout)
            return http.client.HTTPConnection(host, port, timeout=timeout)

    def _release(self, key: Tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        q = self._get_queue(key)
        try:
            q.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def _close_quietly(self, conn: http.client.HTTPConnection) -> None:
        try:
            conn.close()
        except Exception:
            pass

    def request(
        self,
        method: str,
        url: str,
        body: Optional[bytes],
        headers: Dict[str, str],
        timeout: float,
    ) -> Tuple[int, str]:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = (scheme, host, port)

        req_headers = dict(headers)
        req_headers.setdefault("Connection", "keep-alive")
        if body is not None:
            req_headers["Content-Length"] = str(len(body))

        last_err: Optional[Exception] = None
        for attempt in range(2):
            conn = self._acquire(key, timeout)
            try:
                conn.request(method.upper(), path, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
                conn_header = (resp.getheader("Connection") or "").lower()
                if resp.will_close or conn_header == "close":
                    self._close_quietly(conn)
                else:
                    self._release(key, conn)
                return status, raw
            except self.RETRYABLE_ERRORS as err:
                last_err = err
                self._close_quietly(conn)
                if attempt == 0:
                    continue
                raise
            except Exception:
                self._close_quietly(conn)
                raise
        raise last_err  # pragma: no cover


class FirestoreStorage(BaseStorage):
    """Thread-safe Firestore REST API v1 storage adapter for GameHub."""

    MAX_TX_RETRIES = 5
    MAPS_LOG_MAXLEN = 500

    def __init__(
        self,
        project_id: Optional[str] = None,
        database_id: str = "(default)",
        emulator_host: Optional[str] = None,
        requester: Optional[RequesterFn] = None,
        timeout: float = 15.0,
        sync_lobby_writes: Optional[bool] = None,
    ):
        self._timeout = timeout
        self._http_pool = _KeepAlivePool()
        self._requester: RequesterFn = requester or self._urllib_requester
        # Default to synchronous writes when a custom requester is injected (deterministic tests),
        # and coalesced async write-through in production Cloud Run.
        self._sync_lobby_writes = (
            (requester is not None) if sync_lobby_writes is None else bool(sync_lobby_writes)
        )
        self._database_id = database_id
        self._emulator_host = (
            emulator_host.strip()
            if emulator_host is not None
            else os.environ.get("FIRESTORE_EMULATOR_HOST", "").strip()
        )
        self._project_id = (
            project_id
            or os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
            or os.environ.get("GCP_PROJECT", "").strip()
            or ""
        )

        # Auth token cache (Cloud Run Metadata Server)
        self._token_lock = threading.Lock()
        self._access_token: Optional[str] = None
        self._token_expiry: float = 0.0

        # In-memory lobby cache + atomic version checks + coalesced write-through
        self._lobby_lock = threading.RLock()
        self._lobby_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._lobby_list_loaded: set = set()
        self._pending_lobby_writes: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._writer_event = threading.Event()
        self._writer_thread: Optional[threading.Thread] = None

        # Quota-saving in-memory stores (safe on Cloud Run Starter Tier --max=1)
        self._hb_lock = threading.Lock()
        self._heartbeats: Dict[Tuple[str, str], Dict[str, float]] = {}

        self._login_lock = threading.Lock()
        self._login_attempts: Dict[str, List[float]] = {}

        self._maps_lock = threading.Lock()
        self._maps_logs: deque = deque(maxlen=self.MAPS_LOG_MAXLEN)
        self._maps_log_seq: int = 0

    # --- HTTP Transport & Auth ---
    def _urllib_requester(
        self,
        method: str,
        url: str,
        body: Optional[Dict[str, Any]],
        headers: Dict[str, str],
    ) -> Tuple[int, Any]:
        req_headers = dict(headers)
        data_bytes: Optional[bytes] = None
        if body is not None:
            data_bytes = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        status, raw = self._http_pool.request(
            method=method.upper(),
            url=url,
            body=data_bytes,
            headers=req_headers,
            timeout=self._timeout,
        )
        if not raw:
            return status, None
        try:
            return status, json.loads(raw)
        except json.JSONDecodeError:
            return status, raw

    def _resolve_project_id(self) -> str:
        if self._project_id:
            return self._project_id
        if self._emulator_host:
            self._project_id = "demo-gamehub"
            return self._project_id
        status, payload = self._requester(
            "GET",
            METADATA_PROJECT_URL,
            None,
            {"Metadata-Flavor": "Google"},
        )
        if status == 200 and isinstance(payload, str) and payload.strip():
            self._project_id = payload.strip()
            return self._project_id
        raise RuntimeError(
            "Could not resolve GCP project ID from GOOGLE_CLOUD_PROJECT/GCP_PROJECT "
            f"or metadata server (status={status})."
        )

    def _get_auth_headers(self) -> Dict[str, str]:
        if self._emulator_host:
            return {}
        now = time.time()
        with self._token_lock:
            if self._access_token and now < (self._token_expiry - 60.0):
                return {"Authorization": f"Bearer {self._access_token}"}
            status, payload = self._requester(
                "GET",
                METADATA_TOKEN_URL,
                None,
                {"Metadata-Flavor": "Google"},
            )
            if status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
                raise RuntimeError(
                    f"Failed to fetch Cloud Run metadata access token (status={status})."
                )
            self._access_token = str(payload["access_token"])
            expires_in = float(payload.get("expires_in", 3600))
            self._token_expiry = time.time() + expires_in
            return {"Authorization": f"Bearer {self._access_token}"}

    def _api_base(self) -> str:
        if self._emulator_host:
            host = self._emulator_host.rstrip("/")
            if not host.startswith(("http://", "https://")):
                host = f"http://{host}"
            return f"{host}/v1"
        return FIRESTORE_PROD_BASE

    def _documents_root(self) -> str:
        project_id = self._resolve_project_id()
        return f"projects/{project_id}/databases/{self._database_id}/documents"

    def _documents_url(self) -> str:
        return f"{self._api_base()}/{self._documents_root()}"

    def _doc_name(self, collection: str, doc_id: str) -> str:
        return f"{self._documents_root()}/{collection}/{_sanitize_doc_id(doc_id)}"

    def _doc_url(self, collection: str, doc_id: str) -> str:
        encoded_id = urllib.parse.quote(_sanitize_doc_id(doc_id), safe="")
        return f"{self._documents_url()}/{collection}/{encoded_id}"

    def _request(
        self,
        method: str,
        url: str,
        body: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Any]:
        headers = self._get_auth_headers()
        return self._requester(method, url, body, headers)

    # --- Low-level Firestore REST Helpers ---
    def _begin_transaction(self) -> str:
        url = f"{self._documents_url()}:beginTransaction"
        status, payload = self._request("POST", url, {"options": {"readWrite": {}}})
        if status != 200 or not isinstance(payload, dict) or "transaction" not in payload:
            raise RuntimeError(f"Firestore beginTransaction failed (status={status}): {payload}")
        return str(payload["transaction"])

    def _commit_transaction(
        self,
        tx_id: str,
        writes: List[Dict[str, Any]],
    ) -> Tuple[int, Any]:
        url = f"{self._documents_url()}:commit"
        return self._request("POST", url, {"transaction": tx_id, "writes": writes})

    def _rollback_transaction(self, tx_id: str) -> None:
        try:
            url = f"{self._documents_url()}:rollback"
            self._request("POST", url, {"transaction": tx_id})
        except Exception:
            pass

    def _get_doc_in_tx(
        self,
        collection: str,
        doc_id: str,
        tx_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        url = self._doc_url(collection, doc_id)
        if tx_id:
            url = f"{url}?transaction={urllib.parse.quote(tx_id, safe='')}"
        status, payload = self._request("GET", url)
        if status == 404:
            return None
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"Firestore GET {collection}/{doc_id} failed (status={status}): {payload}")
        return _decode_document(payload)

    def _patch_doc(
        self,
        collection: str,
        doc_id: str,
        data: Dict[str, Any],
        update_mask: Optional[List[str]] = None,
        require_exists: Optional[bool] = None,
    ) -> int:
        url = self._doc_url(collection, doc_id)
        params: List[Tuple[str, str]] = []
        if update_mask:
            for field in update_mask:
                params.append(("updateMask.fieldPaths", field))
        if require_exists is not None:
            params.append(("currentDocument.exists", "true" if require_exists else "false"))
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        status, payload = self._request("PATCH", url, {"fields": _encode_fields(data)})
        if status not in (200, 404, 409):
            raise RuntimeError(f"Firestore PATCH {collection}/{doc_id} failed (status={status}): {payload}")
        return status

    def _run_query(
        self,
        collection: str,
        filters: Optional[List[Tuple[str, str, Any]]] = None,
        order_by: Optional[List[Tuple[str, str]]] = None,
        limit: Optional[int] = None,
        tx_id: Optional[str] = None,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        structured: Dict[str, Any] = {"from": [{"collectionId": collection}]}

        if filters:
            encoded_filters = [
                {
                    "fieldFilter": {
                        "field": {"fieldPath": field},
                        "op": op,
                        "value": _to_firestore_value(value),
                    }
                }
                for field, op, value in filters
            ]
            if len(encoded_filters) == 1:
                structured["where"] = encoded_filters[0]
            else:
                structured["where"] = {
                    "compositeFilter": {"op": "AND", "filters": encoded_filters}
                }

        if order_by:
            structured["orderBy"] = [
                {"field": {"fieldPath": field}, "direction": direction}
                for field, direction in order_by
            ]

        if limit is not None:
            structured["limit"] = int(limit)

        body: Dict[str, Any] = {"structuredQuery": structured}
        if tx_id:
            body["transaction"] = tx_id

        url = f"{self._documents_url()}:runQuery"
        status, payload = self._request("POST", url, body)
        if status != 200 or not isinstance(payload, list):
            raise RuntimeError(f"Firestore runQuery on {collection} failed (status={status}): {payload}")

        results: List[Tuple[str, Dict[str, Any]]] = []
        for entry in payload:
            if not isinstance(entry, dict) or "document" not in entry:
                continue
            doc = entry["document"]
            name = str(doc.get("name", ""))
            doc_id = name.rsplit("/", 1)[-1] if "/" in name else name
            results.append((doc_id, _decode_document(doc)))
        return results

    def _make_update_write(
        self,
        collection: str,
        doc_id: str,
        data: Dict[str, Any],
        exists: Optional[bool] = None,
    ) -> Dict[str, Any]:
        write: Dict[str, Any] = {
            "update": {
                "name": self._doc_name(collection, doc_id),
                "fields": _encode_fields(data),
            }
        }
        if exists is not None:
            write["currentDocument"] = {"exists": exists}
        return write

    def _make_delete_write(self, collection: str, doc_id: str) -> Dict[str, Any]:
        return {"delete": self._doc_name(collection, doc_id)}

    # --- Generic Document & System Config Helpers ---
    def get_doc(self, collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """Reads a single Firestore document and returns its decoded dict, or None."""
        return self._get_doc_in_tx(collection, doc_id)

    def _put_doc_raw(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        status = self._patch_doc(collection, doc_id, data)
        if status != 200:
            raise RuntimeError(f"Firestore set_doc {collection}/{doc_id} failed (status={status})")

    def set_doc(self, collection: str, doc_id: str, data: Dict[str, Any]) -> None:
        """Creates or overwrites a Firestore document."""
        self._put_doc_raw(collection, doc_id, data)
        if collection == "game_lobbies":
            gid = data.get("game_id")
            code = str(data.get("room_code", "")).upper().strip()
            with self._lobby_lock:
                if gid and code:
                    entry = self._doc_to_cache_entry(data)
                    if entry is not None:
                        self._lobby_cache[(gid, code)] = entry
                    else:
                        self._lobby_cache.pop((gid, code), None)
                else:
                    for key in [k for k in self._lobby_cache if f"{k[0]}_{k[1]}" == doc_id]:
                        self._lobby_cache.pop(key, None)

    def delete_doc(self, collection: str, doc_id: str) -> None:
        """Deletes a Firestore document (idempotent)."""
        url = self._doc_url(collection, doc_id)
        status, payload = self._request("DELETE", url)
        if status not in (200, 204, 404):
            raise RuntimeError(f"Firestore DELETE {collection}/{doc_id} failed (status={status}): {payload}")
        if collection == "game_lobbies":
            with self._lobby_lock:
                for key in [k for k in self._lobby_cache if f"{k[0]}_{k[1]}" == doc_id]:
                    self._lobby_cache.pop(key, None)

    def get_system_config(self, doc_id: str) -> Dict[str, Any]:
        """Reads a document from system_config/{doc_id}, returning {} if absent."""
        return self.get_doc("system_config", doc_id) or {}

    def get_or_create_secret_key(self) -> str:
        """Atomically reads or generates Flask secret_key in system_config/app."""
        existing = self.get_doc("system_config", "app")
        if existing and existing.get("secret_key"):
            return str(existing["secret_key"])

        for _ in range(self.MAX_TX_RETRIES):
            tx_id = self._begin_transaction()
            try:
                doc = self._get_doc_in_tx("system_config", "app", tx_id=tx_id)
                if doc and doc.get("secret_key"):
                    self._rollback_transaction(tx_id)
                    return str(doc["secret_key"])

                new_key = secrets.token_hex(32)
                updated = dict(doc or {})
                updated["secret_key"] = new_key
                updated["updated_at"] = _utc_now_str()

                writes = [self._make_update_write("system_config", "app", updated)]
                status, payload = self._commit_transaction(tx_id, writes)
                if status == 200:
                    return new_key
                if status == 409:
                    continue
                raise RuntimeError(f"Failed to commit secret_key (status={status}): {payload}")
            except Exception:
                self._rollback_transaction(tx_id)
                raise

        raise RuntimeError("Exceeded transaction retries while creating secret_key")

    # --- Users ---
    def create_user(self, username: str, password_hash: str, avatar: str = "default") -> int:
        clean_username = username.strip()
        username_lower = clean_username.lower()

        if self.get_user_by_username(clean_username) is not None:
            raise ValueError(f"Username already exists: {clean_username}")

        for _ in range(self.MAX_TX_RETRIES):
            tx_id = self._begin_transaction()
            try:
                counters = self._get_doc_in_tx("system_config", "counters", tx_id=tx_id) or {}
                next_id = int(counters.get("next_user_id", 1))
                updated_counters = dict(counters)
                updated_counters["next_user_id"] = next_id + 1

                now = _utc_now_str()
                user_doc = {
                    "id": next_id,
                    "username": clean_username,
                    "username_lower": username_lower,
                    "password_hash": password_hash,
                    "avatar": avatar,
                    "role": "user",
                    "created_at": now,
                    "last_login": now,
                }
                writes = [
                    self._make_update_write("system_config", "counters", updated_counters),
                    self._make_update_write("users", str(next_id), user_doc, exists=False),
                ]
                status, payload = self._commit_transaction(tx_id, writes)
                if status == 200:
                    return next_id
                if status == 409:
                    continue
                raise RuntimeError(f"Firestore create_user commit failed (status={status}): {payload}")
            except Exception:
                self._rollback_transaction(tx_id)
                raise

        raise RuntimeError("Exceeded transaction retries while creating user")

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        if not username:
            return None
        matches = self._run_query(
            "users",
            filters=[("username_lower", "EQUAL", username.strip().lower())],
            limit=1,
        )
        if not matches:
            return None
        user = matches[0][1]
        user.setdefault("role", "user")
        return user

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        user = self.get_doc("users", str(user_id))
        if user is None:
            return None
        user.setdefault("role", "user")
        return user

    def update_user(self, user_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"username", "password_hash", "avatar", "last_login"}
        update_fields = {k: v for k, v in fields.items() if k in allowed}
        if not update_fields:
            return
        if "username" in update_fields and isinstance(update_fields["username"], str):
            clean = update_fields["username"].strip()
            update_fields["username"] = clean
            update_fields["username_lower"] = clean.lower()
        self._patch_doc(
            "users",
            str(user_id),
            update_fields,
            update_mask=list(update_fields.keys()),
            require_exists=True,
        )

    def set_user_role(self, username: str, role: str) -> bool:
        """Sets a user's role ('user' | 'admin') by username (case-insensitive)."""
        user = self.get_user_by_username(username)
        if not user:
            return False
        status = self._patch_doc(
            "users",
            str(user["id"]),
            {"role": role},
            update_mask=["role"],
            require_exists=True,
        )
        return status == 200

    # --- Session Tokens ---
    def create_session_token(self, user_id: int) -> str:
        token = secrets.token_hex(24)
        self.set_doc(
            "user_sessions",
            token,
            {
                "token": token,
                "user_id": int(user_id),
                "created_at": _utc_now_str(),
                "created_at_ts": time.time(),
            },
        )
        return token

    def get_user_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        sess = self.get_doc("user_sessions", token.strip())
        if not sess or sess.get("user_id") is None:
            return None
        return self.get_user_by_id(int(sess["user_id"]))

    def delete_session_token(self, token: str) -> None:
        if not token:
            return
        self.delete_doc("user_sessions", token.strip())

    def cleanup_expired_sessions(self, max_age_days: int = 30) -> int:
        cutoff_ts = time.time() - (max_age_days * 86400.0)
        expired = self._run_query(
            "user_sessions",
            filters=[("created_at_ts", "LESS_THAN", cutoff_ts)],
        )
        deleted = 0
        for doc_id, _ in expired:
            self.delete_doc("user_sessions", doc_id)
            deleted += 1
        return deleted

    # --- Personal Game Saves ---
    def save_game_state(self, user_id: int, game_id: str, state_data: Dict[str, Any]) -> None:
        doc_id = f"{user_id}_{game_id}"
        self.set_doc(
            "user_game_saves",
            doc_id,
            {
                "user_id": int(user_id),
                "game_id": game_id,
                "state_data": json.dumps(state_data),
                "updated_at": _utc_now_str(),
            },
        )

    def load_game_state(self, user_id: int, game_id: str) -> Optional[Dict[str, Any]]:
        doc_id = f"{user_id}_{game_id}"
        doc = self.get_doc("user_game_saves", doc_id)
        if not doc or not doc.get("state_data"):
            return None
        raw = doc["state_data"]
        return json.loads(raw) if isinstance(raw, str) else raw

    # --- Multiplayer Lobbies ---
    def _resolve_user_meta_map(self, user_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        meta: Dict[int, Dict[str, Any]] = {}
        for uid in set(user_ids):
            u = self.get_user_by_id(uid)
            if u:
                meta[uid] = {
                    "username": u.get("username", ""),
                    "avatar": u.get("avatar", "default"),
                }
        return meta

    def _build_stats_writes_in_tx(
        self,
        tx_id: str,
        records: List[Dict[str, Any]],
        user_meta: Dict[int, Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        # Aggregate duplicate (game_id, user_id) entries in the same batch
        grouped: Dict[Tuple[str, int], Dict[str, Any]] = {}
        for rec in records:
            uid = rec.get("user_id")
            gid = rec.get("game_id")
            if not uid or not gid:
                continue
            key = (str(gid), int(uid))
            agg = grouped.setdefault(
                key,
                {"games_played": 0, "wins": 0, "losses": 0, "high_score": None},
            )
            agg["games_played"] += int(rec.get("games_played", 0) or 0)
            agg["wins"] += int(rec.get("wins", 0) or 0)
            agg["losses"] += int(rec.get("losses", 0) or 0)
            score = rec.get("high_score")
            if score is not None:
                score_int = int(score)
                if agg["high_score"] is None or score_int > agg["high_score"]:
                    agg["high_score"] = score_int

        writes: List[Dict[str, Any]] = []
        for (gid, uid), deltas in grouped.items():
            doc_id = f"{gid}_{uid}"
            existing = self._get_doc_in_tx("game_stats", doc_id, tx_id=tx_id) or {}
            curr_high = int(existing.get("high_score", 0))
            new_high = (
                max(curr_high, deltas["high_score"])
                if deltas["high_score"] is not None
                else curr_high
            )
            uinfo = user_meta.get(uid, {})
            updated_doc = {
                "user_id": uid,
                "game_id": gid,
                "username": uinfo.get("username") or existing.get("username", ""),
                "avatar": uinfo.get("avatar") or existing.get("avatar", "default"),
                "games_played": int(existing.get("games_played", 0)) + deltas["games_played"],
                "wins": int(existing.get("wins", 0)) + deltas["wins"],
                "losses": int(existing.get("losses", 0)) + deltas["losses"],
                "high_score": new_high,
            }
            writes.append(self._make_update_write("game_stats", doc_id, updated_doc))
        return writes

    # --- In-Memory Lobby Cache & Coalesced Write-Through Helpers ---
    def _doc_to_cache_entry(self, doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        raw = doc.get("state_data")
        if not raw:
            return None
        state = json.loads(raw) if isinstance(raw, str) else copy.deepcopy(raw)
        return {
            "game_id": doc.get("game_id", ""),
            "room_code": str(doc.get("room_code", "")).upper().strip(),
            "state": state,
            "host_user_id": doc.get("host_user_id"),
            "host_username": doc.get("host_username"),
            "host_avatar": doc.get("host_avatar"),
            "player_count": int(doc.get("player_count", 0)),
            "status": doc.get("status", "lobby"),
            "version": int(doc.get("version", 1)),
            "created_at": doc.get("created_at"),
            "updated_at": doc.get("updated_at"),
            "updated_at_ts": float(doc.get("updated_at_ts", 0.0)),
        }

    def _entry_to_doc(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "game_id": entry["game_id"],
            "room_code": entry["room_code"],
            "state_data": json.dumps(entry["state"]),
            "host_user_id": entry["host_user_id"],
            "host_username": entry["host_username"],
            "host_avatar": entry["host_avatar"],
            "player_count": int(entry["player_count"]),
            "status": entry["status"],
            "version": int(entry["version"]),
            "created_at": entry["created_at"],
            "updated_at": entry["updated_at"],
            "updated_at_ts": float(entry["updated_at_ts"]),
        }

    def _ensure_lobby_cached(self, game_id: str, code: str) -> Optional[Dict[str, Any]]:
        key = (game_id, code)
        with self._lobby_lock:
            entry = self._lobby_cache.get(key)
            if entry is not None:
                return entry
            doc = self.get_doc("game_lobbies", f"{game_id}_{code}")
            if not doc:
                return None
            entry = self._doc_to_cache_entry(doc)
            if entry is not None:
                self._lobby_cache[key] = entry
            return entry

    def _ensure_game_lobbies_loaded(self, game_id: str) -> None:
        with self._lobby_lock:
            if game_id in self._lobby_list_loaded:
                return
            rows = self._run_query(
                "game_lobbies",
                filters=[("game_id", "EQUAL", game_id)],
            )
            for _, doc in rows:
                entry = self._doc_to_cache_entry(doc)
                if not entry:
                    continue
                key = (game_id, entry["room_code"])
                if key not in self._lobby_cache:
                    self._lobby_cache[key] = entry
            self._lobby_list_loaded.add(game_id)

    def _start_writer_thread(self) -> None:
        with self._lobby_lock:
            if self._writer_thread is not None and self._writer_thread.is_alive():
                return
            t = threading.Thread(target=self._writer_loop, name="firestore-lobby-writer", daemon=True)
            self._writer_thread = t
            t.start()

    def _writer_loop(self) -> None:
        while True:
            self._writer_event.wait()
            # Brief coalesce window so rapid back-to-back mutations merge into 1 write
            time.sleep(0.05)
            self._writer_event.clear()
            self.flush_lobby_writes()

    def flush_lobby_writes(self) -> None:
        """Flushes all pending coalesced lobby writes to Firestore."""
        while True:
            with self._lobby_lock:
                if not self._pending_lobby_writes:
                    return
                batch = list(self._pending_lobby_writes.items())
                self._pending_lobby_writes.clear()
            for (gid, code), doc in batch:
                try:
                    self._put_doc_raw("game_lobbies", f"{gid}_{code}", doc)
                except Exception:
                    pass

    def _commit_lobby_with_stats_tx(
        self,
        doc_id: str,
        lobby_doc: Dict[str, Any],
        stats: List[Dict[str, Any]],
        user_meta: Dict[int, Dict[str, str]],
    ) -> None:
        for _ in range(self.MAX_TX_RETRIES):
            tx_id = self._begin_transaction()
            try:
                writes = [self._make_update_write("game_lobbies", doc_id, lobby_doc)]
                writes.extend(self._build_stats_writes_in_tx(tx_id, stats, user_meta))
                commit_status, payload = self._commit_transaction(tx_id, writes)
                if commit_status == 200:
                    return
                if commit_status == 409:
                    continue
                raise RuntimeError(
                    f"Firestore save_lobby commit failed (status={commit_status}): {payload}"
                )
            except Exception:
                self._rollback_transaction(tx_id)
                raise
        raise RuntimeError(f"Exceeded transaction retries while saving lobby {doc_id}")

    def save_lobby(
        self,
        game_id: str,
        room_code: str,
        state: Dict[str, Any],
        host_user_id: Optional[int] = None,
        player_count: int = 0,
        status: str = "lobby",
        expected_version: Optional[int] = None,
        stats: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        code = room_code.upper().strip()
        key = (game_id, code)
        doc_id = f"{game_id}_{code}"

        # Pre-fetch user metadata outside _lobby_lock only when not already cached
        needed_uids: List[int] = []
        with self._lobby_lock:
            cached_preview = self._lobby_cache.get(key)
        if host_user_id is not None:
            if not (cached_preview and cached_preview.get("host_user_id") == int(host_user_id) and cached_preview.get("host_username")):
                needed_uids.append(int(host_user_id))
        if stats:
            for rec in stats:
                if rec.get("user_id"):
                    needed_uids.append(int(rec["user_id"]))
        user_meta = self._resolve_user_meta_map(needed_uids) if needed_uids else {}

        with self._lobby_lock:
            existing = self._lobby_cache.get(key)
            if existing is None and expected_version is not None:
                existing = self._ensure_lobby_cached(game_id, code)

            if expected_version is not None:
                if existing is None or int(existing["version"]) != expected_version:
                    raise OptimisticLockError(
                        f"Concurrent write collision detected for {game_id}/{code}"
                    )
                new_version = int(existing["version"]) + 1
            else:
                new_version = int(existing["version"]) + 1 if existing else 1

            prev_entry = existing
            now_str = _utc_now_str()
            now_ts = time.time()

            resolved_host_id = (
                int(host_user_id)
                if host_user_id is not None
                else (existing.get("host_user_id") if existing else None)
            )
            if host_user_id is not None and int(host_user_id) in user_meta:
                host_username = user_meta[int(host_user_id)]["username"]
                host_avatar = user_meta[int(host_user_id)]["avatar"]
            elif existing:
                host_username = existing.get("host_username")
                host_avatar = existing.get("host_avatar")
            else:
                host_username = None
                host_avatar = None

            new_entry = {
                "game_id": game_id,
                "room_code": code,
                "state": copy.deepcopy(state),
                "host_user_id": resolved_host_id,
                "host_username": host_username,
                "host_avatar": host_avatar,
                "player_count": int(player_count),
                "status": status,
                "version": new_version,
                "created_at": existing.get("created_at", now_str) if existing else now_str,
                "updated_at": now_str,
                "updated_at_ts": now_ts,
            }
            self._lobby_cache[key] = new_entry
            lobby_doc = self._entry_to_doc(new_entry)

            if stats:
                self._pending_lobby_writes.pop(key, None)

        if stats:
            try:
                self._commit_lobby_with_stats_tx(doc_id, lobby_doc, stats, user_meta)
            except Exception:
                with self._lobby_lock:
                    if prev_entry is None:
                        self._lobby_cache.pop(key, None)
                    else:
                        self._lobby_cache[key] = prev_entry
                raise
            return

        if self._sync_lobby_writes:
            try:
                self._put_doc_raw("game_lobbies", doc_id, lobby_doc)
            except Exception:
                with self._lobby_lock:
                    if prev_entry is None:
                        self._lobby_cache.pop(key, None)
                    else:
                        self._lobby_cache[key] = prev_entry
                raise
        else:
            with self._lobby_lock:
                self._pending_lobby_writes[key] = lobby_doc
            self._start_writer_thread()
            self._writer_event.set()

    def load_lobby(self, game_id: str, room_code: str) -> Optional[Dict[str, Any]]:
        snapshot = self.load_versioned_lobby(game_id, room_code)
        return snapshot[0] if snapshot else None

    def load_versioned_lobby(
        self,
        game_id: str,
        room_code: str,
    ) -> Optional[Tuple[Dict[str, Any], int]]:
        code = room_code.upper().strip()
        entry = self._ensure_lobby_cached(game_id, code)
        if not entry:
            return None
        return copy.deepcopy(entry["state"]), int(entry["version"])

    def delete_lobby(
        self,
        game_id: str,
        room_code: str,
        expected_version: Optional[int] = None,
    ) -> None:
        code = room_code.upper().strip()
        key = (game_id, code)
        doc_id = f"{game_id}_{code}"

        with self._lobby_lock:
            if expected_version is not None:
                existing = self._ensure_lobby_cached(game_id, code)
                if existing is None or int(existing["version"]) != expected_version:
                    raise OptimisticLockError(
                        f"Concurrent deletion conflict for {game_id}/{code}"
                    )
            self._lobby_cache.pop(key, None)
            self._pending_lobby_writes.pop(key, None)

        self.delete_doc("game_lobbies", doc_id)
        self.delete_room_heartbeats(game_id, code)

    def list_lobbies(self, game_id: str) -> List[Dict[str, Any]]:
        self._ensure_game_lobbies_loaded(game_id)
        self.cleanup_inactive_lobbies(300)
        with self._lobby_lock:
            entries = [
                entry for (gid, _), entry in self._lobby_cache.items() if gid == game_id
            ]
        entries.sort(key=lambda e: float(e.get("updated_at_ts", 0.0)), reverse=True)
        return [
            {
                "room_code": entry.get("room_code"),
                "game_id": entry.get("game_id"),
                "player_count": entry.get("player_count", 0),
                "status": entry.get("status", "lobby"),
                "created_at": entry.get("created_at"),
                "updated_at": entry.get("updated_at"),
                "host_username": entry.get("host_username"),
                "host_avatar": entry.get("host_avatar"),
            }
            for entry in entries
        ]

    def find_player_room(self, game_id: str, username: str) -> Optional[str]:
        self._ensure_game_lobbies_loaded(game_id)
        with self._lobby_lock:
            entries = [
                entry for (gid, _), entry in self._lobby_cache.items() if gid == game_id
            ]
        entries.sort(key=lambda e: float(e.get("updated_at_ts", 0.0)), reverse=True)
        for entry in entries:
            st = entry.get("state") or {}
            if username in st.get("players", []) or username in st.get("spectators", []):
                return entry.get("room_code")
        return None

    def touch_lobby(self, game_id: str, room_code: str) -> None:
        code = room_code.upper().strip()
        key = (game_id, code)
        with self._lobby_lock:
            entry = self._lobby_cache.get(key)
            if entry is not None:
                entry["updated_at"] = _utc_now_str()
                entry["updated_at_ts"] = time.time()

    def cleanup_inactive_lobbies(self, max_idle_seconds: int = 300) -> int:
        cutoff = time.time() - max_idle_seconds
        to_delete: List[Tuple[str, str]] = []
        with self._lobby_lock:
            for (gid, code), entry in list(self._lobby_cache.items()):
                if float(entry.get("updated_at_ts", 0.0)) >= cutoff:
                    continue
                if self.has_active_heartbeats(gid, code, max_age_seconds=max_idle_seconds):
                    continue
                self._lobby_cache.pop((gid, code), None)
                self._pending_lobby_writes.pop((gid, code), None)
                to_delete.append((gid, code))
        for gid, code in to_delete:
            self.delete_doc("game_lobbies", f"{gid}_{code}")
            self.delete_room_heartbeats(gid, code)
        return len(to_delete)

    # --- Leaderboards & Stats ---
    def update_stats(self, user_id: int, game_id: str, **stat_deltas: Any) -> None:
        record = {"user_id": user_id, "game_id": game_id, **stat_deltas}
        self.batch_update_stats([record])

    def batch_update_stats(self, records: List[Dict[str, Any]]) -> None:
        if not records:
            return
        uids = [int(r["user_id"]) for r in records if r.get("user_id")]
        user_meta = self._resolve_user_meta_map(uids) if uids else {}

        for _ in range(self.MAX_TX_RETRIES):
            tx_id = self._begin_transaction()
            try:
                writes = self._build_stats_writes_in_tx(tx_id, records, user_meta)
                if not writes:
                    self._rollback_transaction(tx_id)
                    return
                commit_status, payload = self._commit_transaction(tx_id, writes)
                if commit_status == 200:
                    return
                if commit_status == 409:
                    continue
                raise RuntimeError(
                    f"Firestore batch_update_stats commit failed (status={commit_status}): {payload}"
                )
            except Exception:
                self._rollback_transaction(tx_id)
                raise

        raise RuntimeError("Exceeded transaction retries while updating stats")

    def get_stats(self, user_id: int, game_id: str) -> Optional[Dict[str, Any]]:
        return self.get_doc("game_stats", f"{game_id}_{user_id}")

    def get_leaderboard(
        self,
        game_id: str,
        metric: str = "wins",
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        valid_metrics = {"wins", "games_played", "high_score"}
        sort_metric = metric if metric in valid_metrics else "wins"
        clamped_limit = max(1, min(int(limit), 50))

        rows = self._run_query(
            "game_stats",
            filters=[("game_id", "EQUAL", game_id)],
            order_by=[(sort_metric, "DESCENDING")],
            limit=clamped_limit,
        )
        return [
            {
                "user_id": doc.get("user_id"),
                "username": doc.get("username", ""),
                "avatar": doc.get("avatar", "default"),
                "games_played": int(doc.get("games_played", 0)),
                "wins": int(doc.get("wins", 0)),
                "losses": int(doc.get("losses", 0)),
                "high_score": int(doc.get("high_score", 0)),
            }
            for _, doc in rows
        ]

    # --- Heartbeat Tracking (In-Memory, Thread-Safe) ---
    def upsert_heartbeat(
        self,
        game_id: str,
        room_code: str,
        username: str,
        timestamp: float,
    ) -> None:
        key = (game_id, room_code.upper().strip())
        with self._hb_lock:
            self._heartbeats.setdefault(key, {})[username] = float(timestamp)

    def get_room_heartbeats(self, game_id: str, room_code: str) -> Dict[str, float]:
        key = (game_id, room_code.upper().strip())
        with self._hb_lock:
            return dict(self._heartbeats.get(key, {}))

    def delete_heartbeat(self, game_id: str, room_code: str, username: str) -> None:
        key = (game_id, room_code.upper().strip())
        with self._hb_lock:
            room = self._heartbeats.get(key)
            if room is not None:
                room.pop(username, None)
                if not room:
                    self._heartbeats.pop(key, None)

    def delete_room_heartbeats(self, game_id: str, room_code: str) -> None:
        key = (game_id, room_code.upper().strip())
        with self._hb_lock:
            self._heartbeats.pop(key, None)

    def has_active_heartbeats(
        self,
        game_id: str,
        room_code: str,
        max_age_seconds: int = 300,
    ) -> bool:
        key = (game_id, room_code.upper().strip())
        threshold = time.time() - max_age_seconds
        with self._hb_lock:
            room = self._heartbeats.get(key)
            if not room:
                return False
            return any(ts > threshold for ts in room.values())

    # --- Rate Limiting (In-Memory, Thread-Safe) ---
    def record_failed_login(self, ip: str) -> None:
        now = time.time()
        cutoff = now - 300.0
        with self._login_lock:
            attempts = self._login_attempts.setdefault(ip, [])
            attempts.append(now)
            # Prune attempts older than 5 minutes
            self._login_attempts[ip] = [t for t in attempts if t >= cutoff]

    def count_recent_failures(self, ip: str, window_seconds: float = 60.0) -> int:
        threshold = time.time() - window_seconds
        with self._login_lock:
            attempts = self._login_attempts.get(ip, [])
            return sum(1 for t in attempts if t > threshold)

    def clear_failed_logins(self, ip: str) -> None:
        with self._login_lock:
            self._login_attempts.pop(ip, None)

    # --- Google Maps API Request Logging (In-Memory Bounded Ring Buffer) ---
    def log_maps_request(
        self,
        username: str,
        ip_address: str,
        page: str,
        user_id: Optional[int] = None,
        action: str = "map_load",
        user_agent: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> int:
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        now_ts = now_dt.timestamp()
        with self._maps_lock:
            self._maps_log_seq += 1
            rec_id = self._maps_log_seq
            self._maps_logs.append(
                {
                    "id": rec_id,
                    "timestamp": now_str,
                    "_ts": now_ts,
                    "username": username,
                    "user_id": user_id,
                    "ip_address": ip_address,
                    "page": page,
                    "action": action,
                    "user_agent": user_agent,
                    "details": details,
                }
            )
            return rec_id

    def get_maps_logs(
        self,
        limit: int = 100,
        username: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        target_user = username.strip().lower() if username else None
        results: List[Dict[str, Any]] = []
        with self._maps_lock:
            for entry in reversed(self._maps_logs):
                if target_user and entry["username"].strip().lower() != target_user:
                    continue
                item = {k: v for k, v in entry.items() if k != "_ts"}
                results.append(item)
                if len(results) >= limit:
                    break
        return results

    def count_recent_maps_activity(
        self,
        username: str,
        ip_address: str,
        after_timestamp: Optional[str] = None,
        window_seconds: int = 300,
    ) -> Dict[str, int]:
        now = time.time()
        window_cutoff = now - int(window_seconds)
        after_epoch = _parse_timestamp_to_epoch(after_timestamp) if after_timestamp else None
        target_user = username.strip().lower()
        target_ip = ip_address.strip()

        total = 0
        sdk_inits = 0
        with self._maps_lock:
            for entry in self._maps_logs:
                if entry["_ts"] < window_cutoff:
                    continue
                if after_epoch is not None and entry["_ts"] <= after_epoch:
                    continue
                if (
                    entry["username"].strip().lower() == target_user
                    or entry["ip_address"].strip() == target_ip
                ):
                    total += 1
                    if entry["action"] == "maps_sdk_init":
                        sdk_inits += 1
        return {"sdk_inits": sdk_inits, "total_requests": total}

    # --- Google Maps Penalties (Persisted in Firestore) ---
    def check_maps_penalty(self, username: str, ip_address: str) -> Dict[str, Any]:
        now = time.time()
        user_key = f"user:{username.lower().strip()}"
        ip_key = f"ip:{ip_address.strip()}"

        rows: List[Dict[str, Any]] = []
        for ident in (user_key, ip_key):
            doc = self.get_doc("maps_penalties", ident)
            if doc:
                rows.append(doc)

        if not rows:
            return {
                "blocked": False,
                "is_permanent": False,
                "strike_count": 0,
                "remaining_seconds": 0,
                "last_strike_at": None,
            }

        if any(bool(r.get("is_permanent")) for r in rows):
            max_strikes = max((int(r.get("strike_count", 0)) for r in rows), default=4)
            last_strike = max((r.get("last_strike_at") for r in rows if r.get("last_strike_at")), default=None)
            return {
                "blocked": True,
                "is_permanent": True,
                "strike_count": max_strikes,
                "remaining_seconds": -1,
                "last_strike_at": last_strike,
            }

        max_blocked = max((float(r.get("blocked_until", 0.0)) for r in rows), default=0.0)
        max_strikes = max((int(r.get("strike_count", 0)) for r in rows), default=0)
        last_strike = max((r.get("last_strike_at") for r in rows if r.get("last_strike_at")), default=None)

        if max_blocked > now:
            return {
                "blocked": True,
                "is_permanent": False,
                "strike_count": max_strikes,
                "remaining_seconds": max(1, int(max_blocked - now)),
                "last_strike_at": last_strike,
            }

        return {
            "blocked": False,
            "is_permanent": False,
            "strike_count": max_strikes,
            "remaining_seconds": 0,
            "last_strike_at": last_strike,
        }

    def record_maps_penalty_strike(
        self,
        username: str,
        ip_address: str,
        reason: str = "excessive_reloads",
    ) -> Dict[str, Any]:
        user_key = f"user:{username.lower().strip()}"
        ip_key = f"ip:{ip_address.strip()}"

        for _ in range(self.MAX_TX_RETRIES):
            tx_id = self._begin_transaction()
            try:
                user_doc = self._get_doc_in_tx("maps_penalties", user_key, tx_id=tx_id)
                ip_doc = self._get_doc_in_tx("maps_penalties", ip_key, tx_id=tx_id)
                curr_strikes = max(
                    int(user_doc.get("strike_count", 0)) if user_doc else 0,
                    int(ip_doc.get("strike_count", 0)) if ip_doc else 0,
                )
                new_strikes = curr_strikes + 1
                now = time.time()
                now_str = _utc_now_str()

                if new_strikes == 1:
                    duration = 60
                    is_perma = False
                    blocked_until = now + duration
                elif new_strikes == 2:
                    duration = 300
                    is_perma = False
                    blocked_until = now + duration
                elif new_strikes == 3:
                    duration = 3600
                    is_perma = False
                    blocked_until = now + duration
                else:
                    duration = -1
                    is_perma = True
                    blocked_until = 9999999999.0

                writes = []
                for ident in (user_key, ip_key):
                    doc = {
                        "identifier": ident,
                        "strike_count": new_strikes,
                        "blocked_until": blocked_until,
                        "is_permanent": is_perma,
                        "last_strike_at": now_str,
                        "reason": reason,
                    }
                    writes.append(self._make_update_write("maps_penalties", ident, doc))

                commit_status, payload = self._commit_transaction(tx_id, writes)
                if commit_status == 200:
                    return {
                        "strike_count": new_strikes,
                        "blocked_until": blocked_until,
                        "is_permanent": is_perma,
                        "duration_seconds": duration,
                    }
                if commit_status == 409:
                    continue
                raise RuntimeError(
                    f"Firestore record_maps_penalty_strike failed (status={commit_status}): {payload}"
                )
            except Exception:
                self._rollback_transaction(tx_id)
                raise

        raise RuntimeError("Exceeded transaction retries while recording maps penalty strike")
