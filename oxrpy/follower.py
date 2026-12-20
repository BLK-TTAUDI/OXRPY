"""Follow the server's logs with ``Since``/``Cursor``, getting each entry once."""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from ._base import LOG_SECTIONS, ServerData, _section_name
from .state import as_store, make_state, read_state
from .errors import (
    AuthenticationError,
    BadRequestError,
    EndpointRemovedError,
    NotFoundError,
    OxfordAPIError,
    RateLimitError,
)

if TYPE_CHECKING:
    from .client import OxfordAPI

logger = logging.getLogger("oxrpy")

#: Errors that won't fix themselves by waiting, so following stops and raises them.
PERMANENT_ERRORS = (AuthenticationError, BadRequestError, NotFoundError, EndpointRemovedError)

MAX_ERROR_DELAY = 60.0


def is_api_problem(exc: Exception) -> bool:
    """A problem with Oxford's API itself (unreachable, timing out, or a 5xx other than 503,
    which means the game server's offline), rather than with one server or its key."""
    if not isinstance(exc, OxfordAPIError) or isinstance(exc, RateLimitError):
        return False
    return exc.status is None or (exc.status >= 500 and exc.status != 503)


def error_delay(exc: OxfordAPIError, failures: int) -> float:
    """How long to wait after the ``failures``-th failure in a row."""
    if isinstance(exc, RateLimitError) and exc.retry_after:
        return max(1.0, exc.retry_after)
    return min(MAX_ERROR_DELAY, 2.0 ** failures)


class _FollowerBase:
    def __init__(
        self,
        api: Any,
        logs: Sequence[str] = ("Events",),
        *,
        sections: Sequence[str] = (),
        limit: Optional[int] = None,
        cursor: Optional[int] = None,
        save_to: Any = None,
        adaptive: bool = False,
        max_idle: float = 5.0,
        max_offline: float = 120.0,
    ) -> None:
        self.api = api
        #: Poll less often while nothing's happening (see :meth:`next_delay`).
        self.adaptive = adaptive
        self.max_idle = max(1.0, float(max_idle))
        self.max_offline = float(max_offline)
        self.quiet_polls = 0
        self.logs = [_section_name(log) for log in logs]
        unknown = [log for log in self.logs if log not in LOG_SECTIONS]
        if unknown:
            raise ValueError(f"Not log sections: {', '.join(unknown)} (choose from {', '.join(LOG_SECTIONS)})")
        self.sections = [_section_name(s) for s in sections if _section_name(s) not in self.logs]
        self.limit = limit
        self.cursor = cursor
        self.handled: Dict[str, int] = {}
        self.last: Optional[ServerData] = None
        self.failures = 0
        self.store = as_store(save_to)
        # The position last saved, so it's only written again once it has moved.
        self._saved: Optional[Tuple[int, Dict[str, int]]] = None
        #: The longest wait after an API problem (see :func:`is_api_problem`). The pool lowers it,
        #: because it watches for outages itself and holds every server back together.
        self.max_api_error_delay = MAX_ERROR_DELAY
        # Ask for just the newest entry of each log next time (set by skip_backlog()).
        self._light = False
        #: Awaited alongside the wait after an error: when it finishes, the wait is cut short.
        #: The pool uses it to wake servers as soon as an outage is spotted or is over.
        self.wake: Optional[Callable[[], Any]] = None
        #: True if the position was loaded from ``save_to``.
        self.resumed = False
        if self.store is not None and cursor is None:
            saved = read_state(self.store.load())
            if saved is not None:
                self.cursor = saved["Cursor"]
                self.handled = saved["Handled"]
                self.resumed = True
                self._saved = (self.cursor, dict(self.handled))
                logger.info("Resuming from saved position (cursor %s)", self.cursor)

    def _moved(self) -> bool:
        """Whether there's a position to save that hasn't been saved already."""
        return self.store is not None and self.cursor is not None and self._saved != (self.cursor, self.handled)

    def save(self) -> None:
        """Save the current position to ``save_to`` (done for you after each poll when you loop
        over the follower or use ``run_forever``). Call it yourself if you use :meth:`poll`.
        Nothing is written if the position hasn't moved since the last save."""
        if self.store is None or self.cursor is None or not self._moved():
            return
        try:
            self.store.save(make_state(self.cursor, self.handled))
            self._saved = (self.cursor, dict(self.handled))
        except Exception:  # noqa: BLE001 - a failed save shouldn't stop the bot
            logger.exception("Couldn't save the position to %r", self.store)

    def skip_backlog(self) -> None:
        """Make the first poll fetch only the newest entry of each log: enough to know where
        each log is up to, when what's already there won't be handled anyway. Much less to
        download, which adds up for an app starting hundreds of servers."""
        if self.cursor is None and self.logs:
            self._light = True

    def _request_args(self) -> Tuple[List[str], Dict[str, Any]]:
        limit = 1 if self._light else self.limit
        return [*self.logs, *self.sections], {"since": self.cursor, "limit": limit}

    def _process(self, data: ServerData) -> Dict[str, List[dict]]:
        new: Dict[str, List[dict]] = {}
        # When one log has more new entries than fit, Cursor stops at the last one sent. Entries
        # past it in other logs come again with the next poll, so leave them until then: handling
        # them now would put them ahead of older entries still to come.
        stop = data.get("Cursor") if self.cursor is not None else None
        if stop is not None and self.cursor is not None and stop <= self.cursor:
            stop = None
        for log in self.logs:
            entries = data.get(log) or []
            fresh = []
            for entry in reversed(entries):  # the API sends newest first
                seq = entry.get("Seq")
                if seq is not None and seq <= self.handled.get(log, -1):
                    continue
                if seq is not None and stop is not None and seq > stop:
                    continue
                if seq is not None:
                    self.handled[log] = seq
                fresh.append(entry)
            new[log] = fresh
        if data.get("Cursor") is not None:
            self.cursor = data["Cursor"]
        self.last = data
        self.failures = 0
        self._light = False
        self.quiet_polls = 0 if any(new.values()) else self.quiet_polls + 1
        return new

    def _after_error(self, exc: OxfordAPIError, retry: bool) -> float:
        if not retry or isinstance(exc, PERMANENT_ERRORS):
            raise exc
        self.failures += 1
        delay = error_delay(exc, self.failures)
        if is_api_problem(exc):
            delay = min(delay, self.max_api_error_delay)
        logger.warning("Polling failed (%s); trying again in %.0fs", exc, delay)
        return delay

    def next_delay(self, data: Optional[ServerData] = None, *, offline_delay: float = 30) -> float:
        """Seconds to wait before the next poll: just after ``NextHeartbeat``, or ``offline_delay``
        while the server's offline.

        With ``adaptive=True``, quiet servers are polled less often: each poll that brings no
        new log entries stretches the wait (1.5x, up to ``max_idle`` seconds), and an empty
        server goes straight to ``max_idle``. The first new entry brings it back to every
        heartbeat. Live sections (``api.latest``) can then be up to ``max_idle`` seconds old.

        A server that stays offline is checked less often too: every ``offline_delay`` at first,
        then at a tenth of the time it's been offline, up to ``max_offline`` seconds.
        """
        data = data if data is not None else self.last
        next_beat = data.get("NextHeartbeat") if data else None
        if not next_beat:
            if not self.adaptive or not data or data.get("Online"):
                return offline_delay
            last_beat = data.get("LastHeartbeat")  # None: it has never been online
            stretched = (time.time() - last_beat) / 10 if last_beat else self.max_offline
            return max(offline_delay, min(self.max_offline, stretched))
        delay = max(1.0, next_beat - time.time() + 0.5)
        if self.adaptive:
            server = data.get("Server") if data else None
            players = server.get("CurrentPlayers") if isinstance(server, dict) else None
            if players == 0:
                return max(delay, self.max_idle)
            if self.quiet_polls:
                delay = max(delay, min(self.max_idle, 1.5 ** self.quiet_polls))
        return delay


class LogFollower(_FollowerBase):
    """Polls ``GET /v1/server`` with ``Since`` and hands back only entries you haven't seen.

    Handles the API's cursor rules for you: entries are returned oldest first, entries you've
    already handled (by ``Seq``, per log) are skipped, and the request is timed for just after
    the server's next heartbeat (slowly while it's offline).

    Looping over it keeps going through network problems, rate limits and API errors, waiting
    a little longer after each failure in a row (up to a minute). It only stops for errors that
    waiting won't fix, like a wrong key, and raises those.

    An entry that changes (a mod call resolved, a command result arriving, a shot gaining its
    hit) comes again with a higher ``Seq`` and the same ``Id``: replace what you have by ``Id``.

    Example::

        for data, new in api.follow("Events", "KillLogs", sections=["Players"]):
            for event in new["Events"]:
                print(event["Type"], event)

    Args:
        api: The client.
        logs: Log sections to follow (``Events``, ``KillLogs``, ``ModCalls``, ``Shots``…).
        sections: Other sections to fetch on every poll (e.g. ``Players``).
        limit: Most entries per log per request (API default 100, max 500).
        cursor: Resume from a ``Cursor`` you saved. ``None`` starts with the newest ``limit``
            entries of each log.
        save_to: A file path, or an object with ``load()``/``save(state)``, to remember the
            position across restarts. See :mod:`oxrpy.state`.
    """

    api: "OxfordAPI"

    def poll(self) -> Tuple[ServerData, Dict[str, List[dict]]]:
        """Make one request. Returns ``(data, new)`` where ``new[log]`` lists unseen entries,
        oldest first. Errors are raised, not retried."""
        names, kwargs = self._request_args()
        data = self.api.get_server_data(*names, **kwargs)
        assert data is not None
        return data, self._process(data)

    def iter(
        self,
        *,
        retry: bool = True,
        stop: Optional[threading.Event] = None,
        on_error: Optional[Callable[[OxfordAPIError], Any]] = None,
    ) -> Iterator[Tuple[ServerData, Dict[str, List[dict]]]]:
        """Poll until ``stop`` is set (or forever). With ``retry=False`` the first error is raised."""

        def wait(seconds: float) -> None:
            if stop is not None:
                stop.wait(seconds)
            else:
                time.sleep(seconds)

        while stop is None or not stop.is_set():
            try:
                data, new = self.poll()
            except OxfordAPIError as exc:
                delay = self._after_error(exc, retry)
                if on_error is not None:
                    on_error(exc)
                wait(delay)
                continue
            yield data, new
            self.save()  # only once the caller has dealt with this poll
            wait(self.next_delay(data))

    def __iter__(self) -> Iterator[Tuple[ServerData, Dict[str, List[dict]]]]:
        return self.iter()
