"""Persistence abstraction and SQLite + filesystem implementation for UltraSong.

Separates all storage operations (orders, PC heartbeat/songs, covers, chunked ZIP uploads,
B2 upload metadata, library manifests, and guest codes) behind the UltraSongStore interface
so alternative backends (e.g. in-memory + Firestore on Cloud Run) can be plugged in cleanly.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
try:
    import sqlite3
except ImportError:
    sqlite3 = None  # type: ignore[assignment]
import threading
import time
from typing import Any, BinaryIO, Callable, Dict, List, Optional
import zipfile

ONLINE_S = 10            # so lange nach dem letzten Abholen gilt der PC als online
ORDER_TTL = 60           # nicht abgeholte Bestellungen verfallen danach
UPLOAD_KEEP_S = 3600     # abgebrochene Downloads: hochgeladene ZIP spaetestens dann weg
_COVER_KEY_RE = re.compile(r'[0-9a-f]{20}')


def file_key(name: str) -> str:
    return hashlib.sha1(name.encode('utf-8')).hexdigest()[:20]


def valid_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= 200
        and not any(c in name for c in '/\\\0')
        and name.strip('.') != ''
    )


def lib_kv_key(kind: str) -> str:
    return 'lib' if kind == 'lib' else 'lib_game'


@dataclass(frozen=True)
class LocalUpload:
    """Descriptor for a locally stored ZIP upload ready to stream."""
    name: str
    size: int
    open_stream: Callable[[], BinaryIO]


class UltraSongStoreError(Exception):
    """Base error for UltraSong store operations."""


class PCOfflineError(UltraSongStoreError):
    """Raised when an order is placed while the home PC is offline."""


class SongNotFoundError(UltraSongStoreError):
    """Raised when a fetch order references a song not currently listed on the PC."""


class RateLimitError(UltraSongStoreError):
    """Raised when a user exceeds the order rate limit."""


class UploadOffsetError(UltraSongStoreError):
    """Raised when a chunked upload arrives with an unexpected byte offset."""

    def __init__(self, expected_offset: int):
        super().__init__(f'Erwartet Offset {expected_offset}')
        self.expected_offset = expected_offset


class CorruptZipError(UltraSongStoreError):
    """Raised when a finalized upload is not a valid ZIP archive."""


class StaleManifestError(UltraSongStoreError):
    """Raised when attempting to publish a library manifest older than the current one."""


class UltraSongStore(ABC):
    """Abstract persistence interface for UltraSong."""

    # --- PC state & sync ---

    @abstractmethod
    def get_state(self) -> Dict[str, Any]:
        """Return {'pc': {'online', 'since'}, 'jobs': [...], 'songs': [...]} after cleanup."""

    @abstractmethod
    def pc_sync(
        self,
        *,
        results: Optional[List[Dict[str, Any]]] = None,
        jobs: Optional[List[Any]] = None,
        since: Any = None,
        bye: bool = False,
        songs: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """Process a PC heartbeat/sync request and return {'ok': True} or {'commands', 'covers'}."""

    # --- Orders ---

    @abstractmethod
    def create_order(
        self,
        user: str,
        kind: str,
        data: Dict[str, Any],
        *,
        require_known_songs: bool = False,
        rate_limit: int = 150,
        rate_window: float = 300.0,
    ) -> int:
        """Create an order atomically after checking PC online, known songs, and rate limit."""

    @abstractmethod
    def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        """Return formatted order status dict or None if not found."""

    @abstractmethod
    def get_orders(self, order_ids: List[int]) -> Dict[str, Dict[str, Any]]:
        """Return {str(order_id): status_dict} for all matching order IDs."""

    # --- Covers ---

    @abstractmethod
    def save_cover(self, name: str, data: bytes) -> None:
        """Store JPEG cover bytes for a song."""

    @abstractmethod
    def get_cover(self, key: str) -> Optional[bytes]:
        """Return JPEG cover bytes by file_key, or None if missing."""

    # --- Uploads (local chunked ZIPs & B2 references) ---

    @abstractmethod
    def append_upload_chunk(self, name: str, offset: int, data: bytes, last: bool) -> None:
        """Append a chunk to an in-progress ZIP upload and finalize when last=True."""

    @abstractmethod
    def record_b2_upload(self, name: str, obj: str, size: int) -> None:
        """Record a completed direct-to-B2 upload, dropping any previous local copy."""

    @abstractmethod
    def get_uploads_by_keys(self, keys: List[str]) -> Optional[List[Dict[str, Any]]]:
        """Return [{'name', 'size', 'obj'}, ...] in key order, or None if any key is missing."""

    @abstractmethod
    def get_local_uploads(self, keys: List[str]) -> Optional[List[LocalUpload]]:
        """Return [LocalUpload, ...] for local (non-B2) uploads in key order, or None if any missing."""

    @abstractmethod
    def delete_uploads(self, names: List[str]) -> None:
        """Delete upload records and any local ZIP files for the given song names."""

    # --- Persistent KV metadata (lib / lib_game manifests & guest code) ---

    @abstractmethod
    def get_lib_manifest(self, kind: str) -> Optional[Dict[str, Any]]:
        """Return stored manifest metadata for kind ('lib' or 'game'), or None."""

    @abstractmethod
    def publish_lib_manifest(self, kind: str, info: Dict[str, Any]) -> Dict[str, Any]:
        """Store newer manifest metadata for kind ('lib' or 'game'); raise StaleManifestError if older."""

    @abstractmethod
    def get_guest(self) -> Dict[str, Any]:
        """Return active guest info dict ({'code', 'created'}) or {}."""

    @abstractmethod
    def set_guest(self, code: str, created: float) -> Dict[str, Any]:
        """Store and return active guest info."""

    @abstractmethod
    def clear_guest(self) -> None:
        """Remove active guest code."""

    # --- Maintenance ---

    @abstractmethod
    def cleanup(self) -> None:
        """Expire stale orders, old uploads, and orphaned temporary files."""


class SQLiteUltraSongStore(UltraSongStore):
    """SQLite + local filesystem implementation of UltraSongStore (PythonAnywhere-compatible)."""

    def __init__(
        self,
        db_path: Path,
        files_dir: Path,
        *,
        online_s: float = ONLINE_S,
        order_ttl: float = ORDER_TTL,
        upload_keep_s: float = UPLOAD_KEEP_S,
    ):
        self.db_path = Path(db_path)
        self.files_dir = Path(files_dir)
        self.online_s = online_s
        self.order_ttl = order_ttl
        self.upload_keep_s = upload_keep_s
        self._lock = threading.Lock()

    @contextmanager
    def _db(self):
        """Verbindung mit Commit am Ende (bei Fehler Rollback), danach geschlossen."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        con.executescript('''
            CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, kind TEXT, data TEXT,
                created REAL, taken REAL, done REAL, ok INTEGER, result TEXT);
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS pc_songs (name TEXT PRIMARY KEY, size INTEGER, created REAL);
            CREATE TABLE IF NOT EXISTS uploads (name TEXT PRIMARY KEY, size INTEGER, at REAL);
            DROP TABLE IF EXISTS songs;
        ''')
        if 'obj' not in [c[1] for c in con.execute('PRAGMA table_info(uploads)')]:
            con.execute('ALTER TABLE uploads ADD COLUMN obj TEXT')   # Objekt in B2, sonst liegt die ZIP hier
        try:
            with con:
                yield con
        finally:
            con.close()

    def _get(self, con: sqlite3.Connection, k: str, default: Any = None) -> Any:
        row = con.execute('SELECT v FROM kv WHERE k=?', (k,)).fetchone()
        return json.loads(row['v']) if row else default

    def _put(self, con: sqlite3.Connection, k: str, v: Any) -> None:
        con.execute('INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)', (k, json.dumps(v)))

    def _pc_state(self, con: sqlite3.Connection) -> Dict[str, Any]:
        pc = self._get(con, 'pc', {})
        online = bool(pc) and not pc.get('bye') and time.time() - pc.get('seen', 0) < self.online_s
        return {'online': online, 'since': pc.get('since') if online else None, 'jobs': pc.get('jobs', [])}

    def _drop_upload(self, con: sqlite3.Connection, name: str) -> None:
        (self.files_dir / (file_key(name) + '.zip')).unlink(missing_ok=True)
        con.execute('DELETE FROM uploads WHERE name=?', (name,))

    def _cleanup_con(self, con: sqlite3.Connection) -> None:
        now = time.time()
        con.execute(
            'UPDATE orders SET done=?, ok=0, result=? WHERE done IS NULL AND taken IS NULL AND created<?',
            (now, json.dumps('Der PC zu Hause hat nicht reagiert.'), now - self.order_ttl),
        )
        con.execute('DELETE FROM orders WHERE created<?', (now - 3600,))
        for r in con.execute('SELECT name FROM uploads WHERE at<?', (now - self.upload_keep_s,)).fetchall():
            self._drop_upload(con, r['name'])
        if self.files_dir.is_dir():   # Reste (Covers geloeschter Songs, abgebrochene Uploads) nach einer Stunde weg
            keep = {file_key(r['name']) + '.zip' for r in con.execute('SELECT name FROM uploads')}
            keep |= {file_key(r['name']) + '.jpg' for r in con.execute('SELECT name FROM pc_songs')}
            for f in self.files_dir.iterdir():
                if f.name not in keep and f.stat().st_mtime < now - 3600:
                    f.unlink(missing_ok=True)

    @staticmethod
    def _format_order_result(row: sqlite3.Row) -> Dict[str, Any]:
        if row['done'] is None:
            return {'done': False}
        res = json.loads(row['result']) if row['result'] else None
        return {
            'done': True,
            'ok': bool(row['ok']),
            'data': res if row['ok'] else None,
            'error': None if row['ok'] else res,
        }

    # --- PC state & sync ---

    def get_state(self) -> Dict[str, Any]:
        with self._lock, self._db() as con:
            self._cleanup_con(con)
            pc = self._pc_state(con)
            songs = [dict(r) for r in con.execute('SELECT name, size, created FROM pc_songs ORDER BY created DESC')]
        for s in songs:
            s['key'] = file_key(s['name'])
            s['cover'] = int((self.files_dir / (s['key'] + '.jpg')).is_file())
        return {
            'pc': {'online': pc['online'], 'since': pc['since']},
            'jobs': pc['jobs'],
            'songs': songs,
        }

    def pc_sync(
        self,
        *,
        results: Optional[List[Dict[str, Any]]] = None,
        jobs: Optional[List[Any]] = None,
        since: Any = None,
        bye: bool = False,
        songs: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock, self._db() as con:
            for res in results or []:
                con.execute(
                    'UPDATE orders SET done=?, ok=?, result=? WHERE id=? AND done IS NULL',
                    (
                        now,
                        1 if res.get('ok') else 0,
                        json.dumps(res.get('data') if res.get('ok') else res.get('error')),
                        res.get('id'),
                    ),
                )
            job_list = jobs if isinstance(jobs, list) else []
            self._put(con, 'pc', {'seen': now, 'since': since, 'bye': bool(bye), 'jobs': job_list[-20:]})
            if bye:   # PC aus: Songliste und Covers weg, hier bleibt nichts liegen
                for r in con.execute('SELECT name FROM pc_songs').fetchall():
                    (self.files_dir / (file_key(r['name']) + '.jpg')).unlink(missing_ok=True)
                con.execute('DELETE FROM pc_songs')
                return {'ok': True}
            if isinstance(songs, list):
                con.execute('DELETE FROM pc_songs')
                con.executemany(
                    'INSERT OR REPLACE INTO pc_songs (name, size, created) VALUES (?, ?, ?)',
                    [
                        (s['name'], int(s.get('size') or 0), float(s.get('created') or 0))
                        for s in songs[:200]
                        if isinstance(s, dict) and valid_name(s.get('name'))
                    ],
                )
            self._cleanup_con(con)
            rows = con.execute(
                'SELECT id, kind, data FROM orders WHERE taken IS NULL AND done IS NULL ORDER BY id'
            ).fetchall()
            con.executemany('UPDATE orders SET taken=? WHERE id=?', [(now, r['id']) for r in rows])
            covers = [
                r['name']
                for r in con.execute('SELECT name FROM pc_songs')
                if (self.files_dir / (file_key(r['name']) + '.jpg')).is_file()
            ]
        return {
            'commands': [{'id': r['id'], 'kind': r['kind'], 'data': json.loads(r['data'])} for r in rows],
            'covers': covers,
        }

    # --- Orders ---

    def create_order(
        self,
        user: str,
        kind: str,
        data: Dict[str, Any],
        *,
        require_known_songs: bool = False,
        rate_limit: int = 150,
        rate_window: float = 300.0,
    ) -> int:
        now = time.time()
        with self._lock, self._db() as con:
            if not self._pc_state(con)['online']:
                raise PCOfflineError()
            if require_known_songs:
                known = {r['name'] for r in con.execute('SELECT name FROM pc_songs')}
                if not set(data['names']) <= known:
                    raise SongNotFoundError()
            recent = con.execute(
                'SELECT COUNT(*) FROM orders WHERE user=? AND created>?',
                (user, now - rate_window),
            ).fetchone()[0]
            if recent > rate_limit:
                raise RateLimitError()
            cur = con.execute(
                'INSERT INTO orders (user, kind, data, created) VALUES (?, ?, ?, ?)',
                (user, kind, json.dumps(data), now),
            )
            return int(cur.lastrowid)

    def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._db() as con:
            self._cleanup_con(con)
            row = con.execute('SELECT done, ok, result FROM orders WHERE id=?', (order_id,)).fetchone()
        if row is None:
            return None
        return self._format_order_result(row)

    def get_orders(self, order_ids: List[int]) -> Dict[str, Dict[str, Any]]:
        if not order_ids:
            return {}
        with self._lock, self._db() as con:
            self._cleanup_con(con)
            placeholders = ','.join('?' * len(order_ids))
            rows = con.execute(
                f'SELECT id, done, ok, result FROM orders WHERE id IN ({placeholders})',
                order_ids,
            ).fetchall()
        return {str(r['id']): self._format_order_result(r) for r in rows}

    # --- Covers ---

    def save_cover(self, name: str, data: bytes) -> None:
        self.files_dir.mkdir(parents=True, exist_ok=True)
        (self.files_dir / (file_key(name) + '.jpg')).write_bytes(data)

    def get_cover(self, key: str) -> Optional[bytes]:
        if not _COVER_KEY_RE.fullmatch(key):
            return None
        jpg = self.files_dir / (key + '.jpg')
        if not jpg.is_file():
            return None
        return jpg.read_bytes()

    # --- Uploads ---

    def append_upload_chunk(self, name: str, offset: int, data: bytes, last: bool) -> None:
        self.files_dir.mkdir(parents=True, exist_ok=True)
        key = file_key(name)
        part = self.files_dir / (key + '.part')
        with self._lock:
            size = part.stat().st_size if part.exists() else 0
            if offset == 0:
                size = 0
                part.write_bytes(b'')
            if offset != size:
                raise UploadOffsetError(size)
            with open(part, 'ab') as f:
                f.write(data)
            if not last:
                return
            z = self.files_dir / (key + '.zip')
            if not zipfile.is_zipfile(part):
                part.unlink(missing_ok=True)
                raise CorruptZipError()
            os.replace(part, z)
            with self._db() as con:
                con.execute(
                    'INSERT OR REPLACE INTO uploads (name, size, at, obj) VALUES (?, ?, ?, NULL)',
                    (name, z.stat().st_size, time.time()),
                )
                self._cleanup_con(con)

    def record_b2_upload(self, name: str, obj: str, size: int) -> None:
        with self._lock, self._db() as con:
            self._drop_upload(con, name)   # aeltere Fassung hier, falls vorhanden
            con.execute(
                'INSERT INTO uploads (name, size, at, obj) VALUES (?, ?, ?, ?)',
                (name, size, time.time(), obj),
            )

    def get_uploads_by_keys(self, keys: List[str]) -> Optional[List[Dict[str, Any]]]:
        if not keys:
            return None
        with self._lock, self._db() as con:
            by_key = {file_key(r['name']): dict(r) for r in con.execute('SELECT name, size, obj FROM uploads')}
        if not all(k in by_key for k in keys):
            return None
        return [by_key[k] for k in keys]

    def get_local_uploads(self, keys: List[str]) -> Optional[List[LocalUpload]]:
        if not keys:
            return None
        with self._lock, self._db() as con:
            by_key = {
                file_key(r['name']): r['name']
                for r in con.execute('SELECT name FROM uploads WHERE obj IS NULL')
            }
        out: List[LocalUpload] = []
        for k in keys:
            if k not in by_key:
                return None
            z = self.files_dir / (k + '.zip')
            if not z.is_file():
                return None
            size = z.stat().st_size
            out.append(LocalUpload(name=by_key[k], size=size, open_stream=lambda path=z: open(path, 'rb')))
        return out

    def delete_uploads(self, names: List[str]) -> None:
        with self._lock, self._db() as con:
            for n in names:
                self._drop_upload(con, n)

    # --- Persistent KV metadata (lib / lib_game manifests & guest code) ---

    def get_lib_manifest(self, kind: str) -> Optional[Dict[str, Any]]:
        with self._db() as con:
            return self._get(con, lib_kv_key(kind))

    def publish_lib_manifest(self, kind: str, info: Dict[str, Any]) -> Dict[str, Any]:
        kv_k = lib_kv_key(kind)
        with self._lock, self._db() as con:
            old = self._get(con, kv_k)
            if old and old.get('version', 0) > info['version']:
                raise StaleManifestError()
            record = {**info, 'kind': kind, 'at': time.time()}
            self._put(con, kv_k, record)
            return record

    def get_guest(self) -> Dict[str, Any]:
        with self._lock, self._db() as con:
            return self._get(con, 'guest') or {}

    def set_guest(self, code: str, created: float) -> Dict[str, Any]:
        info = {'code': code, 'created': created}
        with self._lock, self._db() as con:
            self._put(con, 'guest', info)
        return info

    def clear_guest(self) -> None:
        with self._lock, self._db() as con:
            con.execute("DELETE FROM kv WHERE k='guest'")

    # --- Maintenance ---

    def cleanup(self) -> None:
        with self._lock, self._db() as con:
            self._cleanup_con(con)
