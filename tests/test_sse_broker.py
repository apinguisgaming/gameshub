"""Unit tests for the in-memory SSE broker and broadcasting backend selection."""
import json
import os
import queue
from unittest.mock import MagicMock, patch

from engine.sse import SSEBroker, format_sse, get_sse_broker
from engine.broadcasting import broadcast_state_update, get_realtime_backend


def _parse_sse(frame: str):
    """Parse a single SSE frame into (event_name, parsed_data)."""
    event_name = None
    data_str = None
    for line in frame.strip().splitlines():
        if line.startswith('event: '):
            event_name = line[7:]
        elif line.startswith('data: '):
            data_str = line[6:]
    return event_name, json.loads(data_str) if data_str is not None else None


def test_get_sse_broker_singleton():
    assert get_sse_broker() is get_sse_broker()


def test_format_sse_frame():
    frame = format_sse('state-update', {'_room_version': 3, 'ok': True})
    assert frame.startswith('event: state-update\n')
    assert frame.endswith('\n\n')
    name, payload = _parse_sse(frame)
    assert name == 'state-update'
    assert payload == {'_room_version': 3, 'ok': True}


def test_presence_connect_dedupe_and_disconnect():
    broker = SSEBroker()
    sub_b = broker.subscribe('game-ROOM', username='bob')
    name, payload = _parse_sse(sub_b.queue.get_nowait())
    assert name == 'presence'
    assert payload == {'users': ['bob']}

    # Second distinct user joins -> sorted unique list sent to both
    sub_a = broker.subscribe('game-ROOM', username='alice')
    assert _parse_sse(sub_a.queue.get_nowait()) == ('presence', {'users': ['alice', 'bob']})
    assert _parse_sse(sub_b.queue.get_nowait()) == ('presence', {'users': ['alice', 'bob']})

    # Duplicate tab for bob -> still sorted unique
    sub_b2 = broker.subscribe('game-ROOM', username='bob')
    assert _parse_sse(sub_b2.queue.get_nowait()) == ('presence', {'users': ['alice', 'bob']})
    assert _parse_sse(sub_a.queue.get_nowait()) == ('presence', {'users': ['alice', 'bob']})
    assert _parse_sse(sub_b.queue.get_nowait()) == ('presence', {'users': ['alice', 'bob']})

    # Closing one bob tab keeps bob in presence
    broker.unsubscribe(sub_b)
    assert broker.get_presence('game-ROOM') == ['alice', 'bob']
    assert _parse_sse(sub_a.queue.get_nowait()) == ('presence', {'users': ['alice', 'bob']})
    assert _parse_sse(sub_b2.queue.get_nowait()) == ('presence', {'users': ['alice', 'bob']})

    # Closing last bob tab removes bob
    broker.unsubscribe(sub_b2)
    assert broker.get_presence('game-ROOM') == ['alice']
    assert _parse_sse(sub_a.queue.get_nowait()) == ('presence', {'users': ['alice']})

    broker.unsubscribe(sub_a)
    assert broker.subscriber_count('game-ROOM') == 0
    assert broker.get_presence('game-ROOM') == []


def test_publish_bounded_queue_drops_oldest_without_blocking():
    broker = SSEBroker(max_queue_size=64)
    sub = broker.subscribe('game-FULL')
    # Drain initial presence frame
    sub.queue.get_nowait()

    # Publish more than max_queue_size events
    for i in range(70):
        count = broker.publish('game-FULL', 'state-update', {'seq': i})
        assert count == 1

    assert sub.queue.qsize() == 64
    received = []
    while True:
        try:
            _, data = _parse_sse(sub.queue.get_nowait())
            received.append(data['seq'])
        except queue.Empty:
            break

    assert received == list(range(6, 70))
    broker.unsubscribe(sub)


def test_stream_connected_presence_event_keepalive_and_cleanup():
    broker = SSEBroker()
    gen = broker.stream('game-STRM', username='charlie', keepalive_seconds=0.02)

    assert _parse_sse(next(gen)) == ('connected', {'ok': True})
    assert _parse_sse(next(gen)) == ('presence', {'users': ['charlie']})

    broker.publish('game-STRM', 'delta-state', {'_delta': True, 'changes': {'_room_version': 2}})
    assert _parse_sse(next(gen)) == ('delta-state', {'_delta': True, 'changes': {'_room_version': 2}})

    # Timeout triggers SSE comment keepalive
    assert next(gen) == ': ping\n\n'
    assert broker.subscriber_count('game-STRM') == 1

    gen.close()
    assert broker.subscriber_count('game-STRM') == 0
    assert broker.get_presence('game-STRM') == []


def test_get_realtime_backend_env_defaults():
    with patch.dict(os.environ, {}, clear=True):
        assert get_realtime_backend() == 'pusher'

    with patch.dict(os.environ, {'K_SERVICE': 'gamehub-web'}, clear=True):
        assert get_realtime_backend() == 'sse'

    with patch.dict(os.environ, {'K_SERVICE': 'gamehub-web', 'REALTIME_BACKEND': 'pusher'}, clear=True):
        assert get_realtime_backend() == 'pusher'

    with patch.dict(os.environ, {'REALTIME_BACKEND': 'SSE'}, clear=True):
        assert get_realtime_backend() == 'sse'


def test_broadcast_state_update_uses_sse_without_pusher():
    broker = SSEBroker()
    sub = broker.subscribe('connect_four-SSE1', username='alice')
    # Drain initial presence
    sub.queue.get_nowait()

    state = {'_room_version': 1, 'status': 'playing', 'players': ['alice', 'bob']}
    with patch.dict(os.environ, {'REALTIME_BACKEND': 'sse'}), \
         patch('engine.broadcasting.get_sse_broker', return_value=broker), \
         patch('engine.broadcasting.get_pusher_client') as mock_pusher:
        result = broadcast_state_update(
            game_id='connect_four',
            room_code='sse1',
            state=state,
            event_name='auto',
            force_full=True,
            extra_events=[('custom-ping', {'hello': 'world'})],
            save_to_storage=False,
        )

    assert result == {'success': True}
    mock_pusher.assert_not_called()

    extra_name, extra_payload = _parse_sse(sub.queue.get_nowait())
    assert extra_name == 'custom-ping'
    assert extra_payload == {'hello': 'world'}

    state_name, state_payload = _parse_sse(sub.queue.get_nowait())
    assert state_name == 'full-state'
    assert state_payload['_room_version'] == 1
    broker.unsubscribe(sub)
