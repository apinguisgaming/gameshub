"""Flask application entry point for GameHub platform."""
import logging
import os
from flask import (Flask, Response, redirect, render_template, session, request, jsonify,
                   send_from_directory, stream_with_context)
from werkzeug.middleware.proxy_fix import ProxyFix
import config as _config
from config import (IS_CLOUD_RUN, SECRET_KEY, PUSHER_KEY, PUSHER_CLUSTER,
                    GOOGLE_MAPS_API_KEY, get_pusher_client, pusher_publisher_available)
from engine.broadcasting import get_realtime_backend
from engine.sse import get_sse_broker
from storage import get_storage
from apps.auth.routes import auth_bp
from apps.auth.decorators import login_required
from apps.api.routes import api_bp
from games import init_games_registry

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__, static_folder=None)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = SECRET_KEY
app.json.sort_keys = False

# Run startup hooks (defer secret key lookup & skip eager cleanup on Cloud Run)
with app.app_context():
    try:
        storage = get_storage()
        if not os.environ.get('SECRET_KEY') and hasattr(storage, 'get_or_create_secret_key'):
            app.secret_key = storage.get_or_create_secret_key()
    except Exception as e:
        logger.warning(f"Secret key lookup skipped: {e}")

    if not IS_CLOUD_RUN:
        try:
            storage = get_storage()
            cleaned = storage.cleanup_expired_sessions(30)
            if cleaned:
                logger.info(f"Cleaned {cleaned} expired session tokens on startup")
        except Exception as e:
            logger.warning(f"Session cleanup skipped: {e}")

# ==========================================
#         STATIC FILE SERVING
# ==========================================
_STATIC_ASSET_CACHE_EXTS = frozenset({
    '.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg', '.ico', '.json',
    '.mp3', '.ogg', '.wav', '.woff', '.woff2',
})


def _static_max_age(filename: str):
    """Cache static media/sprite/json assets for 24h; keep default behavior for JS/CSS."""
    _, ext = os.path.splitext(filename.lower())
    return 86400 if ext in _STATIC_ASSET_CACHE_EXTS else None


_CDN_OFFLOAD_PREFIXES = ('sprites/', 'img/', 'nexus_dex/', 'pokemon_tower/')
_CDN_OFFLOAD_EXTS = ('.png', '.jpg', '.jpeg', '.webp', '.json')


def _cdn_redirect_target(filename: str):
    """Returns a CDN redirect URL for offloaded assets when ASSET_BASE_URL is configured."""
    base = (getattr(_config, 'ASSET_BASE_URL', '') or '').rstrip('/')
    if not base:
        return None
    norm = filename.lstrip('/')
    lower = norm.lower()
    if not norm.startswith(_CDN_OFFLOAD_PREFIXES) or not lower.endswith(_CDN_OFFLOAD_EXTS):
        return None
    if lower.endswith('.png'):
        norm = norm[:-4] + '.webp'
    return f"{base}/static/{norm}"


@app.route('/static/<path:filename>', endpoint='static')
def serve_static(filename: str):
    """Serves static files from root static/ or registered game packages."""
    cdn_url = _cdn_redirect_target(filename)
    if cdn_url:
        return redirect(cdn_url, code=302)

    max_age = _static_max_age(filename)
    static_root = os.path.join(app.root_path, 'static')
    root_file = os.path.join(static_root, filename)
    if os.path.isfile(root_file):
        return send_from_directory(static_root, filename, max_age=max_age)

    parts = filename.split('/', 1)
    if len(parts) == 2:
        game_id, rel_path = parts
        root = app.extensions['game_roots'].get(game_id)
        if root is not None:
            return send_from_directory(root / 'static', rel_path, max_age=max_age)

    return send_from_directory(static_root, filename, max_age=max_age)

# ==========================================
#         CORE BLUEPRINT REGISTRATION
# ==========================================
app.register_blueprint(auth_bp, url_prefix='/api/auth')
app.register_blueprint(api_bp, url_prefix='/api')

# ==========================================
#       IN-MEMORY SSE EVENT STREAM
# ==========================================
@app.route('/api/events/<game_id>/<room_code>')
@login_required
def room_events_stream(game_id: str, room_code: str):
    """Streams real-time room events over Server-Sent Events (SSE)."""
    from apps.auth.decorators import get_current_user
    user = get_current_user()
    channel = f"{game_id}-{room_code.upper().strip()}"
    username = user['username'] if user else None
    return Response(
        stream_with_context(get_sse_broker().stream(channel, username=username)),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


# ==========================================
#       PUSHER CHANNEL AUTHENTICATION
# ==========================================
@app.route('/pusher/auth', methods=['POST'])
def pusher_auth():
    """Authenticates clients for Pusher Presence and Private channels."""
    from apps.auth.decorators import get_current_user
    user = get_current_user()
    if not user:
        return jsonify({'error': 'Unauthorized'}), 403

    socket_id = request.form.get('socket_id')
    channel_name = request.form.get('channel_name')

    if not socket_id or not channel_name:
        return jsonify({'error': 'Missing socket_id or channel_name'}), 400

    client = get_pusher_client()
    try:
        custom_data = {
            'user_id': str(user['id']),
            'user_info': {
                'username': user['username'],
                'avatar': user.get('avatar', 'default')
            }
        }
        auth = client.authenticate(
            channel=channel_name,
            socket_id=socket_id,
            custom_data=custom_data
        )
        return jsonify(auth)
    except Exception as e:
        logger.error(f"[Pusher Auth Error] channel={channel_name}: {e}")
        return jsonify({'error': 'Authentication failed'}), 500

# ==========================================
#       REQUEST AUTHENTICATION HOOK
# ==========================================
@app.before_request
def authenticate_request():
    """Resolves user for the current request (session token or cookie)."""
    from apps.auth.decorators import resolve_user_for_request
    resolve_user_for_request()

# ==========================================
#       GLOBAL TEMPLATE CONTEXT
# ==========================================
def card_template(game_id: str):
    """Prefer a shared override, then this game's own card."""
    if os.path.isfile(os.path.join(app.root_path, 'templates', 'cards', f'{game_id}.html')):
        return f'cards/{game_id}.html'
    root = app.extensions['game_roots'].get(game_id)
    if root and (root / 'templates' / 'card.html').is_file():
        return f'games/{game_id}/card.html'
    return None

@app.context_processor
def inject_global_context():
    """Injects user authentication profile, active token, Pusher settings, active game manifest, and games registry into all templates."""
    from apps.auth.decorators import get_current_user, get_current_token
    from engine.registry import get_all_games, get_game_by_path
    active_manifest = get_game_by_path(request.path)
    realtime_transport = get_realtime_backend()
    return {
        'current_user': get_current_user(),
        'auth_token': get_current_token(),
        'pusher_key': PUSHER_KEY,
        'pusher_available': bool(active_manifest and active_manifest.game_type == 'multiplayer'
                                 and pusher_publisher_available()),
        'pusher_cluster': PUSHER_CLUSTER,
        'realtime_transport': realtime_transport,
        'sse_available': realtime_transport == 'sse',
        'asset_base_url': getattr(_config, 'ASSET_BASE_URL', ''),
        'google_maps_key': GOOGLE_MAPS_API_KEY,
        'registered_games': [g for g in get_all_games() if g.show_on_portal],
        'card_template': card_template,
        'active_game_manifest': active_manifest,
    }


# ==========================================
#       PORTAL & GAME INITIALIZATION
# ==========================================

@app.route('/')
def portal():
    """Central GameHub landing portal (public, displays login modal if unauthenticated)."""
    return render_template('landing.html')


# Auto-discover colocated games, register manifests and blueprints
init_games_registry(app)


@app.teardown_appcontext
def close_db_connection(exception=None):
    """Closes request-scoped pooled SQLite connection."""
    from flask import g
    conn = getattr(g, '_db_conn', None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
