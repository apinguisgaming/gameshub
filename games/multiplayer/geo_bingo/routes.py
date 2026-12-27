"""Geo Bingo actions for the shared simultaneous round engine."""
import datetime
import math

from flask import jsonify, request

from apps.auth.decorators import login_required
from engine.rooms import get_room_state, validate_game_start
from engine.rounds import RoundBlueprint
from engine.stats import match_records
from . import logic, items as geobingo_items, geo_countries as geobingo_geo
from .manifest import MANIFEST

GAME_ID = MANIFEST.id


def get_template_context():
    """Provides items and available countries to the template."""
    global_items = geobingo_items.get_global_items()
    available_countries = geobingo_geo.get_all_countries_for_ui()
    return {
        'global_items': global_items,
        'available_countries': available_countries
    }


def results(state):
    scores = state['scores']
    best = max(scores.values(), default=0)
    leaders = [p for p in scores if scores[p] == best]
    winners = leaders if len(leaders) == 1 else []
    return match_records(GAME_ID, winners, [p for p in scores if p not in leaders], scores)


geobingo_bp = RoundBlueprint(
    game_id=GAME_ID, name='geobingo_bp', url_prefix=MANIFEST.route_prefix,
    template=MANIFEST.template, min_players=MANIFEST.min_players, max_players=MANIFEST.max_players,
    initial_state_factory=logic.get_initial_state, template_context=get_template_context,
    sanitize_state_func=logic.get_client_safe_state, player_view=logic.get_client_safe_state,
    result_records=results, spectate_when_full=True, after_departure=logic.after_departure,
    deadline_due=logic.deadline_due, expire_phase=logic.check_timer_expiration,
)


# --- ADDITIONAL NON-ACTION ENDPOINTS ---

@geobingo_bp.route('/<room_code>/check_location', methods=['POST'])
@geobingo_bp.route('/check_location', methods=['POST'])
@login_required
def check_location(room_code: str = None):
    data = request.get_json(silent=True) or request.form.to_dict()
    code = (room_code or data.get('room_code') or '').upper().strip()
    try:
        lat = float(data.get('lat', 0.0))
        lng = float(data.get('lng', 0.0))
    except (ValueError, TypeError):
        return jsonify({'error': 'Ungültige Koordinaten'}), 400

    state = get_room_state(GAME_ID, code) if code else None
    blocked_codes = state.get('settings', {}).get('blocked_countries', []) if state else []

    is_blocked, country = geobingo_geo.is_location_blocked(lat, lng, blocked_codes)
    return jsonify({
        'blocked': is_blocked,
        'country': country
    })


@geobingo_bp.route('/<room_code>/country_polygons', methods=['GET', 'POST'])
@geobingo_bp.route('/country_polygons', methods=['GET', 'POST'])
@login_required
def country_polygons(room_code: str = None):
    codes_param = request.args.get('codes')
    if not codes_param and request.is_json:
        codes_param = (request.get_json(silent=True) or {}).get('codes')

    if isinstance(codes_param, str):
        codes = [c.strip().upper() for c in codes_param.split(',') if c.strip()]
    elif isinstance(codes_param, list):
        codes = [str(c).strip().upper() for c in codes_param if str(c).strip()]
    else:
        codes = []

    code = (room_code or '').upper().strip()
    if code and not codes:
        state = get_room_state(GAME_ID, code)
        if state:
            codes = state.get('settings', {}).get('blocked_countries', [])

    polys = geobingo_geo.get_polygons_for_countries(codes)
    return jsonify({'success': True, 'countries': polys})


# --- ACTIONS ---

def words(value):
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


@geobingo_bp.action('update_settings')
def update_settings(state, name, data):
    if name != state['host']:
        return jsonify(error="Nur der Host kann Einstellungen anpassen"), 403
    if state['status'] != 'lobby':
        return jsonify(error="Spiel läuft bereits"), 409
    settings = state['settings']
    for key, low, high in [('item_count', 3, 20), ('time_limit', 0, 86400)]:
        if key in data:
            try:
                value = int(data[key])
                if not low <= value <= high:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                return jsonify(error="Ungültige Einstellung"), 400
            settings[key] = value
    if 'item_preset' in data:
        settings['item_preset'] = str(data['item_preset'])
    for key in ('selected_items', 'host_custom_items', 'custom_items', 'blocked_countries'):
        if key in data:
            settings[key] = words(data[key])
    settings['blocked_countries'] = [c.upper() for c in settings['blocked_countries']]
    return {'success': True, 'settings': settings}


@geobingo_bp.action('sync_custom_words')
def sync_custom_words(state, name, data):
    if state['status'] != 'lobby':
        return jsonify(error="Spiel läuft bereits"), 409
    items = data.get('custom_items', [])
    if not request.is_json:
        items = request.form.getlist('custom_items[]') or request.form.getlist('custom_items')
    state['player_custom_items'][name] = words(items)
    return {'success': True, 'player_custom_items': state['player_custom_items']}


@geobingo_bp.action('start_game')
def start(state, name, data):
    if name != state['host']:
        return jsonify(error="Nur der Host kann das Spiel starten"), 403
    if state['status'] != 'lobby':
        return jsonify(error="Spiel läuft bereits"), 409
    error = validate_game_start(GAME_ID, len(state['players']))
    if error:
        return jsonify(error=error), 400
    logic.setup_new_game(state)
    return {'success': True}


@geobingo_bp.action('save_proof')
def save_proof(state, name, data):
    if logic.check_timer_expiration(state):
        # Commit expiration even if this request was the first to observe it.
        return {'success': False, 'error': 'Zeit abgelaufen'}
    pano = data.get('pano_id')
    if not isinstance(pano, str) or not pano.strip() or len(pano) > 512:
        return jsonify(error="Ungültige Pano-ID"), 400
    try:
        index = int(data.get('item_idx', -1))
        defaults = dict(lat=0, lng=0, heading=0, pitch=0, zoom=1, fov=90)
        proof = {key: float(data.get(key, default)) for key, default in defaults.items()}
        if (not all(math.isfinite(v) for v in proof.values())
                or abs(proof['lat']) > 90 or abs(proof['lng']) > 180):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        return jsonify(error="Ungültige Fotodaten"), 400
    success, error = logic.record_proof(state, name, index, dict(proof, pano_id=pano))
    if not success:
        return jsonify(error=error), 400
    return {'success': True, 'completed_count': state['completed_count'][name],
            'proofs_for_me': state['proofs'][name]}


@geobingo_bp.action('submit_judgement')
def submit_judgement(state, name, data):
    try:
        index = int(data.get('item_idx', -1))
    except (TypeError, ValueError, OverflowError):
        return jsonify(error="Ungültiger Item-Index"), 400
    vote = str(data.get('approved')).lower()
    if vote not in ('true', '1', 'yes', 'ja', 'false', '0', 'no', 'nein'):
        return jsonify(error="Ungültige Stimme"), 400
    success, error = logic.submit_judgement(
        state, name, data.get('target_player'), index, vote in ('true', '1', 'yes', 'ja'))
    if not success:
        return jsonify(error=error), 400
    return {'success': True}


@geobingo_bp.action('send_chat')
def send_chat(state, name, data):
    text = str(data.get('message') or '').strip()
    if not text:
        return jsonify(error="Leere Nachricht"), 400
    message = {'sender': name, 'text': text[:300], 'time': datetime.datetime.now().strftime("%H:%M"),
               'item_idx': state['judge_phase']['item_index']}
    state['chat_messages'] = state['chat_messages'][-49:] + [message]
    return {'success': True, 'message': message}


@geobingo_bp.action('reset_game')
def reset_game(state, name, data):
    fresh = logic.get_initial_state()
    for key in ('room_code', 'settings', 'players', 'spectators', 'player_custom_items', 'host'):
        if key in state:
            fresh[key] = state[key]
    state.clear()
    state.update(fresh)
    return {'success': True}


@geobingo_bp.action('check_timer')
def check_timer(state, name, data):
    logic.check_timer_expiration(state)
    return {'status': 'ok'}
