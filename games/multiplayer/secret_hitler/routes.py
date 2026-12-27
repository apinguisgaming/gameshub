"""Secret Hitler permissions and actions for versioned multiplayer rooms."""
from uuid import uuid4

from flask import jsonify, request

from apps.auth.decorators import login_required, get_current_user
from engine.heartbeat import record_player_heartbeat
from engine.rooms import create_room, get_room_state, validate_game_start
from engine.rounds import RoundBlueprint
from engine.stats import match_records
from storage import get_storage
from . import logic
from .manifest import MANIFEST

GAME_ID = MANIFEST.id


def member(state, user, data):
    name = user['username']
    ids = state['player_uuids']
    ids[name] = data.get('uuid') or ids.get(name) or uuid4().hex
    if name in state['players']:
        state['avatars'][name] = data.get('avatar_pref') or state['avatars'].get(name) or user.get('avatar') or 'avatar_1'
        state['card_styles'][name] = data.get('style_pref') or state['card_styles'].get(name) or 'style_standard'
    return {'your_uuid': ids[name]}


def create_new_room():
    user = get_current_user()
    state = logic.get_initial_state()
    state['players'] = [user['username']]
    member(state, user, request.get_json(silent=True) or request.form)
    code = create_room(GAME_ID, user['username'], user['id'], state)
    record_player_heartbeat(GAME_ID, code, user['username'])
    return jsonify(success=True, room_code=code)


def results(state):
    liberals_won = state['winner'] == 'Liberals'
    winners = [p for p in state['players'] if (state['roles'][p] == 'Liberal') == liberals_won]
    return match_records(GAME_ID, winners, [p for p in state['players'] if p not in winners])


secret_bp = RoundBlueprint(
    game_id=GAME_ID, name='secret_bp', url_prefix=MANIFEST.route_prefix,
    template=MANIFEST.template, min_players=MANIFEST.min_players, max_players=MANIFEST.max_players,
    initial_state_factory=logic.get_initial_state, sanitize_state_func=logic.get_full_state,
    custom_create_room_fn=create_new_room, on_member=member, after_departure=logic.after_departure,
    result_records=results, finish_status='game_over', turn_key=logic.turn_key,
    player_view=logic.player_view,
)


# --- NON-ACTION GET ENDPOINTS ---

@secret_bp.route('/<room_code>/get_my_role', methods=['GET'])
@secret_bp.route('/get_my_role', methods=['GET'])
@secret_bp.route('/<room_code>/my_role', methods=['GET'])
@secret_bp.route('/my_role', methods=['GET'])
@login_required
def get_my_role(room_code: str = None):
    """Returns the authenticated player's secret role and faction information."""
    user = get_current_user()
    code = (room_code or request.args.get('room_code') or '').upper().strip()

    if not code:
        code = get_storage().find_player_room(GAME_ID, user['username'])

    if not code:
        return jsonify({"role": None, "info": "Kein Raumcode angegeben."}), 400

    state = get_room_state(GAME_ID, code)
    if not state:
        return jsonify({"role": None, "info": "Raum nicht gefunden."}), 404

    username = user['username']
    role = state.get('roles', {}).get(username)
    if not role:
        return jsonify({"role": None, "info": "Keine Rolle zugewiesen."})

    players = state.get('players', [])
    roles = state.get('roles', {})

    if role == 'Liberal':
        info = "Du bist ein Liberaler. Finde die Faschisten und verabschiede 5 liberale Gesetze."
    elif role == 'Hitler':
        fascists = [p for p, r in roles.items() if r == 'Fascist']
        if state.get('starting_count', len(players)) <= 6:
            info = f"Du bist Hitler. Dein Mitfaschist: {', '.join(fascists) if fascists else 'Keiner'}."
        else:
            info = "Du bist Hitler. Du kennst deine Mitfaschisten nicht."
    elif role == 'Fascist':
        hitler = [p for p, r in roles.items() if r == 'Hitler']
        other_fascists = [p for p, r in roles.items() if r == 'Fascist' and p != username]
        parts = []
        if hitler:
            parts.append(f"Hitler: {hitler[0]}")
        if other_fascists:
            parts.append(f"Faschisten: {', '.join(other_fascists)}")
        info = "Du bist ein Faschist. " + (". ".join(parts) if parts else "")
    else:
        info = role

    return jsonify({"role": role, "info": info})


@secret_bp.route('/<room_code>/my_hand', methods=['GET'])
@secret_bp.route('/my_hand', methods=['GET'])
@login_required
def my_hand(room_code: str = None):
    """Returns confidential policy card hand strictly to the active President or Chancellor."""
    user = get_current_user()
    code = (room_code or request.args.get('room_code') or '').upper().strip()

    state = get_room_state(GAME_ID, code)
    if not state:
        return jsonify({"hand": [], "step": None})

    return jsonify(hand=logic.private_hand(state, user['username']), step=state.get('legislative_step'))


@secret_bp.route('/<room_code>/my_action', methods=['GET'])
@secret_bp.route('/my_action', methods=['GET'])
@login_required
def my_action(room_code: str = None):
    """Returns executive action payload strictly to the authorized President."""
    user = get_current_user()
    code = (room_code or request.args.get('room_code') or '').upper().strip()

    state = get_room_state(GAME_ID, code)
    if not state:
        return jsonify({"action": None, "payload": None})

    return jsonify(logic.private_action(state, user['username']))


def requires(office=None, phase=None, step=None):
    """Check permissions against the same snapshot used for the move."""
    def decorate(handler):
        def checked(state, name, data):
            if office == 'host' and state['host'] != name:
                return jsonify(error="Nur der Host darf diese Aktion ausführen"), 403
            if phase:
                if name in state['dead_players']:
                    return jsonify(error="Ausgeschiedene Spieler dürfen nicht handeln"), 403
                if office == 'president' and state['players'][state['president_index']] != name:
                    return jsonify(error="Nur der Präsident darf diese Aktion ausführen"), 403
                if office == 'chancellor' and state['chancellor_nominee'] != name:
                    return jsonify(error="Nur der Kanzler darf diese Aktion ausführen"), 403
                if (state['status'] != 'playing' or state['phase'] != phase
                        or (step and state['legislative_step'] != step)):
                    return jsonify(error="Diese Aktion ist gerade nicht möglich"), 409
            return handler(state, name, data)
        return checked
    return decorate


@secret_bp.action('change_avatar')
@secret_bp.action('set_avatar')
def set_avatar(state, username, data):
    avatar = data.get('avatar')
    if not avatar:
        return jsonify(error="Kein Avatar angegeben"), 400
    my_style = state.get('card_styles', {}).get(username, 'style_standard')
    for p, av in state.get('avatars', {}).items():
        if p != username:
            p_style = state.get('card_styles', {}).get(p, 'style_standard')
            if av == avatar and p_style == my_style:
                return jsonify({"error": "Dieser Avatar ist in diesem Stil bereits vergeben."}), 400

    state.setdefault('avatars', {})[username] = avatar
    return {'success': True, 'avatar': avatar}


@secret_bp.action('change_style')
@secret_bp.action('set_style')
def set_style(state, username, data):
    style = data.get('style')
    if not style:
        return jsonify(error="Kein Stil angegeben"), 400
    my_avatar = state.get('avatars', {}).get(username, 'avatar_1')
    collision = False
    for p, st in state.get('card_styles', {}).items():
        if p != username and st == style:
            if state.get('avatars', {}).get(p) == my_avatar:
                collision = True
                break

    if collision:
        taken_in_style = {
            state.get('avatars', {}).get(p)
            for p, st in state.get('card_styles', {}).items()
            if p != username and st == style
        }
        for i in range(1, 25):
            candidate = f"avatar_{i}"
            if candidate not in taken_in_style:
                state.setdefault('avatars', {})[username] = candidate
                break

    state.setdefault('card_styles', {})[username] = style
    return {'success': True, 'style': style, 'avatar': state['avatars'].get(username)}


@secret_bp.action('kick_player')
@requires('host')
def kick(state, name, data):
    target = data.get('name')
    if target == name or target not in state['players'] + state['spectators']:
        return jsonify(error="Ungültiges Ziel"), 400
    state['player_uuids'].pop(target, None)
    return secret_bp._remove(state, target)


@secret_bp.action('start_game')
@requires('host')
def start(state, name, data):
    if state['status'] != 'lobby':
        return jsonify(error="Spiel läuft bereits"), 409
    error = validate_game_start(GAME_ID, len(state['players']))
    if error:
        return jsonify(error=error), 400
    logic.setup_new_game(state)
    return {'success': True}


@secret_bp.action('nominate_chancellor')
@requires('president', 'nominating')
def nominate(state, name, data):
    nominee = data.get('nominee')
    living = [p for p in state['players'] if p not in state['dead_players']]
    if nominee not in living or nominee == name:
        return jsonify(error="Ungültiger Kandidat"), 400
    if nominee == state['previous_chancellor'] or (len(living) > 5 and nominee == state['previous_president']):
        return jsonify(error="Amtszeitbeschränkung: Dieser Spieler war kürzlich im Amt."), 400
    state.update(chancellor_nominee=nominee, phase='voting', votes={})
    logic.add_log(state, f"{name} hat {nominee} als Kanzler nominiert.")
    return {'success': True}


@secret_bp.action('submit_vote')
@requires(phase='voting')
def vote(state, name, data):
    choice = data.get('vote')
    if choice not in ('Ja', 'Nein'):
        return jsonify(error="Ungültige Stimme"), 400
    if name in state['votes']:
        return jsonify(error="Stimme bereits abgegeben"), 409
    state['votes'][name] = choice
    if all(p in state['votes'] or p in state['dead_players'] for p in state['players']):
        logic.process_vote_outcome(state)
    return {'success': True}


def discard(state, data, expected):
    try:
        index = int(data.get('index'))
    except (ValueError, TypeError, OverflowError):
        return False
    if len(state['hand']) != expected or not 0 <= index < expected:
        return False
    state['discard_pile'].append(state['hand'].pop(index))
    return True


@secret_bp.action('president_discard')
@requires('president', 'legislative', 'president_session')
def pres_discard(state, name, data):
    if not discard(state, data, 3):
        return jsonify(error="Ungültiger Kartenindex"), 400
    state['legislative_step'] = 'chancellor_session'
    logic.add_log(state, f"Präsident {name} hat zwei Karten an den Kanzler weitergegeben.")
    return {'success': True}


@secret_bp.action('chancellor_discard')
@requires('chancellor', 'legislative', 'chancellor_session')
def chan_discard(state, name, data):
    if not discard(state, data, 2):
        return jsonify(error="Ungültiger Kartenindex"), 400
    policy = state['hand'].pop()
    state['liberal_board' if policy == 'Liberal' else 'fascist_board'] += 1
    state['last_enacted'] = policy
    logic.add_log(state, f"Kanzler {name} hat ein {policy} Gesetz verabschiedet.")
    if not logic.check_win_conditions(state):
        if policy != 'Fascist' or not logic.perform_executive_action_check(state):
            logic.advance_president(state)
    return {'success': True}


@secret_bp.action('call_veto')
@secret_bp.action('propose_veto')
@requires('chancellor', 'legislative', 'chancellor_session')
def call_veto(state, name, data):
    if state['fascist_board'] != 5 or state['veto_declined']:
        return jsonify(error="Veto nicht verfügbar"), 400
    state['legislative_step'] = 'veto_consent'
    logic.add_log(state, f"Kanzler {name} bittet um Veto.")
    return {'success': True}


@secret_bp.action('respond_to_veto')
@requires('president', 'legislative', 'veto_consent')
def respond_veto(state, name, data):
    consent = str(data.get('consent')).lower() == 'true' or data.get('decision') == 'agree'
    if consent:
        state.setdefault('discard_pile', []).extend(state.get('hand', []))
        state['hand'] = []
        state['election_tracker'] = state.get('election_tracker', 0) + 1
        logic.add_log(state, "Präsident stimmte dem Veto zu. Gesetze verworfen.")

        if state['election_tracker'] >= 3:
            logic.perform_chaos_enactment(state)
        else:
            logic.advance_president(state)
    else:
        state['legislative_step'] = 'chancellor_session'
        state['veto_declined'] = True
        logic.add_log(state, "Präsident lehnte das Veto ab. Kanzler muss verabschieden.")

    return {'success': True}


@secret_bp.action('perform_action')
@requires('president', 'executive_action')
def action(state, name, data):
    target = data.get('target')
    power = state['pending_action']
    if target not in state['players'] or target == name or target in state['dead_players']:
        return jsonify(error="Ungültiges Ziel"), 400
    if power == 'execution':
        state['dead_players'].append(target)
        logic.add_log(state, f"Präsident {name} hat {target} exekutiert!")
        if not logic.check_win_conditions(state):
            logic.advance_president(state)
    elif power == 'investigate' and state['action_payload'] is None:
        party = 'Liberal' if state['roles'][target] == 'Liberal' else 'Fascist'
        state['action_payload'] = party
        logic.add_log(state, f"Präsident {name} hat {target} untersucht.")
        return {'success': True, 'result': party}
    elif power == 'special_election':
        state.update(return_president_index=state['president_index'], president_index=state['players'].index(target),
                     phase='nominating', pending_action=None, chancellor_nominee=None, veto_declined=False)
        logic.add_log(state, f"Sonderwahl: {target} ist der nächste Präsidentschaftskandidat.")
    else:
        return jsonify(error="Aktion nicht verfügbar"), 409
    return {'success': True}


@secret_bp.action('end_action')
@requires('president', 'executive_action')
def end_action(state, name, data):
    if state['pending_action'] not in ('peek', 'investigate') or state['action_payload'] is None:
        return jsonify(error="Aktion noch nicht abgeschlossen"), 409
    logic.advance_president(state)
    return {'success': True}


@secret_bp.action('toggle_setting')
@requires('host')
def toggle_setting(state, name, data):
    setting = data.get('setting')
    if setting not in state['settings'] or state['status'] != 'lobby':
        return jsonify(error="Ungültige Einstellung"), 400
    state['settings'][setting] = not state['settings'][setting]
    return {'success': True, 'settings': state['settings']}


@secret_bp.action('reset_game')
@requires('host')
def reset_game(state, name, data):
    logic.reset_room(state)
    return {'success': True}
