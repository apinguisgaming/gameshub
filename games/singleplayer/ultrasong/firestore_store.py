"""Hybrid In-Memory + Firestore persistence for UltraSong on Cloud Run.

Designed for Cloud Run Starter Tier (single instance, single gunicorn worker with threads):
- Ephemeral live mailbox state (orders, PC heartbeat/songs, upload index) lives in memory
  under a threading.Lock.
- Covers and fallback chunked ZIPs live in a configurable temporary directory (default
  /tmp/ultrasong) with automatic cover cache capping.
- Only the 3 durable keys ('lib', 'lib_game', 'guest') are persisted to Firestore in the
  'ultrasong_meta' collection via a lightweight doc_backend exposing get_doc / set_doc /
  delete_doc (compatible with storage.get_storage() when STORAGE_BACKEND=firestore).
"""
import copy
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional
import zipfile

from .store import (
    CorruptZipError,
    LocalUpload,
    ONLINE_S,
    ORDER_TTL,
    PCOfflineError,
    RateLimitError,
    SongNotFoundError,
    StaleManifestError,
    UPLOAD_KEEP_S,
    UltraSongStore,
    UploadOffsetError,
    _COVER_KEY_RE,
    file_key,
    lib_kv_key,
    valid_name,
)

logger = logging.getLogger(__name__)

META_COLLECTION = 'ultrasong_meta'
CONFIG_COLLECTION = 'system_config'
CONFIG_DOC_ID = 'ultrasong'
DEFAULT_FILES_DIR = Path('/tmp/ultrasong')
DEFAULT_MAX_COVERS = 200
_CONFIG_CACHE_TTL = 300.0

_config_lock = threading.Lock()
_config_cache: Optional[Dict[str, Any]] = None
_config_cache_at: float = 0.0


def _resolve_doc_backend(doc_backend: Any = None) -> Any:
    if doc_backend is not None:
        return doc_backend
    from storage import get_storage
    return get_storage()


def clear_ultrasong_config_cache() -> None:
    """Clear the cached system_config/ultrasong Firestore document."""
    global _config_cache, _config_cache_at
    with _config_lock:
        _config_cache = None
        _config_cache_at = 0.0


def get_ultrasong_config(
    key: str,
    default: str = '',
    *,
    doc_backend: Any = None,
) -> str:
    """Return an UltraSong setting from env, falling back to Firestore system_config/ultrasong.

    Checks os.environ first (returning immediately when the env var is set so local/env
    behavior is unchanged). Only when unset does it consult the cached Firestore document
    `system_config/ultrasong` (if STORAGE_BACKEND=firestore or a doc_backend is injected).
    """
    env_val = os.environ.get(key)
    if env_val is not None:
        return env_val

    if doc_backend is None and os.environ.get('STORAGE_BACKEND', '').lower() != 'firestore':
        return default

    global _config_cache, _config_cache_at
    now = time.time()
    doc: Optional[Dict[str, Any]] = None
    with _config_lock:
        if doc_backend is None and _config_cache is not None and (now - _config_cache_at) < _CONFIG_CACHE_TTL:
            doc = _config_cache

    if doc is None:
        try:
            backend = _resolve_doc_backend(doc_backend)
            fetched = backend.get_doc(CONFIG_COLLECTION, CONFIG_DOC_ID)
            doc = fetched if isinstance(fetched, dict) else {}
            if doc_backend is None:
                with _config_lock:
                    _config_cache = doc
                    _config_cache_at = now
        except Exception as exc:
            logger.warning(f'[UltraSongConfig] Failed loading {CONFIG_COLLECTION}/{CONFIG_DOC_ID}: {exc}')
            return default

    val = doc.get(key)
    return str(val) if val is not None else default


class HybridFirestoreUltraSongStore(UltraSongStore):
    """In-memory mailbox + temp files + Firestore persistence for durable UltraSong metadata."""

    def __init__(
        self,
        files_dir: Path | str = DEFAULT_FILES_DIR,
        *,
        doc_backend: Any = None,
        online_s: float = ONLINE_S,
        order_ttl: float = ORDER_TTL,
        upload_keep_s: float = UPLOAD_KEEP_S,
        max_covers: int = DEFAULT_MAX_COVERS,
    ):
        self.files_dir = Path(files_dir)
        self._doc_backend = doc_backend
        self.online_s = online_s
        self.order_ttl = order_ttl
        self.upload_keep_s = upload_keep_s
        self.max_covers = max_covers

        self._lock = threading.Lock()
        self._next_order_id: int = 1
        self._orders: Dict[int, Dict[str, Any]] = {}
        self._pc: Dict[str, Any] = {}
        self._pc_songs: Dict[str, Dict[str, Any]] = {}
        self._uploads: Dict[str, Dict[str, Any]] = {}
        self._meta_cache: Dict[str, Optional[Dict[str, Any]]] = {}

    def _backend(self) -> Any:
        if self._doc_backend is None:
            self._doc_backend = _resolve_doc_backend()
        return self._doc_backend

    # --- Durable meta helpers (ONLY 'lib', 'lib_game', 'guest') ---

    def _meta_get_locked(self, key: str) -> Optional[Dict[str, Any]]:
        if key in self._meta_cache:
            cached = self._meta_cache[key]
            return copy.deepcopy(cached) if cached is not None else None
        doc = self._backend().get_doc(META_COLLECTION, key)
        normalized = copy.deepcopy(doc) if isinstance(doc, dict) else None
        self._meta_cache[key] = normalized
        return copy.deepcopy(normalized) if normalized is not None else None

    def _meta_set_locked(self, key: str, data: Dict[str, Any]) -> Dict[str, Any]:
        record = copy.deepcopy(data)
        self._backend().set_doc(META_COLLECTION, key, record)
        self._meta_cache[key] = copy.deepcopy(record)
        return record

    def _meta_delete_locked(self, key: str) -> None:
        self._backend().delete_doc(META_COLLECTION, key)
        self._meta_cache[key] = None

    def invalidate_meta_cache(self, key: Optional[str] = None) -> None:
        """Clear cached durable metadata entry (or all entries when key is None)."""
        with self._lock:
            if key is None:
                self._meta_cache.clear()
            else:
                self._meta_cache.pop(key, None)

    # --- Internal helpers (caller must hold self._lock) ---

    def _pc_state_locked(self) -> Dict[str, Any]:
        pc = self._pc
        online = bool(pc) and not pc.get('bye') and (time.time() - pc.get('seen', 0)) < self.online_s
        return {
            'online': online,
            'since': pc.get('since') if online else None,
            'jobs': list(pc.get('jobs', [])),
        }

    def _drop_upload_locked(self, name: str) -> None:
        (self.files_dir / (file_key(name) + '.zip')).unlink(missing_ok=True)
        self._uploads.pop(name, None)

    def _cleanup_locked(self) -> None:
        now = time.time()
        for oid, order in list(self._orders.items()):
            if order['done'] is None and order['taken'] is None and order['created'] < now - self.order_ttl:
                order['done'] = now
                order['ok'] = False
                order['result'] = 'Der PC zu Hause hat nicht reagiert.'
            elif order['created'] < now - 3600:
                del self._orders[oid]

        for name, info in list(self._uploads.items()):
            if info['at'] < now - self.upload_keep_s:
                self._drop_upload_locked(name)

        if self.files_dir.is_dir():
            keep = {file_key(name) + '.zip' for name in self._uploads}
            keep |= {file_key(name) + '.jpg' for name in self._pc_songs}
            for f in self.files_dir.iterdir():
                try:
                    if f.name not in keep and f.stat().st_mtime < now - 3600:
                        f.unlink(missing_ok=True)
                except OSError:
                    pass

    def _cap_covers_locked(self) -> None:
        if self.max_covers <= 0 or not self.files_dir.is_dir():
            return
        covers = []
        for f in self.files_dir.iterdir():
            if f.suffix == '.jpg' and f.is_file():
                try:
                    covers.append((f.stat().st_mtime, f))
                except OSError:
                    pass
        if len(covers) <= self.max_covers:
            return
        covers.sort(key=lambda item: item[0])
        for _, stale in covers[: len(covers) - self.max_covers]:
            stale.unlink(missing_ok=True)

    @staticmethod
    def _format_order_result(order: Dict[str, Any]) -> Dict[str, Any]:
        if order['done'] is None:
            return {'done': False}
        ok = bool(order['ok'])
        res = order['result']
        return {
            'done': True,
            'ok': ok,
            'data': res if ok else None,
            'error': None if ok else res,
        }

    # --- PC state & sync ---

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            self._cleanup_locked()
            pc = self._pc_state_locked()
            songs = sorted(self._pc_songs.values(), key=lambda s: s['created'], reverse=True)
            out_songs = []
            for s in songs:
                key = file_key(s['name'])
                out_songs.append({
                    'name': s['name'],
                    'size': s['size'],
                    'created': s['created'],
                    'key': key,
                    'cover': int((self.files_dir / (key + '.jpg')).is_file()),
                })
        return {
            'pc': {'online': pc['online'], 'since': pc['since']},
            'jobs': pc['jobs'],
            'songs': out_songs,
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
        with self._lock:
            for res in results or []:
                oid = res.get('id')
                order = self._orders.get(oid)
                if order is not None and order['done'] is None:
                    order['done'] = now
                    order['ok'] = bool(res.get('ok'))
                    order['result'] = res.get('data') if res.get('ok') else res.get('error')

            job_list = jobs if isinstance(jobs, list) else []
            self._pc = {'seen': now, 'since': since, 'bye': bool(bye), 'jobs': job_list[-20:]}

            if bye:
                for name in list(self._pc_songs):
                    (self.files_dir / (file_key(name) + '.jpg')).unlink(missing_ok=True)
                self._pc_songs.clear()
                return {'ok': True}

            if isinstance(songs, list):
                new_songs: Dict[str, Dict[str, Any]] = {}
                for s in songs[:200]:
                    if isinstance(s, dict) and valid_name(s.get('name')):
                        name = s['name']
                        new_songs[name] = {
                            'name': name,
                            'size': int(s.get('size') or 0),
                            'created': float(s.get('created') or 0),
                        }
                self._pc_songs = new_songs

            self._cleanup_locked()

            commands = []
            for oid in sorted(self._orders):
                order = self._orders[oid]
                if order['taken'] is None and order['done'] is None:
                    order['taken'] = now
                    commands.append({
                        'id': oid,
                        'kind': order['kind'],
                        'data': copy.deepcopy(order['data']),
                    })

            covers = [
                name
                for name in self._pc_songs
                if (self.files_dir / (file_key(name) + '.jpg')).is_file()
            ]

        return {'commands': commands, 'covers': covers}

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
        with self._lock:
            if not self._pc_state_locked()['online']:
                raise PCOfflineError()
            if require_known_songs:
                if not set(data['names']) <= set(self._pc_songs.keys()):
                    raise SongNotFoundError()
            recent = sum(
                1 for o in self._orders.values()
                if o['user'] == user and o['created'] > now - rate_window
            )
            if recent > rate_limit:
                raise RateLimitError()
            oid = self._next_order_id
            self._next_order_id += 1
            self._orders[oid] = {
                'id': oid,
                'user': user,
                'kind': kind,
                'data': copy.deepcopy(data),
                'created': now,
                'taken': None,
                'done': None,
                'ok': False,
                'result': None,
            }
            return oid

    def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._cleanup_locked()
            order = self._orders.get(order_id)
            if order is None:
                return None
            return self._format_order_result(order)

    def get_orders(self, order_ids: List[int]) -> Dict[str, Dict[str, Any]]:
        if not order_ids:
            return {}
        with self._lock:
            self._cleanup_locked()
            out: Dict[str, Dict[str, Any]] = {}
            for oid in order_ids:
                order = self._orders.get(oid)
                if order is not None:
                    out[str(oid)] = self._format_order_result(order)
            return out

    # --- Covers ---

    def save_cover(self, name: str, data: bytes) -> None:
        with self._lock:
            self.files_dir.mkdir(parents=True, exist_ok=True)
            (self.files_dir / (file_key(name) + '.jpg')).write_bytes(data)
            self._cap_covers_locked()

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
            self._uploads[name] = {
                'name': name,
                'size': z.stat().st_size,
                'at': time.time(),
                'obj': None,
            }
            self._cleanup_locked()

    def record_b2_upload(self, name: str, obj: str, size: int) -> None:
        with self._lock:
            self._drop_upload_locked(name)
            self._uploads[name] = {
                'name': name,
                'size': size,
                'at': time.time(),
                'obj': obj,
            }

    def get_uploads_by_keys(self, keys: List[str]) -> Optional[List[Dict[str, Any]]]:
        if not keys:
            return None
        with self._lock:
            by_key = {
                file_key(name): {'name': info['name'], 'size': info['size'], 'obj': info['obj']}
                for name, info in self._uploads.items()
            }
        if not all(k in by_key for k in keys):
            return None
        return [by_key[k] for k in keys]

    def get_local_uploads(self, keys: List[str]) -> Optional[List[LocalUpload]]:
        if not keys:
            return None
        with self._lock:
            by_key = {
                file_key(name): name
                for name, info in self._uploads.items()
                if info.get('obj') is None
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
        with self._lock:
            for name in names:
                self._drop_upload_locked(name)

    # --- Durable metadata (lib / lib_game manifests & guest code) ---

    def get_lib_manifest(self, kind: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._meta_get_locked(lib_kv_key(kind))

    def publish_lib_manifest(self, kind: str, info: Dict[str, Any]) -> Dict[str, Any]:
        kv_k = lib_kv_key(kind)
        with self._lock:
            old = self._meta_get_locked(kv_k)
            if old and old.get('version', 0) > info['version']:
                raise StaleManifestError()
            record = {**info, 'kind': kind, 'at': time.time()}
            return self._meta_set_locked(kv_k, record)

    def get_guest(self) -> Dict[str, Any]:
        with self._lock:
            return self._meta_get_locked('guest') or {}

    def set_guest(self, code: str, created: float) -> Dict[str, Any]:
        info = {'code': code, 'created': created}
        with self._lock:
            return self._meta_set_locked('guest', info)

    def clear_guest(self) -> None:
        with self._lock:
            self._meta_delete_locked('guest')

    # --- Maintenance ---

    def cleanup(self) -> None:
        with self._lock:
            self._cleanup_locked()
