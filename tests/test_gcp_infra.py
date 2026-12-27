"""Unit tests for Google Cloud infra: HybridFirestoreUltraSongStore, config fallback, and Cloud Run Maps logging."""
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

from flask import Flask

from engine import maps_logger
from games.singleplayer.ultrasong import firestore_store, routes
from games.singleplayer.ultrasong.firestore_store import (
    CONFIG_COLLECTION,
    CONFIG_DOC_ID,
    HybridFirestoreUltraSongStore,
    META_COLLECTION,
    clear_ultrasong_config_cache,
    get_ultrasong_config,
)
from games.singleplayer.ultrasong.store import (
    CorruptZipError,
    PCOfflineError,
    RateLimitError,
    SQLiteUltraSongStore,
    SongNotFoundError,
    StaleManifestError,
    UploadOffsetError,
    file_key,
)


class FakeDocBackend:
    """In-memory fake matching FirestoreStorage's get_doc/set_doc/delete_doc contract."""

    def __init__(self, initial=None):
        self.docs = dict(initial or {})
        self.get_calls = 0
        self.set_calls = 0
        self.delete_calls = 0

    def get_doc(self, collection: str, doc_id: str):
        self.get_calls += 1
        doc = self.docs.get((collection, doc_id))
        return json.loads(json.dumps(doc)) if doc is not None else None

    def set_doc(self, collection: str, doc_id: str, data: dict):
        self.set_calls += 1
        self.docs[(collection, doc_id)] = json.loads(json.dumps(data))

    def delete_doc(self, collection: str, doc_id: str):
        self.delete_calls += 1
        self.docs.pop((collection, doc_id), None)


def _make_zip_bytes(filename: str = 'song.txt', content: bytes = b'#TITLE:Test\n') -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr(filename, content)
    return buf.getvalue()


class HybridFirestoreUltraSongStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.files_dir = Path(self.tmp.name) / 'ultrasong'
        self.backend = FakeDocBackend()
        self.store = HybridFirestoreUltraSongStore(
            files_dir=self.files_dir,
            doc_backend=self.backend,
            online_s=10.0,
            order_ttl=30.0,
            upload_keep_s=3600.0,
            max_covers=3,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_orders_and_pc_sync_lifecycle(self):
        with self.assertRaises(PCOfflineError):
            self.store.create_order('alice', 'search', {'q': 'queen'})

        sync = self.store.pc_sync(
            since=1234.0,
            jobs=[{'id': 'j1', 'state': 'running'}],
            songs=[{'name': 'Artist - Song', 'size': 42, 'created': 100.0}],
        )
        self.assertEqual(sync['commands'], [])
        self.assertEqual(sync['covers'], [])

        state = self.store.get_state()
        self.assertTrue(state['pc']['online'])
        self.assertEqual(state['pc']['since'], 1234.0)
        self.assertEqual(len(state['songs']), 1)
        self.assertEqual(state['songs'][0]['cover'], 0)

        # Unknown song rejected when require_known_songs=True
        with self.assertRaises(SongNotFoundError):
            self.store.create_order(
                'alice', 'fetch', {'names': ['Missing - Song']}, require_known_songs=True
            )

        # Valid order picked up by PC sync and answered
        oid = self.store.create_order(
            'alice', 'fetch', {'names': ['Artist - Song']}, require_known_songs=True
        )
        self.assertEqual(self.store.get_order(oid), {'done': False})

        sync2 = self.store.pc_sync(since=1234.0)
        self.assertEqual(len(sync2['commands']), 1)
        self.assertEqual(sync2['commands'][0]['id'], oid)
        self.assertEqual(sync2['commands'][0]['kind'], 'fetch')

        # Second sync without answering does not re-emit taken order
        sync3 = self.store.pc_sync(since=1234.0)
        self.assertEqual(sync3['commands'], [])

        self.store.pc_sync(since=1234.0, results=[{'id': oid, 'ok': True, 'data': {'ready': True}}])
        res = self.store.get_order(oid)
        self.assertEqual(res, {'done': True, 'ok': True, 'data': {'ready': True}, 'error': None})
        self.assertEqual(self.store.get_orders([oid, 999]), {str(oid): res})

        # Rate limit check
        self.store.create_order('bob', 'search', {'q': 'a'}, rate_limit=1)
        self.store.create_order('bob', 'search', {'q': 'b'}, rate_limit=1)
        with self.assertRaises(RateLimitError):
            self.store.create_order('bob', 'search', {'q': 'c'}, rate_limit=1)

        # Verify zero Firestore writes occurred for live orders/PC state
        self.assertEqual(self.backend.set_calls, 0)
        self.assertEqual(self.backend.get_calls, 0)

    def test_order_ttl_expiry(self):
        store = HybridFirestoreUltraSongStore(
            files_dir=self.files_dir,
            doc_backend=self.backend,
            online_s=10.0,
            order_ttl=0.05,
        )
        store.pc_sync(since=1.0)
        oid = store.create_order('alice', 'search', {'q': 'slow'})
        time.sleep(0.08)
        res = store.get_order(oid)
        self.assertTrue(res['done'])
        self.assertFalse(res['ok'])
        self.assertIsNotNone(res['error'])

    def test_covers_cap_and_bye_cleanup(self):
        self.store.pc_sync(
            since=1.0,
            songs=[{'name': f'Song {i}', 'size': 10, 'created': float(i)} for i in range(4)],
        )
        for i in range(4):
            self.store.save_cover(f'Song {i}', f'jpg-{i}'.encode())
            # Ensure distinct mtimes for deterministic eviction
            p = self.files_dir / (file_key(f'Song {i}') + '.jpg')
            os.utime(p, (1000 + i, 1000 + i))

        # max_covers=3 -> Song 0 should be evicted
        self.assertIsNone(self.store.get_cover(file_key('Song 0')))
        self.assertEqual(self.store.get_cover(file_key('Song 3')), b'jpg-3')
        self.assertIsNone(self.store.get_cover('invalid-key'))

        state = self.store.get_state()
        self.assertFalse(any(s['name'] == 'Song 0' and s['cover'] for s in state['songs']))
        self.assertTrue(any(s['name'] == 'Song 3' and s['cover'] for s in state['songs']))

        # bye=True clears songs and covers
        self.store.pc_sync(bye=True)
        self.assertEqual(self.store.get_state()['songs'], [])
        self.assertIsNone(self.store.get_cover(file_key('Song 3')))

    def test_chunked_and_b2_uploads(self):
        name = 'Artist - Track'
        key = file_key(name)
        zip_bytes = _make_zip_bytes()
        mid = len(zip_bytes) // 2

        with self.assertRaises(UploadOffsetError) as ctx:
            self.store.append_upload_chunk(name, 5, zip_bytes[:5], False)
        self.assertEqual(ctx.exception.expected_offset, 0)

        self.store.append_upload_chunk(name, 0, zip_bytes[:mid], False)
        self.store.append_upload_chunk(name, mid, zip_bytes[mid:], True)

        local = self.store.get_local_uploads([key])
        self.assertIsNotNone(local)
        self.assertEqual(len(local), 1)
        with local[0].open_stream() as f:
            self.assertEqual(f.read(), zip_bytes)

        meta = self.store.get_uploads_by_keys([key])
        self.assertEqual(meta[0]['name'], name)
        self.assertIsNone(meta[0]['obj'])

        # Corrupt ZIP raises CorruptZipError
        with self.assertRaises(CorruptZipError):
            self.store.append_upload_chunk('Bad Song', 0, b'not-a-zip', True)

        # Recording B2 upload replaces previous local copy
        self.store.record_b2_upload(name, f'songs/{key}-123.zip', 999)
        self.assertIsNone(self.store.get_local_uploads([key]))
        self.assertFalse((self.files_dir / (key + '.zip')).exists())
        b2_meta = self.store.get_uploads_by_keys([key])
        self.assertEqual(b2_meta[0]['obj'], f'songs/{key}-123.zip')
        self.assertEqual(b2_meta[0]['size'], 999)

        self.store.delete_uploads([name])
        self.assertIsNone(self.store.get_uploads_by_keys([key]))

    def test_durable_keys_persist_across_restart_and_cache(self):
        # Initially empty; cached so second read does not hit Firestore again
        self.assertIsNone(self.store.get_lib_manifest('lib'))
        self.assertIsNone(self.store.get_lib_manifest('lib'))
        self.assertEqual(self.backend.get_calls, 1)

        info_v2 = {'version': 2, 'files': 10, 'bytes': 2048, 'size': 512}
        self.store.publish_lib_manifest('lib', info_v2)
        with self.assertRaises(StaleManifestError):
            self.store.publish_lib_manifest('lib', {'version': 1, 'files': 5, 'bytes': 100, 'size': 50})

        game_v1 = {'version': 1, 'files': 3, 'bytes': 1000, 'size': 300}
        self.store.publish_lib_manifest('game', game_v1)
        self.store.set_guest('ABCD1234', 1700000000.0)

        # Verify ONLY the 3 durable keys were stored in ultrasong_meta
        keys = sorted(doc_id for (col, doc_id) in self.backend.docs if col == META_COLLECTION)
        self.assertEqual(keys, ['guest', 'lib', 'lib_game'])

        # Simulate Cloud Run container restart with a fresh store instance
        restarted = HybridFirestoreUltraSongStore(
            files_dir=Path(self.tmp.name) / 'ultrasong_new',
            doc_backend=self.backend,
        )
        self.assertEqual(restarted.get_lib_manifest('lib')['version'], 2)
        self.assertEqual(restarted.get_lib_manifest('game')['version'], 1)
        self.assertEqual(restarted.get_guest()['code'], 'ABCD1234')

        # Repeated reads served from cache
        gets_before = self.backend.get_calls
        self.assertEqual(restarted.get_lib_manifest('lib')['version'], 2)
        self.assertEqual(restarted.get_guest()['code'], 'ABCD1234')
        self.assertEqual(self.backend.get_calls, gets_before)

        restarted.clear_guest()
        self.assertEqual(restarted.get_guest(), {})
        self.assertNotIn((META_COLLECTION, 'guest'), self.backend.docs)


class UltraSongConfigAndRoutesTests(unittest.TestCase):
    def tearDown(self):
        clear_ultrasong_config_cache()
        routes.set_store(None)
        routes._default_firestore_store = None

    def test_get_ultrasong_config_env_precedence_and_firestore_fallback(self):
        fake = FakeDocBackend({
            (CONFIG_COLLECTION, CONFIG_DOC_ID): {
                'ULTRASONG_PC_KEY': 'fs-pc-key',
                'ULTRASONG_CLIENT_KEY': 'fs-client-key',
                'ULTRASONG_B2_BUCKET': 'my-bucket',
            }
        })
        clear_ultrasong_config_cache()
        with patch.dict(os.environ, {'STORAGE_BACKEND': 'firestore'}, clear=False):
            os.environ.pop('ULTRASONG_PC_KEY', None)
            os.environ.pop('ULTRASONG_CLIENT_KEY', None)
            with patch.object(firestore_store, '_resolve_doc_backend', return_value=fake):
                self.assertEqual(get_ultrasong_config('ULTRASONG_PC_KEY'), 'fs-pc-key')
                # Second call uses cache
                self.assertEqual(get_ultrasong_config('ULTRASONG_CLIENT_KEY'), 'fs-client-key')
                self.assertEqual(fake.get_calls, 1)
                self.assertEqual(get_ultrasong_config('ULTRASONG_MISSING', 'fallback'), 'fallback')

            # Env var always overrides Firestore
            with patch.dict(os.environ, {'ULTRASONG_PC_KEY': 'env-pc-key'}, clear=False):
                self.assertEqual(get_ultrasong_config('ULTRASONG_PC_KEY', doc_backend=fake), 'env-pc-key')

    def test_routes_get_store_auto_selects_backend(self):
        routes.set_store(None)
        routes._default_firestore_store = None

        with patch.dict(os.environ, {'STORAGE_BACKEND': 'sqlite'}, clear=False):
            self.assertIsInstance(routes.get_store(), SQLiteUltraSongStore)

        with patch.dict(os.environ, {'STORAGE_BACKEND': 'firestore'}, clear=False):
            self.assertIsInstance(routes.get_store(), HybridFirestoreUltraSongStore)


class CloudRunMapsLoggerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self.tmp.name) / 'logs'
        self.log_file = self.log_dir / 'maps_requests.log'
        self.app = Flask(__name__)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cloud_run_logs_structured_json_without_file(self):
        with (
            patch.object(maps_logger, 'MAPS_LOG_DIR', self.log_dir),
            patch.object(maps_logger, 'MAPS_LOG_FILE', self.log_file),
            patch.object(maps_logger, 'get_storage') as mock_storage,
            patch.dict(os.environ, {'K_SERVICE': 'gamehub'}, clear=False),
            self.assertLogs(maps_logger.logger.name, level='INFO') as cm,
        ):
            mock_storage.return_value.log_maps_request.return_value = 42
            with self.app.test_request_context(
                '/geo-bingo/',
                headers={'X-Forwarded-For': '203.0.113.10, 10.0.0.1', 'User-Agent': 'TestAgent/1.0'},
            ):
                from flask import request
                res = maps_logger.record_maps_request(
                    request, username='alice', page='/geo-bingo/', user_id=1, action='sdk_init'
                )
            maps_logger.log_maps_penalty('alice', '203.0.113.10', 2, '10m', 'Spam')

        self.assertTrue(res['success'])
        self.assertEqual(res['log_id'], 42)
        self.assertFalse(self.log_file.exists())

        records = [json.loads(r.getMessage()) for r in cm.records]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]['event'], 'maps_request')
        self.assertEqual(records[0]['username'], 'alice')
        self.assertEqual(records[0]['ip_address'], '203.0.113.10')
        self.assertEqual(records[0]['action'], 'sdk_init')
        self.assertEqual(records[1]['event'], 'maps_penalty')
        self.assertEqual(records[1]['severity'], 'WARNING')
        self.assertEqual(records[1]['strike'], 2)

    def test_local_mode_writes_log_file(self):
        env_clean = {k: v for k, v in os.environ.items() if k != 'K_SERVICE'}
        with (
            patch.object(maps_logger, 'MAPS_LOG_DIR', self.log_dir),
            patch.object(maps_logger, 'MAPS_LOG_FILE', self.log_file),
            patch.object(maps_logger, 'get_storage') as mock_storage,
            patch.dict(os.environ, env_clean, clear=True),
        ):
            mock_storage.return_value.log_maps_request.return_value = 7
            with self.app.test_request_context('/geo-bingo/'):
                from flask import request
                maps_logger.record_maps_request(request, username='bob', page='/geo-bingo/')
            maps_logger.log_maps_penalty('bob', '127.0.0.1', 1, '5m', 'Rate')

        self.assertTrue(self.log_file.exists())
        text = self.log_file.read_text(encoding='utf-8')
        self.assertIn('USER="bob"', text)
        self.assertIn('PENALTY USER="bob"', text)


if __name__ == '__main__':
    unittest.main()
