"""In-memory Server-Sent Events (SSE) broker for GameHub.

Thread-safe pub/sub broker for Cloud Run / single-instance deployments where
external WebSocket services (such as Pusher) are not required.
"""
from dataclasses import dataclass, field
import json
import queue
import threading
from typing import Any, Dict, Generator, List, Optional, Set


def format_sse(event_name: str, payload: Any) -> str:
    """Serialize an event name and JSON payload into an SSE wire frame."""
    data = json.dumps(payload, separators=(',', ':'), ensure_ascii=False, default=str)
    return f"event: {event_name}\ndata: {data}\n\n"


@dataclass(eq=False)
class Subscription:
    """Handle for a single active SSE subscriber."""
    channel: str
    username: Optional[str]
    queue: "queue.Queue[str]" = field(default_factory=lambda: queue.Queue(maxsize=64))


class SSEBroker:
    """Thread-safe in-memory SSE broker with bounded queues and presence tracking."""

    def __init__(self, max_queue_size: int = 64):
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._subscribers: Dict[str, Set[Subscription]] = {}

    def _get_presence_locked(self, channel: str) -> List[str]:
        subs = self._subscribers.get(channel)
        if not subs:
            return []
        return sorted({sub.username for sub in subs if sub.username})

    @staticmethod
    def _enqueue_nowait(sub: Subscription, frame: str) -> None:
        """Enqueue a frame without blocking; drop the oldest entry if full."""
        try:
            sub.queue.put_nowait(frame)
            return
        except queue.Full:
            pass
        try:
            sub.queue.get_nowait()
        except queue.Empty:
            pass
        try:
            sub.queue.put_nowait(frame)
        except queue.Full:
            pass

    def get_presence(self, channel: str) -> List[str]:
        """Return sorted unique usernames currently connected to channel."""
        with self._lock:
            return self._get_presence_locked(channel)

    def subscriber_count(self, channel: Optional[str] = None) -> int:
        """Return active subscriber count for a channel, or across all channels."""
        with self._lock:
            if channel is not None:
                return len(self._subscribers.get(channel, ()))
            return sum(len(subs) for subs in self._subscribers.values())

    def subscribe(self, channel: str, username: Optional[str] = None) -> Subscription:
        """Register a subscriber on channel and emit initial/updated presence."""
        clean_user = username.strip() if isinstance(username, str) and username.strip() else None
        sub = Subscription(
            channel=channel,
            username=clean_user,
            queue=queue.Queue(maxsize=self._max_queue_size),
        )
        with self._lock:
            channel_subs = self._subscribers.setdefault(channel, set())
            channel_subs.add(sub)
            users = self._get_presence_locked(channel)
            others = [s for s in channel_subs if s is not sub] if clean_user else []

        presence_frame = format_sse('presence', {'users': users})
        self._enqueue_nowait(sub, presence_frame)
        for other in others:
            self._enqueue_nowait(other, presence_frame)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        """Remove a subscriber and broadcast updated presence if it had a username."""
        with self._lock:
            channel_subs = self._subscribers.get(sub.channel)
            if not channel_subs:
                return
            channel_subs.discard(sub)
            if not channel_subs:
                del self._subscribers[sub.channel]
                return
            if not sub.username:
                return
            users = self._get_presence_locked(sub.channel)
            remaining = list(channel_subs)

        presence_frame = format_sse('presence', {'users': users})
        for target in remaining:
            self._enqueue_nowait(target, presence_frame)

    def publish(self, channel: str, event_name: str, payload: Any) -> int:
        """Publish an SSE event frame to all current subscribers on channel."""
        with self._lock:
            subs = list(self._subscribers.get(channel, ()))
        if not subs:
            return 0

        frame = format_sse(event_name, payload)
        for sub in subs:
            self._enqueue_nowait(sub, frame)
        return len(subs)

    def stream(
        self,
        channel: str,
        username: Optional[str] = None,
        keepalive_seconds: float = 25.0,
    ) -> Generator[str, None, None]:
        """Yield SSE frames for a subscriber with keepalive pings and cleanup."""
        sub = self.subscribe(channel, username=username)
        try:
            yield format_sse('connected', {'ok': True})
            while True:
                try:
                    yield sub.queue.get(timeout=keepalive_seconds)
                except queue.Empty:
                    yield ': ping\n\n'
        finally:
            self.unsubscribe(sub)


_broker_lock = threading.Lock()
_broker_singleton: Optional[SSEBroker] = None


def get_sse_broker() -> SSEBroker:
    """Return the process-wide SSEBroker singleton."""
    global _broker_singleton
    if _broker_singleton is None:
        with _broker_lock:
            if _broker_singleton is None:
                _broker_singleton = SSEBroker()
    return _broker_singleton
