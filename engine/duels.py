"""Two-player matches. Actions mutate a snapshot and return extra response fields.

Only a successful dictionary result commits. Flask error responses leave the
snapshot untouched in storage. Never replay a stale move on a subsequent turn.
"""
from flask import jsonify

from engine.broadcasting import broadcast_state_update
from engine.multiplayer import MultiplayerBlueprint
from engine.rooms import add_spectator
from engine.stats import match_records
from storage import get_storage
from storage.base import OptimisticLockError


class DuelBlueprint(MultiplayerBlueprint):
    def __init__(self, *, active_phases, **kwargs):
        self.active_phases = frozenset(active_phases)
        super().__init__(on_join=self._join_request, min_players=2, max_players=2, **kwargs)
        self.register_error_handler(OptimisticLockError, self._conflict)

    @staticmethod
    def _conflict(error):
        return jsonify(error="Spielstand geändert. Bitte aktualisieren."), 409

    def public_snapshot(self, room_code):
        snapshot = get_storage().load_versioned_lobby(self.game_id, room_code)
        if not snapshot:
            return None
        state, version = snapshot
        return {**self.sanitize_state_func(state), '_room_version': version}

    def _commit(self, code, state, version, roster):
        db = get_storage()
        winner = state.get('winner')
        stats = None
        if (state['status'] == 'finished' and not state.get('stats_recorded')
                and len(roster) == 2 and winner in roster):
            scores = {p: state['scores'].get(p, 0) for p in roster}
            stats = match_records(self.game_id, [winner], [p for p in roster if p != winner], scores)
            state['stats_recorded'] = True

        if state['status'] != 'finished':
            state.pop('forfeited_by', None)
        host = db.get_user_by_username(state['host']) if state['players'] != roster else None
        # A successful conditional write increments the SQLite version exactly once.
        public = {**self.sanitize_state_func(state), '_room_version': version + 1}
        db.save_lobby(self.game_id, code, state, host_user_id=host['id'] if host else None,
                      player_count=len(state['players']), status=state['status'],
                      expected_version=version, stats=stats)
        broadcast_state_update(self.game_id, code, state, safe_state=public, save_to_storage=False)

    def _join(self, state, name):
        players = state['players']
        if name in players or name in state['spectators']:
            return False
        if state['status'] != 'lobby' or len(players) >= 2:
            add_spectator(state, name)
        else:
            players.append(name)
            state.setdefault('scores', {})[name] = 0
            if state.get('host') not in players:
                state['host'] = players[0]
        return True

    def dispatch_action(self, room_code, action_name, user, data):
        handler = self.action_handlers.get(action_name)
        if not handler:
            return jsonify(error="Unbekannte Aktion"), 404
        room_code = room_code.upper().strip()
        snapshot = get_storage().load_versioned_lobby(self.game_id, room_code)
        if not snapshot:
            return jsonify(error="Raum nicht gefunden"), 404
        state, version = snapshot
        roster = list(state['players'])
        name = user['username']
        if name not in roster:
            return jsonify(error="Nur Spieler dürfen Aktionen ausführen"), 403
        result = handler(room_code, user, state, data)
        if not isinstance(result, dict):
            return result
        self._commit(room_code, state, version, roster)
        view = self.sanitize_state_func(state, for_player=name)
        return jsonify(success=True, state={**view, '_room_version': version + 1}, **result)

    @staticmethod
    def _membership_change(operation, code, username):
        # A join or departure can be re-evaluated on a newer roster. Moves cannot.
        for attempt in range(3):
            try:
                return operation(code, username)
            except OptimisticLockError:
                if attempt == 2:
                    raise

    def _join_request(self, room_code, user):
        return self._membership_change(self._join_room, room_code, user['username'])

    def _join_room(self, code, name):
        snapshot = get_storage().load_versioned_lobby(self.game_id, code)
        if not snapshot:
            return jsonify(error="Raum nicht gefunden"), 404
        state, version = snapshot
        roster = list(state['players'])
        if self._join(state, name):
            self._commit(code, state, version, roster)
        return jsonify(self.sanitize_state_func(state, for_player=name))

    def _leave(self, code, username):
        return self._membership_change(self._leave_room, code, username)

    def _leave_room(self, code, username):
        db = get_storage()
        snapshot = db.load_versioned_lobby(self.game_id, code)
        if not snapshot:
            return jsonify(success=True)
        state, version = snapshot
        roster = list(state['players'])
        players, spectators = state['players'], state['spectators']
        if username in players:
            players.remove(username)
            if state['status'] in self.active_phases and players:
                winner = players[0]
                state.update(status='finished', winner=winner, turn=None, forfeited_by=username)
                state['scores'][winner] = state['scores'].get(winner, 0) + 1
        elif username in spectators:
            spectators.remove(username)
        else:
            return jsonify(success=True)

        if not players and not spectators:
            db.delete_lobby(self.game_id, code, expected_version=version)
        else:
            if state['host'] == username:
                state['host'] = (players or spectators)[0]
            self._commit(code, state, version, roster)
        return jsonify(success=True)
