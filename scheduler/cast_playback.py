"""Observe one receiver media session from LOAD through its terminal state."""

from threading import Condition
import time

POLL_SECONDS = 2
START_SECONDS = 15
STALL_SECONDS = 25
MAX_PLAYBACK_SECONDS = 900
FINISH_TOLERANCE_SECONDS = 5


class CastStartError(Exception):
    def __init__(self, reason, *, retryable=False):
        super().__init__(reason)
        self.retryable = retryable


class CastPlayback:
    def __init__(self, controller, content_id):
        self.controller = controller
        self.content_id = content_id
        self.condition = Condition()
        self.session_id = None
        self.started_at = None
        self.last_progress = None
        self.position = 0.0
        self.duration = None
        self.finished = False
        self.error = None
        self.retryable = False
        self.closed = False
        controller.register_status_listener(self)

    def new_media_status(self, status):
        with self.condition:
            if self.closed or self.finished or self.error:
                return
            if status.content_id != self.content_id or status.media_session_id is None:
                if self.session_id is not None:
                    self.error = "cast_disconnected" if status.media_session_id is None else "cast_interrupted"
                    self.condition.notify_all()
                return
            if self.session_id is not None and self.session_id != status.media_session_id:
                self.error = "cast_interrupted"
                self.condition.notify_all()
                return
            # The default receiver can acknowledge LOAD with IDLE before buffering starts.
            if self.started_at is None and status.player_state == "IDLE" and status.idle_reason is None:
                return

            self.session_id = status.media_session_id
            now = time.monotonic()
            position = status.current_time or 0
            if status.duration and status.duration > 0:
                self.duration = status.duration
            if status.player_state == "PLAYING" and position > self.position:
                if self.started_at is None:
                    self.started_at = now
                self.last_progress = now
                self.position = position
            if status.player_state == "IDLE":
                if status.idle_reason == "FINISHED":
                    furthest = max(position, self.position)
                    if furthest <= 0 or (
                        self.duration is not None and furthest < self.duration - FINISH_TOLERANCE_SECONDS
                    ):
                        self.error = "cast_finished_early"
                    else:
                        self.finished = True
                else:
                    self.error = {
                        "CANCELLED": "cast_cancelled",
                        "INTERRUPTED": "cast_interrupted",
                        "ERROR": "cast_media_error",
                    }.get(status.idle_reason, "cast_stopped")
                self.position = max(self.position, position)
            self.condition.notify_all()

    def load_media_failed(self, _queue_item_id, _error_code):
        """The correlated LOAD response handles errors for this session."""

    def load_response(self, _sent, response):
        reason = (response or {}).get("type")
        if reason not in {"LOAD_FAILED", "LOAD_CANCELLED", "INVALID_REQUEST", "INVALID_PLAYER_STATE"}:
            return
        with self.condition:
            if not self.closed and not self.finished and not self.error:
                self.error = "cast_" + reason.lower()
                self.retryable = reason == "LOAD_FAILED" and self.session_id is None
                self.condition.notify_all()

    def _wait(self, deadline, *, starting):
        next_poll = time.monotonic() + POLL_SECONDS
        while True:
            with self.condition:
                if self.error or self.finished or (starting and self.started_at is not None):
                    return
                now = time.monotonic()
                cutoff = deadline
                if not starting:
                    cutoff = min(deadline, self.last_progress + STALL_SECONDS)
                if now >= cutoff:
                    self.error = (
                        "cast_start_timeout" if starting else
                        "cast_completion_timeout" if now >= deadline else "cast_stalled"
                    )
                    return
                if now < next_poll:
                    self.condition.wait(min(cutoff, next_poll) - now)
                    continue
                next_poll = now + POLL_SECONDS
            # Asking an inactive controller for status can relaunch its receiver.
            if self.controller.is_active:
                self.controller.update_status()

    def wait_for_start(self):
        self._wait(time.monotonic() + START_SECONDS, starting=True)
        if self.error:
            raise CastStartError(self.error, retryable=self.retryable)

    def wait_for_finish(self):
        self._wait(time.monotonic() + MAX_PLAYBACK_SECONDS, starting=False)
        return self.error

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
