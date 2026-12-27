"""Song Guesser rules and HTTP actions for the shared round engine."""
import time
from uuid import uuid4

from flask import jsonify

from engine.rooms import validate_game_start
from engine.rounds import RoundBlueprint, launch_round
from engine.stats import match_records
from . import logic
from .manifest import MANIFEST


def results(state):
    scores = state['scores']
    highest = max(scores.values(), default=0)
    winners = [name for name, score in scores.items() if score == highest and score > 0]
    return match_records(MANIFEST.id, winners, [p for p in scores if p not in winners], scores)


song_bp = RoundBlueprint(
    game_id=MANIFEST.id, name='song_bp', url_prefix=MANIFEST.route_prefix,
    template=MANIFEST.template, min_players=MANIFEST.min_players, max_players=MANIFEST.max_players,
    initial_state_factory=logic.get_initial_state, sanitize_state_func=logic.get_client_safe_state,
    template_context=lambda: {'playlists': list(logic.load_songs_library())},
    result_records=results,
)


@song_bp.route('/clock')
def get_clock():
    return jsonify(server_time=time.time())


def host_only(handler):
    def checked(state, name, data):
        if name != state['host']:
            return jsonify(error="Nur der Host darf diese Aktion ausführen"), 403
        return handler(state, name, data)
    return checked


def preload(state):
    logic.start_new_round(state)
    if state['status'] == 'finished':
        return {'game_over': True}
    state['round'].update(id=uuid4().hex, ready_deadline=time.time() + 5)
    return {'success': True}


@song_bp.action('start_game')
@host_only
def start(state, name, data):
    if state['status'] == 'playing':
        return {'success': True}
    error = validate_game_start(MANIFEST.id, len(state['players']))
    if error:
        return jsonify(error=error), 400
    if state['status'] in ('lobby', 'finished'):
        state.update(scores={p: 0 for p in state['players']}, played_songs=[],
                     stats_recorded=False, next_round_cache=None)
        state['round']['number'] = 0
    return preload(state)


@song_bp.action('finish_game')
@host_only
def finish(state, name, data):
    if state['status'] != 'lobby':
        state['status'] = 'finished'
        state['round']['active'] = False
    return {'game_over': True}


@song_bp.action('player_ready')
def ready(state, name, data):
    current = state['round']
    if state['status'] != 'playing' or current['status'] != 'preloading':
        return {'status': current['status']}
    if name not in current['ready_players']:
        current['ready_players'].append(name)
    if set(state['players']).issubset(current['ready_players']):
        launch_round(state, state['round']['current_song']['duration'])
        return {'status': 'started'}
    return {'status': 'waiting'}


@song_bp.action('force_start')
@host_only
def force_start(state, name, data):
    if state['status'] == 'playing' and state['round']['status'] == 'preloading':
        launch_round(state, state['round']['current_song']['duration'])
    return {'success': True}


@song_bp.action('submit_guess')
def submit_guess(state, name, data):
    current = state['round']
    now = time.time()
    if (state['status'] != 'playing' or current['status'] != 'playing'
            or not current['start_time'] <= now < current['end_time']):
        return {'result': 'inactive'}
    guess = str(data.get('guess_id', ''))
    if guess not in {str(opt['id']) for opt in current['current_song']['options']}:
        return jsonify(error="Ungültige Antwort"), 400
    result, points = logic.evaluate_guess(state, name, guess, now - current['start_time'])
    return {'result': result, 'points': points, 'scores': state['scores']}


def reveal(state):
    current = state['round']
    state['status'] = 'reveal'
    last = current['number'] >= state['settings']['total_songs']
    current.update(active=False, status='reveal', reveal_answer=current['correct_answer'],
                   is_last_round=last, next_at=time.time() + 5)
    current['preload_url'] = None if last else logic.prepare_next_round(state)


@song_bp.action('end_round')
@host_only
def end_round(state, name, data):
    if state['status'] == 'playing' and state['round']['status'] == 'playing':
        reveal(state)
    return {'success': True}


@song_bp.action('advance')
def advance(state, name, data):
    """Any player can wake an expired phase if the host is offline."""
    now = time.time()
    current = state['round']
    if state['status'] == 'reveal' and now >= current.get('next_at', 0):
        if current['is_last_round']:
            state['status'] = 'finished'
        else:
            return preload(state)
    elif state['status'] == 'playing':
        if current['status'] == 'preloading' and now >= current.get('ready_deadline', 0):
            launch_round(state, state['round']['current_song']['duration'])
        elif current['status'] == 'playing' and now >= current['end_time']:
            reveal(state)
    return {'success': True}


@song_bp.action('update_settings')
def update_settings(state, name, data):
    key, value = data.get('key'), data.get('value')
    if name != state['host'] and key != 'playlists_open':
        return jsonify(error="Nur der Host kann Einstellungen anpassen"), 403
    if state['status'] != 'lobby':
        return jsonify(error="Spiel läuft bereits"), 409
    if key == 'playlists':
        value = [p.strip() for p in str(value or '').split(',') if p.strip()]
    elif key in ('time_per_song', 'total_songs'):
        try:
            value = int(value)
            if not 1 <= value <= (30 if key == 'time_per_song' else 100):
                raise ValueError
        except (ValueError, TypeError):
            return jsonify(error="Ungültige Einstellung"), 400
    elif key == 'playlists_open':
        value = str(value).lower() in ('true', '1', 'yes')
    else:
        return jsonify(error="Unbekannte Einstellung"), 400
    state['settings'][key] = value
    return {'success': True, 'settings': state['settings']}


@song_bp.action('reset_game')
@host_only
def reset(state, name, data):
    fresh = logic.get_initial_state()
    for key in ('settings', 'players', 'spectators', 'host', 'room_code'):
        if key in state:
            fresh[key] = state[key]
    fresh['scores'] = {p: 0 for p in fresh['players']}
    state.clear()
    state.update(fresh)
    return {'success': True}
