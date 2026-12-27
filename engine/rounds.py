"""Shared versioned rooms for games with simultaneous submissions."""
import time
from copy import deepcopy
from uuid import uuid4

from flask import jsonify

from apps.auth.decorators import get_current_user
from engine.broadcasting import broadcast_state_update
from engine.multiplayer import MultiplayerBlueprint
from engine.rooms import add_spectator
from storage import get_storage
from storage.base import OptimisticLockError


class RoundBlueprint(MultiplayerBlueprint):
    def __init__(self, *, result_records, player_view=None, spectate_when_full=False,
                 after_departure=None, deadline_due=None, expire_phase=None,
                 finish_status='finished', turn_key=None, on_member=None, **kwargs):
        self.finish_status = finish_status
        self.turn_key = turn_key
        self.on_member = on_member
        self.result_records = result_records
        self.player_view = player_view
        self.spectate_when_full = spectate_when_full
        self.after_departure = after_departure
        self.deadline_due = deadline_due
        self.expire_phase = expire_phase
        super().__init__(on_join=self._join, on_heartbeat=self._heartbeat, **kwargs)

    def _view(self, state, version):
        if self.player_view:
            return {**self.player_view(state, get_current_user()['username']), '_room_version': version}
        return {**self.sanitize_state_func(state), '_room_version': version}

    def public_snapshot(self, room_code):
        snapshot = get_storage().load_versioned_lobby(self.game_id, room_code)
        if not snapshot:
            return None
        if self.player_view:
            state, _ = snapshot
            if get_current_user()['username'] not in state['players'] + state['spectators']:
                return None
        return self._view(*snapshot)

    def _change(self, code, operation, *, return_view=False, membership=False):
        """Retry pure mutations against fresh state, never across round boundaries."""
        db = get_storage()
        for attempt in range(max(5, self.max_players)):
            snapshot = db.load_versioned_lobby(self.game_id, code)
            if not snapshot:
                return jsonify(error="Raum nicht gefunden"), 404
            state, version = snapshot
            current = state.get('round', {})
            phase = (state['status'], current.get('id', state.get('round_id')), current.get('status'))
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
                    # Parallel votes share a token. Rotate it when the eligible action changes.
                    if self.turn_key and self.turn_key(before) != self.turn_key(state):
                        state['round_id'] = uuid4().hex
                    if (state['status'] == self.finish_status and before['status'] != self.finish_status
                            and not state.get('stats_recorded')):
                        stats = self.result_records(state)
                        state['stats_recorded'] = True
                    host = db.get_user_by_username(state['host']) if state['host'] != before['host'] else None
                    # A shared channel must never carry a player's personalized snapshot.
                    public = {'_room_version': version + 1} if self.player_view else self._view(state, version + 1)
                    db.save_lobby(self.game_id, code, state, player_count=len(state['players']),
                                  host_user_id=host['id'] if host else None, status=state['status'],
                                  expected_version=version, stats=stats)
                except OptimisticLockError:
                    continue
                version += 1
                broadcast_state_update(self.game_id, code, state, safe_state=public, save_to_storage=False)
            if return_view:
                return jsonify({**self._view(state, version), **reply})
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
            round_id = state.get('round', {}).get('id', state.get('round_id'))
            if data.get('round_id') and data['round_id'] != round_id:
                return jsonify(error="Runde abgelaufen"), 409
            return handler(state, name, data)

        return self._change(room_code.upper().strip(), apply)

    def _join(self, room_code, user, data):
        name = user['username']

        def join(state):
            if name not in state['players'] and name not in state['spectators']:
                if str(data.get('rejoin_only')).lower() == 'true':
                    return jsonify(error='silent_fail')
                full = len(state['players']) >= self.max_players
                if state['status'] != 'lobby' or (full and self.spectate_when_full):
                    add_spectator(state, name)
                elif full:
                    return jsonify(error="Dieser Raum ist bereits voll."), 400
                else:
                    state['players'].append(name)
                    if 'scores' in state:
                        state['scores'][name] = 0
                    if state['host'] not in state['players']:
                        state['host'] = name
            return self.on_member(state, user, data) if self.on_member else {}

        response = self._change(room_code, join, return_view=True, membership=True)
        if getattr(response, 'status_code', None) == 200 and not response.get_json().get('error'):
            get_storage().upsert_heartbeat(self.game_id, room_code, name, time.time())
        return response

    def _remove(self, state, name):
        previous = state['players']
        for key in ('players', 'spectators'):
            state[key] = [p for p in state[key] if p != name]
        state.get('scores', {}).pop(name, None)
        if state['host'] == name:
            state['host'] = next(iter(state['players'] or state['spectators']), None)
        if self.after_departure and name in previous:
            self.after_departure(state, name, previous)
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
        evict = any(now - beats[p] > 300 for p in offline)
        if evict or (self.deadline_due and self.deadline_due(snapshot[0])):
            def expire(state):
                if evict:
                    for player, ts in db.get_room_heartbeats(self.game_id, room_code).items():
                        if now - ts > 300:
                            self._remove(state, player)
                if self.deadline_due and self.deadline_due(state):
                    self.expire_phase(state)
                return {}
            self._change(room_code, expire, membership=True)
            snapshot = db.load_versioned_lobby(self.game_id, room_code)
        return jsonify(offline=offline, state=self._view(*snapshot)) if snapshot else jsonify(room_closed=True)


def launch_round(state, duration, delay=1.2):
    round_data = state['round']
    start = time.time() + delay
    round_data.update(status='playing', start_time=start, end_time=start + duration)

