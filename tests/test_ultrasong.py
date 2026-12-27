"""UltraSong-Briefkasten: Bestellen, Abholen durch den PC, Hochladen, Herunterladen.

Laeuft gegen ein temporaeres DATA_DIR, die echte Datenbank bleibt unberuehrt:
    python -m unittest tests.test_ultrasong
"""
import io
import os
import sys
import tempfile
import unittest
import zipfile

_TMP = tempfile.mkdtemp(prefix='ultrasong-test-')
os.environ['DATA_DIR'] = _TMP
os.environ['ULTRASONG_PC_KEY'] = 'test-pc-key'
os.environ['ULTRASONG_CLIENT_KEY'] = 'test-client-key'
os.environ.pop('ULTRASONG_USERS', None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask_app import app  # noqa: E402

for _k in ('BUCKET', 'ENDPOINT', 'KEY_ID', 'KEY'):   # die lokale .env darf kein echtes B2 einschalten
    os.environ.pop('ULTRASONG_B2_' + _k, None)

PC = {'X-PC-Key': 'test-pc-key'}
CLIENT = {'X-Client-Key': 'test-client-key'}


def _song_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('A - B/A - B.txt', '#TITLE:B\n')
        z.writestr('A - B/A - B.mp3', os.urandom(300_000))
        z.writestr('A - B/A - B [CO].jpg', b'\xff\xd8jpeg')
    return buf.getvalue()


class UltraSongTests(unittest.TestCase):
    def setUp(self):
        app.config['TESTING'] = True
        self.user = app.test_client()
        self.user.post('/api/auth/register', json={'username': 'SingTester', 'password': 'Passwort123!', 'avatar': 'avatar_1'})
        r = self.user.post('/api/auth/login', json={'username': 'SingTester', 'password': 'Passwort123!'})
        self.assertEqual(r.status_code, 200)
        token = (r.get_json() or {}).get('token')
        self.auth = {'X-Auth-Token': token} if token else {}
        self.pc = app.test_client()

    def get(self, path):
        return self.user.get(path, headers=self.auth)

    def post(self, path, body):
        return self.user.post(path, json=body, headers=self.auth)

    def sync(self, **body):
        r = self.pc.post('/ultrasong/pc/sync', json={'since': 1.0, 'jobs': [], **body}, headers=PC)
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def test_page_needs_login(self):
        anon = app.test_client()
        self.assertEqual(anon.get('/ultrasong/api/state').status_code, 401)
        self.assertEqual(self.get('/ultrasong/').status_code, 200)

    def test_pc_key_required(self):
        self.assertEqual(self.pc.post('/ultrasong/pc/sync', json={}).status_code, 403)
        self.assertEqual(self.pc.post('/ultrasong/pc/sync', json={}, headers={'X-PC-Key': 'falsch'}).status_code, 403)
        self.assertEqual(self.pc.post('/ultrasong/pc/upload?name=x&offset=0&last=1', data=b'x').status_code, 403)

    def test_order_roundtrip(self):
        self.sync(bye=True)
        self.assertFalse(self.get('/ultrasong/api/state').get_json()['pc']['online'])
        self.assertEqual(self.post('/ultrasong/api/order', {'kind': 'search', 'data': {'q': 'x'}}).status_code, 503)

        self.sync()
        self.assertTrue(self.get('/ultrasong/api/state').get_json()['pc']['online'])
        self.assertEqual(self.post('/ultrasong/api/order', {'kind': 'delete', 'data': {}}).status_code, 400)
        self.assertEqual(self.post('/ultrasong/api/order', {'kind': 'create', 'data': {'id': '../x', 'artist': 'A', 'title': 'B'}}).status_code, 400)
        oid = self.post('/ultrasong/api/order', {'kind': 'search', 'data': {'q': 'Tream München'}}).get_json()['id']
        self.assertFalse(self.get(f'/ultrasong/api/order/{oid}').get_json()['done'])

        cmds = self.sync()['commands']
        self.assertEqual([(c['id'], c['kind'], c['data']) for c in cmds], [(oid, 'search', {'q': 'Tream München'})])
        self.assertEqual(self.sync()['commands'], [])  # nur einmal ausgeliefert

        self.sync(results=[{'id': oid, 'ok': True, 'data': [{'id': 'abcdefghijk', 'title': 'T'}]}],
                  jobs=[{'key': 'k1', 'artist': 'A', 'title': 'B', 'status': 'laeuft', 'stage': 'noten'}])
        r = self.get(f'/ultrasong/api/order/{oid}').get_json()
        self.assertEqual(r, {'done': True, 'ok': True, 'data': [{'id': 'abcdefghijk', 'title': 'T'}], 'error': None})
        self.assertEqual(self.get('/ultrasong/api/state').get_json()['jobs'][0]['stage'], 'noten')

    def upload(self, name, data):
        url = '/ultrasong/pc/upload?name=' + name.replace(' ', '%20')
        half = len(data) // 2
        self.assertEqual(self.pc.post(f'{url}&offset=0&last=0', data=data[:half], headers=PC).status_code, 200)
        self.assertEqual(self.pc.post(f'{url}&offset=5&last=0', data=b'x', headers=PC).status_code, 409)
        self.assertEqual(self.pc.post(f'{url}&offset={half}&last=1', data=data[half:], headers=PC).status_code, 200)

    def test_fetch_download_then_gone(self):
        """Songliste vom PC, ZIP erst auf Bestellung, nach komplettem Download wieder weg."""
        from games.singleplayer.ultrasong.routes import FILES
        name, data = 'A - B', _song_zip()
        self.sync(songs=[{'name': name, 'created': 5.0, 'size': len(data)}])
        self.assertEqual(self.pc.post('/ultrasong/pc/cover?name=A%20-%20B', data=b'\xff\xd8jpeg', headers=PC).status_code, 200)
        self.assertEqual(self.sync(songs=[{'name': name, 'created': 5.0, 'size': len(data)}])['covers'], [name])
        song = self.get('/ultrasong/api/state').get_json()['songs'][0]
        self.assertEqual((song['name'], song['cover']), (name, 1))
        self.assertEqual(self.get(f"/ultrasong/cover/{song['key']}").data, b'\xff\xd8jpeg')

        self.assertEqual(self.get(f"/ultrasong/dl/{song['key']}").status_code, 404)   # noch nicht hochgeladen
        self.assertEqual(self.post('/ultrasong/api/order', {'kind': 'fetch', 'data': {'names': ['X - Y']}}).status_code, 404)
        oid = self.post('/ultrasong/api/order', {'kind': 'fetch', 'data': {'names': [name]}}).get_json()['id']
        self.assertEqual(self.sync()['commands'][0]['data'], {'names': [name]})
        self.upload(name, data)
        self.sync(results=[{'id': oid, 'ok': True, 'data': {'ok': True}}])
        self.assertTrue(self.get(f'/ultrasong/api/order/{oid}').get_json()['ok'])

        r = self.get(f"/ultrasong/dl/{song['key']}")
        self.assertEqual(r.data, data)
        r.close()
        self.assertFalse((FILES / (song['key'] + '.zip')).exists())                   # nach dem Download geloescht
        self.assertEqual(self.get(f"/ultrasong/dl/{song['key']}").status_code, 404)

        self.upload(name, data)                                                         # mehrere auf einmal
        self.upload('C - D', data)
        from games.singleplayer.ultrasong.routes import _file_key
        keys = f"{song['key']},{_file_key('C - D')}"
        allz = zipfile.ZipFile(io.BytesIO(self.get(f'/ultrasong/dl-all?keys={keys}').data))
        self.assertIn('A - B/A - B.mp3', allz.namelist())
        self.assertIsNone(allz.testzip())
        self.assertEqual(self.get(f'/ultrasong/dl-all?keys={keys}').status_code, 404)  # auch weg
        self.assertEqual(self.pc.post('/ultrasong/pc/upload?name=..&offset=0&last=1', data=b'x', headers=PC).status_code, 400)

        self.sync(bye=True)                                                             # PC aus: nichts bleibt liegen
        self.assertFalse((FILES / (song['key'] + '.jpg')).exists())
        self.sync()
        self.assertEqual(self.get('/ultrasong/api/state').get_json()['songs'], [])

    def test_stop_only_admin(self):
        from storage import get_storage
        self.sync()
        self.assertFalse(self.get('/ultrasong/api/state').get_json()['admin'])
        self.assertEqual(self.post('/ultrasong/api/order', {'kind': 'stop', 'data': {}}).status_code, 403)
        with get_storage()._get_conn() as conn:
            conn.execute("UPDATE users SET role='admin' WHERE username='SingTester'")
        from apps.auth.decorators import invalidate_auth_cache
        invalidate_auth_cache()
        self.assertTrue(self.get('/ultrasong/api/state').get_json()['admin'])
        self.assertEqual(self.post('/ultrasong/api/order', {'kind': 'stop', 'data': {}}).status_code, 200)
        with get_storage()._get_conn() as conn:
            conn.execute("UPDATE users SET role='user' WHERE username='SingTester'")
        invalidate_auth_cache()

    def test_user_allowlist(self):
        os.environ['ULTRASONG_USERS'] = 'jemand_anders'
        try:
            self.assertEqual(self.get('/ultrasong/api/state').status_code, 403)
        finally:
            os.environ.pop('ULTRASONG_USERS')

    def test_client_key(self):
        """UltraStar Deluxe bestellt mit X-Client-Key statt Login, mehrere Ergebnisse in einer Anfrage."""
        game = app.test_client()
        self.sync()
        self.assertEqual(game.get('/ultrasong/api/state', headers={'X-Client-Key': 'falsch'}).status_code, 401)
        st = game.get('/ultrasong/api/state', headers=CLIENT).get_json()
        self.assertTrue(st['pc']['online'])
        self.assertFalse(st['admin'])
        ids = [game.post('/ultrasong/api/order', headers=CLIENT, json={
            'kind': 'lyrics', 'data': {'artist': 'Tream', 'title': t}}).get_json()['id']
            for t in ('Drago Augustino', 'Drago Augustino (Acoustic)')]
        self.assertEqual(game.post('/ultrasong/api/order', headers=CLIENT, json={'kind': 'stop', 'data': {}}).status_code, 403)
        self.assertEqual(len(self.sync()['commands']), 2)
        self.sync(results=[{'id': ids[0], 'ok': True, 'data': {'found': True}}])
        r = game.get(f'/ultrasong/api/orders?ids={ids[0]},{ids[1]}', headers=CLIENT).get_json()
        self.assertEqual(r[str(ids[0])], {'done': True, 'ok': True, 'data': {'found': True}, 'error': None})
        self.assertEqual(r[str(ids[1])], {'done': False})
        self.assertEqual(game.get('/ultrasong/api/orders?ids=x', headers=CLIENT).status_code, 400)
        self.sync(results=[{'id': ids[1], 'ok': True, 'data': {'found': False}}])


if __name__ == '__main__':
    unittest.main()


class B2Tests(UltraSongTests):
    def test_signature_matches_aws_example(self):
        import calendar
        from games.singleplayer.ultrasong.routes import _sign_url
        url = _sign_url('GET', 'examplebucket.s3.amazonaws.com', '/test.txt', 'us-east-1', 'AKIAIOSFODNN7EXAMPLE',
                        'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', 86400, now=calendar.timegm((2013, 5, 24, 0, 0, 0)))
        self.assertTrue(url.endswith('X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404'))

    def test_b2_links(self):
        self.assertEqual(self.pc.post('/ultrasong/pc/b2?name=A%20-%20B', headers=PC).status_code, 404)   # ohne B2
        env = {'ULTRASONG_B2_BUCKET': 'b', 'ULTRASONG_B2_ENDPOINT': 's3.eu-central-003.backblazeb2.com',
               'ULTRASONG_B2_KEY_ID': 'id', 'ULTRASONG_B2_KEY': 'secret'}
        os.environ.update(env)
        try:
            r = self.pc.post('/ultrasong/pc/b2?name=A%20-%20B', headers=PC)
            self.assertEqual(r.status_code, 200)
            link = r.get_json()
            self.assertIn('https://s3.eu-central-003.backblazeb2.com/b/songs/', link['url'])
            self.assertIn('eu-central-003', link['url'])
            r = self.pc.post('/ultrasong/pc/b2-done', query_string={'name': 'A - B', 'obj': link['obj'], 'size': 123},
                             headers=PC)
            self.assertEqual(r.status_code, 200)
            from games.singleplayer.ultrasong.routes import _file_key
            files = self.user.get(f"/ultrasong/links?keys={_file_key('A - B')}", headers=CLIENT).get_json()['files']
            self.assertEqual(len(files), 1)
            self.assertIn(link['obj'], files[0]['url'])
            self.assertIn('response-content-disposition', files[0]['url'])
            self.assertEqual(self.pc.post('/ultrasong/pc/b2-done', query_string={'name': 'A - B', 'obj': '../x', 'size': 1},
                                          headers=PC).status_code, 400)
        finally:
            for k in env:
                os.environ.pop(k, None)


class LibSyncTests(UltraSongTests):
    """Sammlungs-Abgleich: Upload-Links nur fuer den PC, Inhaltsliste + Download-Links fuer UltraStar."""
    ENV = {'ULTRASONG_B2_BUCKET': 'b', 'ULTRASONG_B2_ENDPOINT': 's3.eu-central-003.backblazeb2.com',
           'ULTRASONG_B2_KEY_ID': 'id', 'ULTRASONG_B2_KEY': 'secret'}

    def test_lib_sync(self):
        sha = 'a' * 64
        self.assertEqual(self.pc.post('/ultrasong/pc/lib/sign', json={'shas': [sha]}, headers=PC).status_code, 404)
        os.environ.update(self.ENV)
        try:
            self.assertEqual(self.user.get('/ultrasong/lib/manifest', headers=CLIENT).status_code, 404)  # noch nichts
            self.assertEqual(self.pc.post('/ultrasong/pc/lib/sign', json={'shas': [sha]}).status_code, 403)   # ohne PC-Key
            r = self.pc.post('/ultrasong/pc/lib/sign', json={'shas': [sha], 'manifest': 5}, headers=PC).get_json()
            self.assertIn(f'/b/lib/b/{sha}', r['urls'][sha])
            self.assertIn('/b/lib/lib/5.json.z', r['manifest_url'])
            self.assertEqual(self.pc.post('/ultrasong/pc/lib/sign', json={'shas': ['../x']}, headers=PC).status_code, 400)
            info = {'version': 5, 'files': 3, 'bytes': 999, 'size': 120}
            self.assertEqual(self.pc.post('/ultrasong/pc/lib/publish', json=info, headers=PC).status_code, 200)
            self.assertEqual(self.pc.post('/ultrasong/pc/lib/publish', json={**info, 'version': 4},
                                          headers=PC).status_code, 409)   # nie zurueck auf eine aeltere Liste
            m = self.user.get('/ultrasong/lib/manifest', headers=CLIENT).get_json()
            self.assertEqual((m['version'], m['files'], m['bytes']), (5, 3, 999))
            self.assertIn('/b/lib/lib/5.json.z', m['url'])
            # Spiel getrennt von der Sammlung
            self.assertEqual(self.user.get('/ultrasong/lib/manifest?kind=game', headers=CLIENT).status_code, 404)
            self.assertEqual(self.pc.post('/ultrasong/pc/lib/publish', json={**info, 'kind': 'game', 'version': 2},
                                          headers=PC).status_code, 200)
            g = self.user.get('/ultrasong/lib/manifest?kind=game', headers=CLIENT).get_json()
            self.assertIn('/b/lib/game/2.json.z', g['url'])
            self.assertEqual(self.user.get('/ultrasong/lib/manifest?kind=x', headers=CLIENT).status_code, 400)
            u = self.user.post('/ultrasong/lib/blobs', json={'shas': [sha]}, headers=CLIENT).get_json()['urls']
            self.assertIn(f'/b/lib/b/{sha}', u[sha])
            self.assertEqual(self.anon_post('/ultrasong/lib/blobs', {'shas': [sha]}), 302)   # ohne Login: zur Startseite
            self.assertEqual(self.user.post('/ultrasong/lib/blobs', json={'shas': [sha] * 1001},
                                            headers=CLIENT).status_code, 400)
        finally:
            for k in self.ENV:
                os.environ.pop(k, None)

    def anon_post(self, url, body):
        return app.test_client().post(url, json=body).status_code



class GuestCodeTests(UltraSongTests):
    """QR-Code Gast-Zugang: nur mit aktivem Code erlaubt, im Spiel schliessbar und erneuerbar."""

    def test_guest_lifecycle_and_permissions(self):
        anon = app.test_client()
        # Ohne Client-Key / Admin kein Oeffnen oder Schliessen
        self.assertEqual(anon.post('/ultrasong/api/guest/open').status_code, 403)
        self.assertEqual(anon.get('/ultrasong/api/guest/status').status_code, 403)

        # Anfangs inaktiv
        st = self.user.get('/ultrasong/api/guest/status', headers=CLIENT).get_json()
        self.assertFalse(st['active'])

        # Im Spiel neuen Code oeffnen
        opened = self.user.post('/ultrasong/api/guest/open', headers=CLIENT).get_json()
        self.assertTrue(opened['active'])
        code1 = opened['code']
        self.assertIn(f'/ultrasong/g/{code1}', opened['url'])

        # Handy-Seite mit gueltigem Code ok, mit falschem Code geschlossen
        self.assertEqual(anon.get(f'/ultrasong/g/{code1}').status_code, 200)
        self.assertIn('Zugang geschlossen', anon.get('/ultrasong/g/FALSCH').get_data(as_text=True))

        # PC online melden
        self.pc.post('/ultrasong/pc/sync', json={'since': 1, 'jobs': [], 'songs': []}, headers=PC)

        # Gast darf state + search/create, aber NICHT stop/fetch/lib
        gh = {'X-Guest-Code': code1}
        s = anon.get('/ultrasong/api/state', headers=gh)
        self.assertEqual(s.status_code, 200)
        self.assertTrue(s.get_json()['guest'])
        self.assertFalse(s.get_json()['admin'])
        self.assertEqual(anon.post('/ultrasong/api/order', json={'kind': 'search', 'data': {'q': 'Cro'}}, headers=gh).status_code, 200)
        self.assertEqual(anon.post('/ultrasong/api/order', json={'kind': 'stop', 'data': {}}, headers=gh).status_code, 403)
        self.assertEqual(anon.post('/ultrasong/api/order', json={'kind': 'fetch', 'data': {'names': ['A']}}, headers=gh).status_code, 403)
        self.assertEqual(anon.get('/ultrasong/lib/manifest', headers=gh).status_code, 302)

        # Neuen Code erstellen macht alten sofort ungueltig
        code2 = self.user.post('/ultrasong/api/guest/open', headers=CLIENT).get_json()['code']
        self.assertNotEqual(code1, code2)
        self.assertEqual(anon.get('/ultrasong/api/state', headers={'X-Guest-Code': code1}).status_code, 401)
        self.assertEqual(anon.get('/ultrasong/api/state', headers={'X-Guest-Code': code2}).status_code, 200)

        # Code schliessen sperrt auch code2 sofort aus
        closed = self.user.post('/ultrasong/api/guest/close', headers=CLIENT).get_json()
        self.assertFalse(closed['active'])
        self.assertEqual(anon.get('/ultrasong/api/state', headers={'X-Guest-Code': code2}).status_code, 401)


class StoreAbstractionTests(unittest.TestCase):
    """Tests fuer UltraSongStore / SQLiteUltraSongStore sowie DB/FILES-Overrides und set_store()."""

    def test_sqlite_store_direct(self):
        from pathlib import Path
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

        with tempfile.TemporaryDirectory(prefix='ultrasong-store-') as tmp:
            root = Path(tmp)
            store = SQLiteUltraSongStore(db_path=root / 'u.db', files_dir=root / 'files', order_ttl=30.0)

            # PC offline -> PCOfflineError
            with self.assertRaises(PCOfflineError):
                store.create_order('alice', 'search', {'q': 'test'})

            # PC online + songs + cover
            store.pc_sync(since=1.0, jobs=[{'k': 1}], songs=[{'name': 'A - B', 'size': 42, 'created': 10.0}])
            store.save_cover('A - B', b'\xff\xd8jpg')
            self.assertEqual(store.get_cover(file_key('A - B')), b'\xff\xd8jpg')
            self.assertIsNone(store.get_cover('../etc/passwd'))

            st = store.get_state()
            self.assertTrue(st['pc']['online'])
            self.assertEqual(len(st['songs']), 1)
            self.assertEqual(st['songs'][0]['cover'], 1)

            # SongNotFoundError + RateLimitError
            with self.assertRaises(SongNotFoundError):
                store.create_order('alice', 'fetch', {'names': ['Missing']}, require_known_songs=True)
            oid = store.create_order('alice', 'search', {'q': 'ok'}, rate_limit=0)
            self.assertEqual(store.get_order(oid), {'done': False})
            with self.assertRaises(RateLimitError):
                store.create_order('alice', 'search', {'q': 'too-many'}, rate_limit=0)

            # Chunked upload errors & success
            data = _song_zip()
            store.append_upload_chunk('A - B', 0, data[:10], False)
            with self.assertRaises(UploadOffsetError) as ctx:
                store.append_upload_chunk('A - B', 3, b'x', False)
            self.assertEqual(ctx.exception.expected_offset, 10)
            with self.assertRaises(CorruptZipError):
                store.append_upload_chunk('Bad', 0, b'not-a-zip', True)
            store.append_upload_chunk('A - B', 10, data[10:], True)

            uploads = store.get_local_uploads([file_key('A - B')])
            self.assertIsNotNone(uploads)
            self.assertEqual(len(uploads), 1)
            with uploads[0].open_stream() as fh:
                self.assertEqual(fh.read(), data)
            store.delete_uploads(['A - B'])
            self.assertIsNone(store.get_local_uploads([file_key('A - B')]))

            # B2 upload metadata
            store.record_b2_upload('A - B', f"songs/{file_key('A - B')}-1.zip", 123)
            meta = store.get_uploads_by_keys([file_key('A - B')])
            self.assertEqual(meta[0]['size'], 123)
            self.assertIsNone(store.get_local_uploads([file_key('A - B')]))

            # Manifests & stale version rejection
            store.publish_lib_manifest('lib', {'version': 3, 'files': 1, 'bytes': 10, 'size': 5})
            with self.assertRaises(StaleManifestError):
                store.publish_lib_manifest('lib', {'version': 2, 'files': 1, 'bytes': 10, 'size': 5})
            self.assertEqual(store.get_lib_manifest('lib')['version'], 3)
            self.assertIsNone(store.get_lib_manifest('game'))

            # Guest code lifecycle
            self.assertEqual(store.get_guest(), {})
            store.set_guest('abc123', 100.0)
            self.assertEqual(store.get_guest()['code'], 'abc123')
            store.clear_guest()
            self.assertEqual(store.get_guest(), {})

    def test_db_files_override_and_set_store(self):
        from pathlib import Path
        from games.singleplayer.ultrasong import routes
        from games.singleplayer.ultrasong.store import SQLiteUltraSongStore

        orig_db, orig_files = routes.DB, routes.FILES
        with tempfile.TemporaryDirectory(prefix='ultrasong-override-') as tmp:
            root = Path(tmp)
            try:
                routes.DB = root / 'override.db'
                routes.FILES = root / 'override_files'
                st = routes.get_store()
                self.assertEqual(st.db_path, routes.DB)
                self.assertEqual(st.files_dir, routes.FILES)

                custom = SQLiteUltraSongStore(db_path=root / 'custom.db', files_dir=root / 'custom_files')
                routes.set_store(custom)
                self.assertIs(routes.get_store(), custom)
                custom.set_guest('custom-code', 1.0)
                client = app.test_client()
                r = client.get('/ultrasong/api/guest/status', headers=CLIENT)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.get_json()['code'], 'custom-code')
            finally:
                routes.set_store(None)
                routes.DB = orig_db
                routes.FILES = orig_files
                self.assertEqual(routes.get_store().db_path, Path(orig_db))
