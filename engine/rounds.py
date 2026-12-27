"""Shared versioned rooms for games with simultaneous submissions."""
import time
from copy import deepcopy

from flask import jsonify

from engine.broadcasting import broadcast_state_update
from engine.multiplayer import MultiplayerBlueprint
from engine.rooms import add_spectator
from storage import get_storage
from storage.base import OptimisticLockError


class RoundBlueprint(MultiplayerBlueprint):
    def __init__(self, *, result_records, **kwargs):
        self.result_records = result_records
        super().__init__(on_join=self._join, on_heartbeat=self._heartbeat, **kwargs)

    def _view(self, state, version):
        return {**self.sanitize_state_func(state), '_room_version': version}

    def public_snapshot(self, room_code):
        snapshot = get_storage().load_versioned_lobby(self.game_id, room_code)
        return self._view(*snapshot) if snapshot else None

    def _change(self, code, operation, *, return_view=False, membership=False):
        """Retry pure mutations against fresh state, never across round boundaries."""
        db = get_storage()
        for attempt in range(5):
            snapshot = db.load_versioned_lobby(self.game_id, code)
            if not snapshot:
                return jsonify(error="Raum nicht gefunden"), 404
            state, version = snapshot
            phase = (state['status'], state['round'].get('id'), state['round']['status'])
            if not attempt:
                original = phase
            elif not membership and original != phase:
                break
            before = deepcopy(state)
            reply = operation(state)
            if not isinstance(reply, dict):
                return reply
            if before != state:
                try:
                    if not state['players'] and not state['spectators']:
                        db.delete_lobby(self.game_id, code, expected_version=version)
                        return jsonify(reply)
                    stats = None
                    if state['status'] == 'finished' and not state.get('stats_recorded'):
                        stats = self.result_records(state)
                        state['stats_recorded'] = True
                    host = db.get_user_by_username(state['host']) if state['host'] != before['host'] else None
                    public = self._view(state, version + 1)
                    db.save_lobby(self.game_id, code, state, player_count=len(state['players']),
                                  host_user_id=host['id'] if host else None, status=state['status'],
                                  expected_version=version, stats=stats)
                except OptimisticLockError:
                    continue
                version += 1
                broadcast_state_update(self.game_id, code, state, safe_state=public, save_to_storage=False)
            if return_view:
                return jsonify(self._view(state, version))
            if not membership:
                reply['state'] = self._view(state, version)
            return jsonify(reply)
        return jsonify(error="Runde geändert. Bitte aktualisieren."), 409

    def dispatch_action(self, room_code, action_name, user, data):
        handler = self.action_handlers.get(action_name)
        if not handler:
            return jsonify(error="Unbekannte Aktion"), 404
        name = user['username']

        def apply(state):
            if name not in state['players']:
                return jsonify(error="Nur Spieler dürfen Aktionen ausführen"), 403
            if data.get('round_id') and data['round_id'] != state['round'].get('id'):
                return jsonify(error="Runde abgelaufen"), 409
            return handler(state, name, data)

        return self._change(room_code.upper().strip(), apply)

    def _join(self, room_code, user):
        name = user['username']

        def join(state):
            if name not in state['players'] and name not in state['spectators']:
                if state['status'] != 'lobby':
                    add_spectator(state, name)
                elif len(state['players']) >= self.max_players:
                    return jsonify(error="Dieser Raum ist bereits voll."), 400
                else:
                    state['players'].append(name)
                    state['scores'][name] = 0
                    if state['host'] not in state['players']:
                        state['host'] = name
            return {}

        response = self._change(room_code, join, return_view=True, membership=True)
        if getattr(response, 'status_code', None) == 200:
            get_storage().upsert_heartbeat(self.game_id, room_code, name, time.time())
        return response

    @staticmethod
    def _remove(state, name):
        for key in ('players', 'spectators'):
            state[key] = [p for p in state[key] if p != name]
        state['scores'].pop(name, None)
        if state['host'] == name:
            state['host'] = next(iter(state['players'] or state['spectators']), None)
        return {'success': True}

    def _leave(self, code, username):
        reply = self._change(code, lambda state: self._remove(state, username), membership=True)
        if getattr(reply, 'status_code', None) == 200:
            get_storage().delete_heartbeat(self.game_id, code, username)
        return reply

    def _heartbeat(self, room_code, user, data):
        db = get_storage()
        name = user['username']
        snapshot = db.load_versioned_lobby(self.game_id, room_code)
        if not snapshot or name not in snapshot[0]['players'] + snapshot[0]['spectators']:
            return jsonify(room_closed=True)
        now = time.time()
        db.upsert_heartbeat(self.game_id, room_code, name, now)
        beats = db.get_room_heartbeats(self.game_id, room_code)
        members = set(snapshot[0]['players'] + snapshot[0]['spectators'])
        offline = [p for p, ts in beats.items() if p in members and now - ts > 45]
        if any(now - beats[p] > 300 for p in offline):
            def expire(state):
                for player, ts in db.get_room_heartbeats(self.game_id, room_code).items():
                    if now - ts > 300:
                        self._remove(state, player)
                return {}
            self._change(room_code, expire, membership=True)
            snapshot = db.load_versioned_lobby(self.game_id, room_code)
        return jsonify(offline=offline, state=self._view(*snapshot)) if snapshot else jsonify(room_closed=True)


def launch_round(state, duration, delay=1.2):
    round_data = state['round']
    start = time.time() + delay
    round_data.update(status='playing', start_time=start, end_time=start + duration)

