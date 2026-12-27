"""4-Gewinnt route handlers powered by GameHub Multiplayer Blueprint."""
from flask import jsonify
from engine.rooms import validate_game_start
from engine.duels import DuelBlueprint
from . import logic as c4_logic

GAME_ID = 'connect_four'


connect_four_bp = DuelBlueprint(
    game_id=GAME_ID,
    name='connect_four_bp',
    url_prefix='/connect-four',
    template='connect_four.html',
    initial_state_factory=c4_logic.get_initial_state,
    sanitize_state_func=c4_logic.get_client_safe_state,
    active_phases=('playing',),
)


@connect_four_bp.action('start_game')
def action_start_game(room_code: str, user: dict, state: dict, data: dict):
    """Host action to start the match."""
    username = user['username']
    if username != state.get('host'):
        return jsonify({'error': 'Nur der Host kann das Spiel starten'}), 403

    err = validate_game_start(GAME_ID, len(state.get('players', [])))
    if err:
        return jsonify({'error': err}), 400

    success, msg = c4_logic.start_game(state)
    if not success:
        return jsonify({'error': msg}), 400

    return {}


@connect_four_bp.action('drop_disc')
def action_drop_disc(room_code: str, user: dict, state: dict, data: dict):
    """Active player drops a disc into a column."""
    username = user['username']
    col = data.get('col')
    if col is None:
        return jsonify({'error': 'Spalte nicht angegeben'}), 400

    try:
        col = int(col)
    except (ValueError, TypeError):
        return jsonify({'error': 'Ungültige Spaltenangabe'}), 400

    success, msg = c4_logic.drop_disc(state, username, col)
    if not success:
        return jsonify({'error': msg}), 400

    return {}


@connect_four_bp.action('restart_game')
def action_restart_game(room_code: str, user: dict, state: dict, data: dict):
    """Restarts a finished game for another round."""
    username = user['username']
    players = state.get('players', [])
    if username not in players and username != state.get('host'):
        return jsonify({'error': 'Nur teilnehmende Spieler können die Revanche starten'}), 403

    success, msg = c4_logic.restart_game(state)
    if not success:
        return jsonify({'error': msg}), 400

    return {}


@connect_four_bp.action('reset_lobby')
def action_reset_lobby(room_code: str, user: dict, state: dict, data: dict):
    """Host resets game back to lobby."""
    if user['username'] != state.get('host'):
        return jsonify({'error': 'Nur der Host kann zurück zur Lobby'}), 403

    state['status'] = 'lobby'
    state['board'] = [[None for _ in range(c4_logic.COLS)] for _ in range(c4_logic.ROWS)]
    state['winning_cells'] = []
    state['winner'] = None
    state['is_draw'] = False

    return {}
