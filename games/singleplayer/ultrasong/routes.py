"""UltraSong: Songwuensche von unterwegs an den PC zu Hause.

Die Seite ist ein Briefkasten. Browser legen Bestellungen ab (Suche, Songtext-Check, Erstellen, Abbrechen).
Der UltraSong-Hub auf dem PC holt sie im Spielabend-Modus im Sekundentakt ab (/ultrasong/pc/sync, mit
PC-Schluessel), liefert die Antworten beim naechsten Abholen zurueck und meldet seine fertigen Songs (nur
Name, Groesse, kleines Cover). Die ZIP laedt er erst hoch, wenn jemand "Herunterladen" drueckt ("fetch");
nach dem vollstaendigen Download wird sie hier sofort geloescht. Platz belegen also nur Songs, die gerade
unterwegs sind. "Spielabend beenden" duerfen nur Admins (users.role, siehe set_role.py).
Der PC ist von aussen nie erreichbar; ohne laufenden Spielabend zeigt die Seite "PC ist aus".

.env: ULTRASONG_PC_KEY (Pflicht, derselbe Schluessel wie in den Hub-Einstellungen),
      ULTRASONG_USERS (optional, kommagetrennte Benutzernamen; leer = alle eingeloggten),
      ULTRASONG_CLIENT_KEY (optional, Schluessel fuer UltraStar Deluxe: Header X-Client-Key statt Login;
      darf suchen, Songtexte pruefen, erstellen, abbrechen und herunterladen - aber nicht beenden),
      ULTRASONG_B2_BUCKET, _ENDPOINT, _KEY_ID, _KEY (optional, Backblaze B2): dann laedt der PC die ZIPs
      direkt dorthin hoch und Browser/Spiel laden sie von dort - die Seite stellt nur kurz gueltige Links
      aus (hier signiert, ohne Verbindung zu B2). Aufraeumen per Lifecycle-Regel im Bucket (Praefix songs/).
"""
import hashlib
import hmac
import os
import re
import secrets
import time
import zipfile
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from flask import Blueprint, Response, abort, jsonify, redirect, render_template, request, stream_with_context

from apps.auth.decorators import get_current_user, is_admin
from config import DATA_DIR
from .firestore_store import HybridFirestoreUltraSongStore, get_ultrasong_config
from .store import (
    CorruptZipError,
    LocalUpload,
    ONLINE_S,
    ORDER_TTL,
    PCOfflineError,
    RateLimitError,
    SQLiteUltraSongStore,
    SongNotFoundError,
    StaleManifestError,
    UPLOAD_KEEP_S,
    UltraSongStore,
    UploadOffsetError,
    file_key as _file_key,
    valid_name as _valid_name,
)

ultrasong_bp = Blueprint('ultrasong_bp', __name__)

FILES = Path(DATA_DIR) / 'ultrasong'
DB = Path(DATA_DIR) / 'ultrasong.db'
MAX_CHUNK = 8 << 20
MAX_COVER = 2 << 20
YT_ID = re.compile(r'[\w-]{6,20}')

_store: Optional[UltraSongStore] = None
_default_sqlite_store: Optional[SQLiteUltraSongStore] = None
_default_firestore_store: Optional[HybridFirestoreUltraSongStore] = None


def set_store(store: Optional[UltraSongStore]) -> None:
    """Inject a custom UltraSongStore (or pass None to revert to the default store)."""
    global _store
    _store = store


def get_store() -> UltraSongStore:
    """Return the active UltraSongStore.

    When no custom store is injected:
    - Uses HybridFirestoreUltraSongStore when STORAGE_BACKEND=firestore.
    - Otherwise lazily returns a SQLiteUltraSongStore bound to the current module-level
      DB and FILES paths (so test overrides of DATA_DIR/DB/FILES work).
    """
    global _default_sqlite_store, _default_firestore_store
    if _store is not None:
        return _store
    if os.environ.get('STORAGE_BACKEND', '').lower() == 'firestore':
        if _default_firestore_store is None:
            _default_firestore_store = HybridFirestoreUltraSongStore(
                online_s=ONLINE_S,
                order_ttl=ORDER_TTL,
                upload_keep_s=UPLOAD_KEEP_S,
            )
        return _default_firestore_store
    db_path = Path(DB)
    files_dir = Path(FILES)
    if (
        _default_sqlite_store is None
        or _default_sqlite_store.db_path != db_path
        or _default_sqlite_store.files_dir != files_dir
    ):
        _default_sqlite_store = SQLiteUltraSongStore(
            db_path=db_path,
            files_dir=files_dir,
            online_s=ONLINE_S,
            order_ttl=ORDER_TTL,
            upload_keep_s=UPLOAD_KEEP_S,
        )
    return _default_sqlite_store


# --- Backblaze B2 (S3-Schnittstelle, vorsignierte Links) -----------------------------------------------

LINK_S = 3600            # so lange gelten Upload- und Download-Links


def _b2():
    cfg = {k: get_ultrasong_config('ULTRASONG_B2_' + k.upper(), '').strip() for k in ('bucket', 'endpoint', 'key_id', 'key')}
    cfg['endpoint'] = re.sub(r'^https?://', '', cfg['endpoint']).rstrip('/')
    return cfg if all(cfg.values()) else None


def _sign_url(method: str, host: str, path: str, region: str, key_id: str, secret: str, expires: int,
              extra: dict = None, now: float = None) -> str:
    """AWS-Signatur V4 als Query-Parameter (UNSIGNED-PAYLOAD), wie sie S3 und B2 verstehen."""
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(time.time() if now is None else now))
    scope = f'{stamp[:8]}/{region}/s3/aws4_request'
    q = {'X-Amz-Algorithm': 'AWS4-HMAC-SHA256', 'X-Amz-Credential': f'{key_id}/{scope}', 'X-Amz-Date': stamp,
         'X-Amz-Expires': str(expires), 'X-Amz-SignedHeaders': 'host', **(extra or {})}
    qs = '&'.join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(q.items()))
    uri = quote(path, safe='/-_.~')
    canon = '\n'.join([method, uri, qs, f'host:{host}\n', 'host', 'UNSIGNED-PAYLOAD'])
    to_sign = '\n'.join(['AWS4-HMAC-SHA256', stamp, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = ('AWS4' + secret).encode()
    for part in (stamp[:8], region, 's3', 'aws4_request'):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f'https://{host}{uri}?{qs}&X-Amz-Signature={sig}'


def _b2_url(method: str, obj: str, filename: str = None) -> str:
    b = _b2()
    region = b['endpoint'].split('.')[1] if b['endpoint'].count('.') >= 2 else 'us-east-1'
    extra = {'response-content-disposition': "attachment; filename*=UTF-8''" + quote(filename)} if filename else None
    return _sign_url(method, b['endpoint'], f"/{b['bucket']}/{obj}", region, b['key_id'], b['key'], LINK_S, extra)


# --- Zugriff -------------------------------------------------------------------------------------------

def _allowed_user() -> bool:
    users = [u.strip().lower() for u in get_ultrasong_config('ULTRASONG_USERS', '').split(',') if u.strip()]
    user = get_current_user()
    return bool(user) and (not users or str(user.get('username', '')).lower() in users)


CLIENT_USER = 'ultrastar'
GUEST_USER = 'guest'
GUEST_KINDS = ('search', 'lyrics', 'create')


def _client() -> bool:
    """Anfrage von UltraStar Deluxe (X-Client-Key) statt aus dem Browser."""
    key = get_ultrasong_config('ULTRASONG_CLIENT_KEY', '')
    given = request.headers.get('X-Client-Key', '')
    return bool(key and given) and hmac.compare_digest(given.encode(), key.encode())


def _valid_guest_code(code: str) -> bool:
    if not code or len(code) > 64:
        return False
    info = get_store().get_guest()
    active = str(info.get('code') or '')
    return bool(active) and hmac.compare_digest(code.encode(), active.encode())


def _guest() -> bool:
    """Temporärer Gast-Code aus dem QR-Code im Spiel (Header X-Guest-Code)."""
    given = (request.headers.get('X-Guest-Code') or '').strip()
    return _valid_guest_code(given)


def _member(f):
    def wrapped(*a, **kw):
        if _client():
            return f(*a, **kw)
        if not get_current_user():
            if '/api/' in request.path:  # fetch() soll 401 sehen, keine Umleitung auf die Startseite
                return jsonify({'error': 'unauthorized', 'message': 'Bitte einloggen'}), 401
            return redirect(f'/?next={request.path}&login=1')
        if not _allowed_user():
            return jsonify({'error': 'forbidden', 'message': 'Kein Zugriff auf UltraSong'}), 403
        return f(*a, **kw)
    wrapped.__name__ = f.__name__
    return wrapped


def _member_or_guest(f):
    def wrapped(*a, **kw):
        if _client() or _guest():
            return f(*a, **kw)
        if request.headers.get('X-Guest-Code'):
            return jsonify({'error': 'guest_closed', 'message': 'Code ungültig oder im Spiel geschlossen.'}), 401
        if not get_current_user():
            if '/api/' in request.path:
                return jsonify({'error': 'unauthorized', 'message': 'Bitte einloggen'}), 401
            return redirect(f'/?next={request.path}&login=1')
        if not _allowed_user():
            return jsonify({'error': 'forbidden', 'message': 'Kein Zugriff auf UltraSong'}), 403
        return f(*a, **kw)
    wrapped.__name__ = f.__name__
    return wrapped


def _client_or_admin(f):
    def wrapped(*a, **kw):
        if _client() or is_admin():
            return f(*a, **kw)
        return jsonify({'error': 'forbidden', 'message': 'Nur im Spiel oder für Admins'}), 403
    wrapped.__name__ = f.__name__
    return wrapped


def _pc(f):
    def wrapped(*a, **kw):
        key = get_ultrasong_config('ULTRASONG_PC_KEY', '')
        given = request.headers.get('X-PC-Key', '')
        if not key or not hmac.compare_digest(given.encode(), key.encode()):
            abort(403)
        return f(*a, **kw)
    wrapped.__name__ = f.__name__
    return wrapped


# --- Browser -------------------------------------------------------------------------------------------

def _text(d, k, n=200):
    v = d.get(k)
    if not isinstance(v, str) or not v.strip() or len(v) > n:
        raise ValueError(k)
    return v.strip()


def _validate(kind: str, d: dict) -> dict:
    dur = d.get('duration') or 0
    dur = float(dur) if isinstance(dur, (int, float)) and 0 <= dur < 7200 else 0
    if kind == 'search':
        return {'q': _text(d, 'q')}
    if kind == 'lyrics':
        return {'artist': _text(d, 'artist'), 'title': _text(d, 'title'), 'duration': dur}
    if kind == 'create':
        vid = _text(d, 'id', 40)
        if not YT_ID.fullmatch(vid):
            raise ValueError('id')
        lyr = d.get('lyrics')
        if lyr is not None and (not isinstance(lyr, str) or len(lyr) > 20000):
            raise ValueError('lyrics')
        return {'id': vid, 'artist': _text(d, 'artist'), 'title': _text(d, 'title'), 'duration': dur,
                'lyrics': (lyr or '').strip() or None, 'replace': bool(d.get('replace'))}
    if kind == 'cancel':
        key = _text(d, 'key', 40)
        if not re.fullmatch(r'\w+', key):
            raise ValueError('key')
        return {'key': key}
    if kind == 'fetch':
        names = d.get('names')
        if not isinstance(names, list) or not 1 <= len(names) <= 30 or not all(isinstance(n, str) and n for n in names):
            raise ValueError('names')
        return {'names': names}
    if kind == 'stop':
        return {}
    raise ValueError('kind')


@ultrasong_bp.route('/api/state')
@_member_or_guest
def state():
    is_guest = _guest() and not _client()
    st = get_store().get_state()
    return jsonify({
        'pc': st['pc'],
        'jobs': st['jobs'],
        'songs': st['songs'],
        'admin': (not _client() and not is_guest and is_admin()),
        'guest': is_guest,
    })


@ultrasong_bp.route('/api/order', methods=['POST'])
@_member_or_guest
def order():
    body = request.get_json(silent=True) or {}
    kind = body.get('kind')
    try:
        data = _validate(kind, body.get('data') or {})
    except (ValueError, TypeError):
        return jsonify({'message': 'Ungültige Bestellung'}), 400
    is_client = _client()
    is_guest = _guest() and not is_client
    if is_guest and kind not in GUEST_KINDS:
        return jsonify({'message': 'Mit Gast-Code nicht erlaubt.'}), 403
    if kind == 'stop' and (is_client or not is_admin()):
        return jsonify({'message': 'Nur Admins können den Spielabend beenden.'}), 403
    user = CLIENT_USER if is_client else (GUEST_USER if is_guest else str((get_current_user() or {}).get('username', '?')))
    if kind == 'fetch' and is_client:
        # das Spiel darf jeden Song der Bibliothek holen (auch aeltere, die die Suche als vorhanden meldet)
        if not all(_valid_name(n) for n in data['names']):
            return jsonify({'message': 'Ungültige Bestellung'}), 400
        data['any'] = True
    try:
        order_id = get_store().create_order(
            user=user,
            kind=kind,
            data=data,
            require_known_songs=(kind == 'fetch' and not is_client),
            rate_limit=600 if is_client else 150,   # das Spiel prueft pro Suche ~20 Songtexte
        )
    except PCOfflineError:
        return jsonify({'message': 'Der PC zu Hause ist gerade aus.'}), 503
    except SongNotFoundError:
        return jsonify({'message': 'Diesen Song gibt es am PC nicht (mehr).'}), 404
    except RateLimitError:
        return jsonify({'message': 'Zu viele Bestellungen – kurz durchatmen.'}), 429
    return jsonify({'id': order_id})


@ultrasong_bp.route('/api/order/<int:oid>')
@_member_or_guest
def order_result(oid: int):
    res = get_store().get_order(oid)
    if res is None:
        return jsonify({'message': 'Unbekannte Bestellung'}), 404
    return jsonify(res)


@ultrasong_bp.route('/api/orders')
@_member_or_guest
def order_results():
    """Mehrere Bestellungen auf einmal (?ids=1,2,3): eine Anfrage statt einer pro Songtext-Check."""
    try:
        ids = [int(i) for i in request.args.get('ids', '').split(',') if i.strip()][:50]
    except ValueError:
        return jsonify({'message': 'Ungültige ids'}), 400
    if not ids:
        return jsonify({})
    return jsonify(get_store().get_orders(ids))


@ultrasong_bp.route('/links')
@_member
def links():
    """Download-Links direkt zu B2 (?keys=a,b); {'files': null}, wenn die ZIPs hier liegen (dann /dl, /dl-all)."""
    keys = [k for k in request.args.get('keys', '').split(',') if k][:50]
    uploads = get_store().get_uploads_by_keys(keys)
    if uploads is None:
        abort(404)
    if not _b2() or not all(u['obj'] for u in uploads):
        return jsonify({'files': None})
    return jsonify({'files': [{'name': u['name'], 'size': u['size'],
                               'url': _b2_url('GET', u['obj'], u['name'] + '.zip')} for u in uploads]})


def _then_delete(store: UltraSongStore, chunks, names: list):
    """Reicht die Daten durch und loescht die ZIPs, sobald alles beim Browser angekommen ist."""
    complete = False
    try:
        yield from chunks
        complete = True
    finally:
        if complete:   # abgebrochen: liegen lassen fuer einen neuen Versuch (cleanup raeumt nach 1 h)
            store.delete_uploads(names)


def _read_upload(upload: LocalUpload):
    with upload.open_stream() as f:
        while chunk := f.read(256 * 1024):
            yield chunk


@ultrasong_bp.route('/dl/<key>')
@_member
def download(key: str):
    store = get_store()
    uploads = store.get_local_uploads([key])
    if not uploads:
        abort(404)
    [upload] = uploads
    return Response(_then_delete(store, _read_upload(upload), [upload.name]), mimetype='application/zip', headers={
        'Content-Length': str(upload.size),
        'Content-Disposition': f"attachment; filename*=UTF-8''{quote(upload.name)}.zip"})


@ultrasong_bp.route('/cover/<key>')
@_member
def cover(key: str):
    if not re.fullmatch(r'[0-9a-f]{20}', key):
        abort(404)
    data = get_store().get_cover(key)
    if data is None:
        abort(404)
    return Response(data, mimetype='image/jpeg', headers={'Cache-Control': 'public, max-age=3600'})


class _Pipe:
    def __init__(self):
        self.buf = bytearray()

    def write(self, b):
        self.buf += b
        return len(b)

    def flush(self):
        pass

    def take(self) -> bytes:
        out, self.buf = bytes(self.buf), bytearray()
        return out


@ultrasong_bp.route('/dl-all')
@_member
def download_all():
    """Mehrere hochgeladene Songs (?keys=a,b,...) in einer ZIP (Song-Ordner nebeneinander), beim Senden erzeugt."""
    keys = [k for k in request.args.get('keys', '').split(',') if k]
    if not keys:
        abort(404)
    store = get_store()
    uploads = store.get_local_uploads(keys)
    if not uploads:
        abort(404)

    def gen():
        pipe = _Pipe()
        with zipfile.ZipFile(pipe, 'w', zipfile.ZIP_STORED) as out:
            for upload in uploads:
                with upload.open_stream() as f, zipfile.ZipFile(f) as src:
                    for info in src.infolist():
                        with src.open(info) as a, out.open(info.filename, 'w', force_zip64=True) as b:
                            while chunk := a.read(256 * 1024):
                                b.write(chunk)
                                yield pipe.take()
        yield pipe.take()

    stamp = time.strftime('%d.%m.%Y')
    return Response(
        stream_with_context(_then_delete(store, gen(), [u.name for u in uploads])),
        mimetype='application/zip',
        headers={'Content-Disposition': f'attachment; filename="UltraSong {stamp} ({len(uploads)} Songs).zip"'},
    )


# --- PC (UltraSong-Hub im Spielabend-Modus) -------------------------------------------------------------

@ultrasong_bp.route('/pc/sync', methods=['POST'])
@_pc
def pc_sync():
    body = request.get_json(silent=True) or {}
    res = get_store().pc_sync(
        results=body.get('results'),
        jobs=body.get('jobs'),
        since=body.get('since'),
        bye=bool(body.get('bye')),
        songs=body.get('songs'),
    )
    return jsonify(res)


@ultrasong_bp.route('/pc/cover', methods=['POST'])
@_pc
def pc_cover():
    name = request.args.get('name', '')
    data = request.get_data(cache=False)
    if not _valid_name(name) or not data or len(data) > MAX_COVER:
        abort(400)
    get_store().save_cover(name, data)
    return jsonify({'ok': True})


@ultrasong_bp.route('/pc/upload', methods=['POST'])
@_pc
def pc_upload():
    name = request.args.get('name', '')
    offset = request.args.get('offset', type=int)
    last = request.args.get('last') == '1'
    if not _valid_name(name) or offset is None:
        abort(400)
    data = request.get_data(cache=False)
    if len(data) > MAX_CHUNK:
        abort(413)
    try:
        get_store().append_upload_chunk(name, offset, data, last)
    except UploadOffsetError as exc:
        return jsonify({'message': f'Erwartet Offset {exc.expected_offset}'}), 409
    except CorruptZipError:
        return jsonify({'message': 'ZIP kaputt'}), 400
    return jsonify({'ok': True})


@ultrasong_bp.route('/pc/b2', methods=['POST'])
@_pc
def pc_b2():
    """Upload-Link fuer eine ZIP (?name=), 404 ohne B2 - dann laedt der PC wie bisher stueckweise hierher."""
    name = request.args.get('name', '')
    if not _valid_name(name):
        abort(400)
    if not _b2():
        abort(404)
    obj = f'songs/{_file_key(name)}-{int(time.time() * 1000)}.zip'
    return jsonify({'obj': obj, 'url': _b2_url('PUT', obj)})


@ultrasong_bp.route('/pc/b2-done', methods=['POST'])
@_pc
def pc_b2_done():
    """Der PC hat die ZIP nach B2 hochgeladen (?name=&obj=&size=)."""
    name, obj = request.args.get('name', ''), request.args.get('obj', '')
    size = request.args.get('size', type=int)
    if not _valid_name(name) or not re.fullmatch(r'songs/[0-9a-f]{20}-\d+\.zip', obj) or not size:
        abort(400)
    get_store().record_b2_upload(name, obj, size)
    return jsonify({'ok': True})


# --- Sammlungs-Abgleich (PC -> B2 -> Laptop) -----------------------------------------------------------
# Der Hub spiegelt die ganze Songsammlung nach B2: jede Datei liegt nach Inhalt unter lib/b/<sha256> (Umbenennen und
# Verschieben kosten also keinen Upload), dazu eine Inhaltsliste lib/<art>/<version>.json.z (zlib-JSON: Pfad ->
# [sha256, Groesse, Zeit]). Arten: 'lib' = Songsammlung, 'game' = Programmdateien von UltraStar (Selbst-Update).
# Die Seite haelt nur die aktuelle Version fest und stellt kurz gueltige Links aus; die Daten laufen nie hierueber.
# UltraStar auf dem Laptop holt die Inhaltsliste und laedt nur Dateien, die es noch nicht hat - auch wenn der PC aus ist.

SHA = re.compile(r'[0-9a-f]{64}')
LIB_MAX = 1000                     # Links je Anfrage
LIB_KINDS = ('lib', 'game')


def _kind(k) -> str:
    if k not in LIB_KINDS:
        abort(400)
    return k


def _shas(d) -> list:
    shas = d.get('shas') if isinstance(d, dict) else None
    if not isinstance(shas, list) or len(shas) > LIB_MAX or not all(isinstance(s, str) and SHA.fullmatch(s) for s in shas):
        abort(400)
    return shas


@ultrasong_bp.route('/pc/lib/sign', methods=['POST'])
@_pc
def pc_lib_sign():
    """Upload-Links fuer Dateien ({'shas': [...]}) und optional die Inhaltsliste ({'manifest': version})."""
    if not _b2():
        abort(404)
    d = request.get_json(silent=True) or {}
    out = {'urls': {s: _b2_url('PUT', f'lib/b/{s}') for s in _shas({'shas': d.get('shas', [])})}}
    kind = _kind(d.get('kind', 'lib'))
    ver = d.get('manifest')
    if ver is not None:
        if not isinstance(ver, int) or ver <= 0:
            abort(400)
        out['manifest_url'] = _b2_url('PUT', f'lib/{kind}/{ver}.json.z')
    return jsonify(out)


@ultrasong_bp.route('/pc/lib/publish', methods=['POST'])
@_pc
def pc_lib_publish():
    """Neue Inhaltsliste ist hochgeladen: ab jetzt gilt sie ({'kind', 'version', 'files', 'bytes', 'size'})."""
    d = request.get_json(silent=True) or {}
    kind = _kind(d.get('kind', 'lib'))
    info = {k: d.get(k) for k in ('version', 'files', 'bytes', 'size')}
    if not all(isinstance(v, int) and v >= 0 for v in info.values()) or not info['version']:
        abort(400)
    try:
        get_store().publish_lib_manifest(kind, info)
    except StaleManifestError:
        return jsonify({'message': 'aeltere Version'}), 409
    return jsonify({'ok': True})


@ultrasong_bp.route('/lib/manifest')
@_member
def lib_manifest():
    """Aktuelle Inhaltsliste (?kind=lib|game): Version, Zahlen, Download-Link (404, solange nichts gespiegelt ist)."""
    kind = _kind(request.args.get('kind', 'lib'))
    info = get_store().get_lib_manifest(kind)
    if not info or not _b2():
        return jsonify({'message': 'Noch nichts gespiegelt'}), 404
    return jsonify({**info, 'kind': kind, 'url': _b2_url('GET', f"lib/{kind}/{info['version']}.json.z")})


@ultrasong_bp.route('/lib/blobs', methods=['POST'])
@_member
def lib_blobs():
    """Download-Links fuer Dateien ({'shas': [...]}, hoechstens 1000 je Anfrage)."""
    if not _b2():
        abort(404)
    return jsonify({'urls': {s: _b2_url('GET', f'lib/b/{s}') for s in _shas(request.get_json(silent=True) or {})}})


# --- Gast-Zugang per QR-Code aus UltraStar Deluxe ------------------------------------------------------

def _guest_payload(info: dict) -> dict:
    code = str(info.get('code') or '')
    active = bool(code)
    url = f"{request.url_root.rstrip('/')}/ultrasong/g/{code}" if active else ''
    return {'active': active, 'code': code, 'url': url, 'created': info.get('created') if active else None}


@ultrasong_bp.route('/api/guest/status')
@_client_or_admin
def guest_status():
    return jsonify(_guest_payload(get_store().get_guest()))


@ultrasong_bp.route('/api/guest/open', methods=['POST'])
@_client_or_admin
def guest_open():
    """Neuen Gast-Code erzeugen (ein alter Code wird dabei sofort ungueltig)."""
    info = get_store().set_guest(secrets.token_urlsafe(8), time.time())
    return jsonify(_guest_payload(info))


@ultrasong_bp.route('/api/guest/close', methods=['POST'])
@_client_or_admin
def guest_close():
    """Aktiven Gast-Code sofort schliessen: alle verbundenen Handys verlieren sofort den Zugriff."""
    get_store().clear_guest()
    return jsonify(_guest_payload({}))


@ultrasong_bp.route('/g/<code>')
def guest_page(code: str):
    """Handy-Bestellseite fuer Gaeste mit QR-Code; ohne gueltigen aktiven Code kein Zugriff."""
    return render_template('ultrasong_guest.html', code=code, valid=_valid_guest_code(code))
