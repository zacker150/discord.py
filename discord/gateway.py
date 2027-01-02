"""
The MIT License (MIT)

Copyright (c) 2015-present Rapptz

Permission is hereby granted, free of charge, to any person obtaining a
copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

import asyncio
from bisect import insort
from collections import deque
import concurrent.futures
from contextvars import ContextVar
import itertools
import logging
import struct
import sys
import time
import threading
import traceback

from typing import (
    Any,
    Callable,
    Coroutine,
    Deque,
    Dict,
    Iterator,
    List,
    TYPE_CHECKING,
    Literal,
    NamedTuple,
    Optional,
    Set,
    TypeVar,
    Tuple,
    Type,
    Union,
)

import aiohttp
import yarl

from . import utils
from .activity import BaseActivity
from .backoff import LOGIN_INTERVAL, ExponentialBackoff
from .enums import SpeakingState
from .errors import ConnectionClosed, GatewayNotFound, HTTPException

try:
    import davey  # type: ignore
except ImportError:
    pass

_log = logging.getLogger(__name__)

__all__ = (
    'DiscordWebSocket',
    'KeepAliveHandler',
    'VoiceKeepAliveHandler',
    'DiscordVoiceWebSocket',
    'ReconnectWebSocket',
)

# asyncio.wait_for isn't safe to cancel before Python 3.12. It runs the coroutine in another task, which goes on
# for a moment, and it can lose the cancellation.
try:
    from asyncio import timeout as time_limit  # type: ignore
except ImportError:
    from async_timeout import timeout as time_limit  # type: ignore  # Python 3.10, where aiohttp needs it too

# A task can set this to hear when the rate limiter has let its message go. From then on Discord may have it,
# although the send itself can take longer. It can return another message to send instead.
before_write: ContextVar[Optional[Callable[[], Optional[str]]]] = ContextVar('before_write', default=None)

# One for each call of change_presence(), so that the last call wins on every shard
presence_numbers: Iterator[int] = itertools.count(1)

# What reserve_send() gave to a task. Its next message goes out at once.
reserved_send: ContextVar[Optional[ReservedSend]] = ContextVar('reserved_send', default=None)

if TYPE_CHECKING:
    from typing_extensions import Self

    from .client import Client
    from .enums import Status
    from .state import ConnectionState
    from .voice_state import VoiceConnectionState


class ReconnectWebSocket(Exception):
    """Signals to safely reconnect the websocket."""

    def __init__(self, shard_id: Optional[int], *, resume: bool = True, lost: Optional[ConnectionClosed] = None) -> None:
        self.shard_id: Optional[int] = shard_id
        self.resume: bool = resume
        # Set if the connection was lost, and None if Discord asked for a reconnect
        self.lost: Optional[ConnectionClosed] = lost
        self.op: str = 'RESUME' if resume else 'IDENTIFY'


# What an attempt to connect can end with if nothing is wrong with the code
CONNECTION_ERRORS: Tuple[Type[Exception], ...] = (
    ReconnectWebSocket,
    ConnectionClosed,
    GatewayNotFound,
    HTTPException,
    OSError,
    aiohttp.ClientError,
    asyncio.TimeoutError,
)


class WebSocketClosure(Exception):
    """An exception to make up for the fact that aiohttp doesn't signal closure."""

    pass


class EventListener(NamedTuple):
    predicate: Callable[[Dict[str, Any]], bool]
    event: str
    result: Optional[Callable[[Dict[str, Any]], Any]]


class GatewayRatelimiter:
    def __init__(self, count: int = 110, per: float = 60.0) -> None:
        # The default is 110 to give room for at least 10 heartbeats per minute
        self.max: int = count
        self.per: float = per
        # When the last messages went out, oldest first. Not the start of a window and a number: a full window can end right
        # before the next one begins, and then twice as many go out at once.
        self.sent: Deque[float] = deque(maxlen=count)
        self.background: Deque[float] = deque(maxlen=(count + 1) // 2)  # The same for those that waited for room
        self.lock: asyncio.Lock = asyncio.Lock()
        self.shard_id: Optional[int] = None

    def is_ratelimited(self) -> bool:
        return self.get_delay() > 0

    def get_delay(self) -> float:
        return self._get_delay(self.sent, self.max, self.per)

    def _get_delay(self, sent: Deque[float], count: int, per: float) -> float:
        if len(sent) < count:
            return 0.0
        # The wall clock can be set, which would make this wait for hours
        return max(0.0, sent[0] + per - time.monotonic())

    async def block(self) -> None:
        async with self.lock:
            delay = self.get_delay()
            if delay:
                _log.warning('WebSocket in shard ID %s is ratelimited, waiting %.2f seconds', self.shard_id, delay)
            while delay:
                # This can end a little too early
                await asyncio.sleep(delay)
                delay = self.get_delay()
            self.sent.append(time.monotonic())

    async def wait_for_room(self) -> None:
        """Lets other messages go first. Something that sends a lot and isn't urgent calls this before each message.

        Such messages are at most half of what may go out in 60 seconds, and only what the others leave free. But they wait
        for 60 seconds at most, because a client that always sends as much as it may never leaves anything free.
        """
        end = time.monotonic() + self.per
        while delay := self._get_delay(self.background, (self.max + 1) // 2, self.per):
            await asyncio.sleep(delay)

        # A place counts as free once nobody has taken it for a second. A client that sends all the time does so right after
        # the 60 seconds.
        while (delay := self._get_delay(self.sent, self.max, self.per + 1.0)) and (left := end - time.monotonic()) > 0:
            await asyncio.sleep(min(delay, left))

    def count_background(self) -> None:
        """Call this when a message that has waited for room goes out. It may have waited for its turn after that."""
        self.background.append(time.monotonic())


class ReservedSend:
    """The last message that a limiter counted as sent, but that only goes out later."""

    def __init__(self, limiter: GatewayRatelimiter) -> None:
        self.limiter: GatewayRatelimiter = limiter
        self.time: Optional[float] = limiter.sent[-1]

    def is_usable(self, limiter: GatewayRatelimiter) -> bool:
        # The limiter forgets it once enough others have gone out.
        return self.limiter is limiter and self.time in limiter.sent

    def use(self) -> None:
        # Discord counts it from when it goes out
        self.limiter.sent.remove(self.time)  # type: ignore
        self.limiter.sent.append(time.monotonic())
        self.time = None  # Another task may have a copy of the context


class Presence(NamedTuple):
    """What guild.me shows."""

    activities: Tuple[Any, ...]
    status: str

    @classmethod
    def given(cls, activity: Optional[BaseActivity], status: Union[Status, str, None]) -> Self:
        return cls(() if activity is None else (activity,), str(status or 'online'))


class PresenceChange:
    __slots__ = ('number', 'data', 'presence', 'result')

    def __init__(self, number: int, data: str, presence: Presence) -> None:
        self.number: int = number
        self.data: str = data
        self.presence: Presence = presence
        # The number of the connection on which it was sent, or None once a later one was sent in its place
        self.result: asyncio.Future[Optional[int]] = asyncio.get_running_loop().create_future()

    def __lt__(self, other: PresenceChange) -> bool:
        return self.number < other.number

    async def wait(self) -> Optional[int]:
        # If this is cancelled, others can still wait for the result
        await asyncio.wait([self.result])
        return self.result.result()


class PresenceRatelimiter:
    """Discord takes 5 changes of the presence in 20 seconds from each session, and ignores more without a word.

    A change waits until there is room, also in the limit on all messages. Only the last one that waits is sent, and the ones
    before it are over when that is done. If it is cancelled, the one before it is the last one again.

    Each connection passes this on to the next one, also to one with a new session. So those that wait then are not lost.
    Once nobody opens another connection, they wait only as long as there is one.
    """

    def __init__(self, ws: DiscordWebSocket, count: int = 5, per: float = 20.5) -> None:
        # Half a second more than Discord's 20, because a change can be faster on its way than the one that began them
        self.per: float = per
        # When the last changes of this session were written, oldest first. One whose send fails can have arrived, too
        self.sent: Deque[float] = deque(maxlen=count)
        # In the order in which change_presence() was called. A call for all shards can come late to some of them
        self.waiting: List[PresenceChange] = []
        # The last one that was written, and the number of the last one whose send is over
        self.last: Optional[PresenceChange] = None
        self.done: int = 0
        # The one that guild.me shows: of that change, or of the login if this session had none
        self.presence: Presence = Presence.given(None, None)
        # That of the last login, which may not have got its READY yet
        self.login: Presence = self.presence
        # The last connection that was logged in, which one that is, and whether it still is logged in
        self.ws: DiscordWebSocket = ws
        self.connection: int = 0
        self.ready: bool = True
        self.closed: bool = False
        # Nobody waits if this is set and ready is not
        self.final: bool = False
        self._timer: Optional[asyncio.TimerHandle] = None
        # Sends the last one that waits, once GatewayRatelimiter lets it
        self._sending: Optional[asyncio.Task[None]] = None
        self._tasks: Set[asyncio.Task[None]] = set()  # The event loop forgets a task that nobody else knows

    def get_delay(self) -> float:
        if len(self.sent) != self.sent.maxlen:
            return 0.0
        return max(0.0, self.sent[0] + self.per - time.monotonic())

    async def send(self, change: PresenceChange) -> bool:
        """Returns whether guild.me should show this change: no later one was sent meanwhile, and the connection is still the last one."""
        if self.closed or (self.final and not self.ready):
            # Nobody would end the wait. The socket can still be open, or a new one not logged in yet
            raise self._closed_error()

        last = self.last
        if last is not None and change < last:
            # What becomes of the later one is what becomes of this one, as for those that wait
            await last.wait()
            return False

        connection: Optional[int] = self.connection
        if self.ready and not self.waiting and not self.get_delay() and self.ws._sends_at_once():
            # Without a task, so that a call for hundreds of shards goes through them in one go
            self.sent.append(time.monotonic())
            self.last = change
            error: Optional[Exception] = None
            try:
                await self.ws.send(change.data)
            except Exception as exc:
                error = exc
                raise
            finally:
                self._end(change, connection, error)
            return self._is_latest(change, connection)

        insort(self.waiting, change)
        self._wake()
        try:
            connection = await change.wait()
        finally:
            if change in self.waiting:  # Cancelled
                self.waiting.remove(change)
                if not self.waiting:
                    self._interrupt()
        return self._is_latest(change, connection)

    def _is_latest(self, change: PresenceChange, connection: Optional[int]) -> bool:
        # A send can take long, and a later one can overtake it
        if connection != self.connection or change.number < self.done:
            return False
        # Not the last one that was written: its send can still fail
        self.done, self.presence = change.number, change.presence
        return True

    def logging_in(self, ws: DiscordWebSocket, presence: Presence) -> None:
        """Nothing else changes before READY. If that never comes, the next connection can still resume the last session."""
        self.login = presence
        if ws is self.ws:  # The first one. A change can be sent on it before its READY
            self.presence = presence

    def connected(self, ws: DiscordWebSocket, *, resumed: bool) -> None:
        if ws is not self.ws:
            self.ws = ws
            self.connection += 1
            if not resumed:
                # The guilds of the last session go, and those of this one show the presence of the login until the next change
                self.sent.clear()
                self.presence = self.login
        self.ready = True
        self._wake()

    def lost(self, ws: DiscordWebSocket) -> None:
        """Changes that wait go on waiting for the next connection, if there can be one."""
        if ws is self.ws:
            self.ready = False
            self._interrupt()
            self._wake()
            if self.final:
                self._fail()

    def finish(self) -> None:
        """Nobody opens another connection. As long as there is one, changes still wait for room, so that a cleanup can send a last one."""
        self.final = True
        if not self.ready:
            self._fail()

    def resume(self) -> None:
        """Somebody opens connections again, and passes this on to them. So changes can wait for the next one again."""
        self.final = False

    def close(self) -> None:
        """Nobody tries to connect again by themselves, so this ends the wait of everybody."""
        self.closed, self.ready = True, False
        self.connection += 1
        self._interrupt()
        self._wake()
        self._fail()

    def _fail(self) -> None:
        over, self.waiting = self.waiting, []
        for change in over:
            self._end(change, None, self._closed_error())

    def reopen(self) -> None:
        """A shard connects again. Until it is logged in, changes wait."""
        self.closed = False

    def _closed_error(self) -> ConnectionResetError:
        return aiohttp.ClientConnectionResetError('The connection was closed before the presence could be sent')

    def _interrupt(self) -> None:
        if self._sending is not None:
            self._sending.cancel()
            self._sending = None

    def _wake(self) -> None:
        # Gives the turn to the last one that waits, now or as soon as there is room
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self.ready or self._sending is not None or not self.waiting:
            return
        delay = self.get_delay()
        if delay:
            # This can end a little too early, and then it starts again
            self._timer = asyncio.get_running_loop().call_later(delay, self._wake)
            return
        self._sending = task = asyncio.create_task(self._send(self.ws, self.connection))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, ws: DiscordWebSocket, connection: int) -> None:
        # Cancelled only before written()
        change = self.waiting[-1]
        sent = False
        over: List[PresenceChange] = []

        def written() -> None:
            nonlocal sent
            sent = True
            self.sent.append(time.monotonic())
            self.last = change
            over.extend(c for c in self.waiting if c < change)
            self.waiting = [c for c in self.waiting if change < c]
            self._sending = None
            self._wake()

        def write() -> Optional[str]:
            nonlocal change
            if sent:  # Somebody has replaced send() by one that starts a task
                return None
            # Others can have come while this waited for GatewayRatelimiter
            change = self.waiting[-1]
            written()
            return change.data

        error: Optional[Exception] = None
        before_write.set(write)
        try:
            await ws.send(change.data)
        except Exception as exc:
            error = exc
        if not sent:  # Somebody has replaced send()
            written()
        # The last one first, so that it is also the first one at the next shard
        self._end(change, connection, error)
        for other in reversed(over):
            self._end(other, None, error)

    def _end(self, change: PresenceChange, connection: Optional[int], error: Optional[Exception]) -> None:
        if error is None:
            change.result.set_result(connection)
        else:
            change.result.set_exception(error)
            change.result.exception()  # No complaint if its task is cancelled right now


class GatewayBackoff(ExponentialBackoff[Literal[False]]):
    """The pauses between connections to the gateway. They start over once a connection has worked.

    A connection that needed a login has to hold for LOGIN_INTERVAL for that. So one that is accepted and dropped in a loop
    can't use up what Discord allows in a day.
    """

    def __init__(self) -> None:
        super().__init__()
        self._dropped: bool = False

    def lost(self, ws: Optional[DiscordWebSocket]) -> Optional[float]:
        """Count a connection that has ended. Returns how long to wait if it is the second in a row that hasn't worked.

        This is only for connections that had logged in. An attempt that fails before that always needs a pause.
        """
        if ws is None or not ws._logged_in or ws._login_time is None:
            return None

        uptime = time.monotonic() - ws._login_time
        if uptime >= LOGIN_INTERVAL if ws._identified else self._has_worked(uptime):
            self._reset()
            self._dropped = False
            return None

        dropped, self._dropped = self._dropped, True
        return self.delay() if dropped else None


class KeepAliveHandler(threading.Thread):
    def __init__(
        self,
        *args: Any,
        ws: DiscordWebSocket,
        interval: Optional[float] = None,
        shard_id: Optional[int] = None,
        **kwargs: Any,
    ) -> None:
        daemon: bool = kwargs.pop('daemon', True)
        name: str = kwargs.pop('name', f'keep-alive-handler:shard-{shard_id}')
        super().__init__(*args, daemon=daemon, name=name, **kwargs)
        self.ws: DiscordWebSocket = ws
        self._main_thread_id: int = ws.thread_id
        self.interval: Optional[float] = interval
        self.shard_id: Optional[int] = shard_id
        self.msg: str = 'Keeping shard ID %s websocket alive with sequence %s.'
        self.block_msg: str = 'Shard ID %s heartbeat blocked for more than %s seconds.'
        self.behind_msg: str = "Can't keep up, shard ID %s websocket is %.1fs behind."
        self._stop_ev: threading.Event = threading.Event()
        self._last_ack: float = time.perf_counter()
        self._last_send: float = time.perf_counter()
        self._last_recv: float = time.perf_counter()
        self.latency: float = float('inf')
        self.heartbeat_timeout: float = ws._max_heartbeat_timeout

    def run(self) -> None:
        while not self._stop_ev.wait(self.interval):
            if self._last_recv + self.heartbeat_timeout < time.perf_counter():
                _log.warning('Shard ID %s has stopped responding to the gateway. Closing and restarting.', self.shard_id)
                coro = self.ws.close(4000)
                f = asyncio.run_coroutine_threadsafe(coro, loop=self.ws.loop)

                try:
                    while True:
                        try:
                            f.result(10)
                            break
                        except concurrent.futures.TimeoutError:
                            if f.done() or self.ws.loop.is_closed():
                                break
                except Exception:
                    _log.exception('An error occurred while stopping the gateway. Ignoring.')
                except BaseException as exc:
                    _log.debug('A BaseException was raised while stopping the gateway', exc_info=exc)
                finally:
                    self.stop()
                return

            data = self.get_payload()
            _log.debug(self.msg, self.shard_id, data['d'])
            f = asyncio.run_coroutine_threadsafe(self._send_heartbeat(data), loop=self.ws.loop)
            try:
                # block until sending is complete
                total = 0
                while True:
                    try:
                        f.result(10)
                        break
                    except concurrent.futures.TimeoutError:
                        if self.ws.loop.is_closed():
                            return
                        total += 10
                        try:
                            frame = sys._current_frames()[self._main_thread_id]
                        except KeyError:
                            msg = self.block_msg
                        else:
                            stack = ''.join(traceback.format_stack(frame))
                            msg = f'{self.block_msg}\nLoop thread traceback (most recent call last):\n{stack}'
                        _log.warning(msg, self.shard_id, total)

            except Exception:
                self.stop()

    def get_payload(self) -> Dict[str, Any]:
        return {
            'op': self.ws.HEARTBEAT,
            'd': self.ws.sequence,
        }

    def stop(self) -> None:
        self._stop_ev.set()

    def tick(self) -> None:
        self._last_recv = time.perf_counter()

    def beat(self) -> Dict[str, Any]:
        self._last_send = time.perf_counter()
        return self.get_payload()

    async def _send_heartbeat(self, data: Any) -> None:
        self._last_send = time.perf_counter()
        await self.ws.send_heartbeat(data)

    def ack(self) -> None:
        ack_time = time.perf_counter()
        self._last_ack = ack_time
        self.latency = ack_time - self._last_send
        if self.latency > 10:
            _log.warning(self.behind_msg, self.shard_id, self.latency)


class VoiceKeepAliveHandler(KeepAliveHandler):
    if TYPE_CHECKING:
        ws: DiscordVoiceWebSocket

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        name: str = kwargs.pop('name', f'voice-keep-alive-handler:{id(self):#x}')
        super().__init__(*args, name=name, **kwargs)
        self.recent_ack_latencies: Deque[float] = deque(maxlen=20)
        self.msg: str = 'Keeping shard ID %s voice websocket alive with timestamp %s.'
        self.block_msg: str = 'Shard ID %s voice heartbeat blocked for more than %s seconds'
        self.behind_msg: str = 'High socket latency, shard ID %s heartbeat is %.1fs behind'

    def get_payload(self) -> Dict[str, Any]:
        return {
            'op': self.ws.HEARTBEAT,
            'd': {
                't': int(time.time() * 1000),
                'seq_ack': self.ws.seq_ack,
            },
        }

    def ack(self) -> None:
        ack_time = time.perf_counter()
        self._last_ack = ack_time
        self._last_recv = ack_time
        self.latency: float = ack_time - self._last_send
        self.recent_ack_latencies.append(self.latency)


class DiscordClientWebSocketResponse(aiohttp.ClientWebSocketResponse):
    # The first code asked for. Whoever sends the close frame uses it
    _requested_code: Optional[int] = None

    async def close(self, *, code: int = 4000, message: bytes = b'') -> bool:
        if self._requested_code is None:
            self._requested_code = code
        return await super().close(code=self._requested_code, message=message)


DWS = TypeVar('DWS', bound='DiscordWebSocket')


class DiscordWebSocket:
    """Implements a WebSocket for Discord's gateway v10.

    Attributes
    -----------
    DISPATCH
        Receive only. Denotes an event to be sent to Discord, such as READY.
    HEARTBEAT
        When received tells Discord to keep the connection alive.
        When sent asks if your connection is currently alive.
    IDENTIFY
        Send only. Starts a new session.
    PRESENCE
        Send only. Updates your presence.
    VOICE_STATE
        Send only. Starts a new connection to a voice guild.
    VOICE_PING
        Send only. Checks ping time to a voice guild, do not use.
    RESUME
        Send only. Resumes an existing connection.
    RECONNECT
        Receive only. Tells the client to reconnect to a new gateway.
    REQUEST_MEMBERS
        Send only. Asks for the full member list of a guild.
    INVALIDATE_SESSION
        Receive only. Tells the client to optionally invalidate the session
        and IDENTIFY again.
    HELLO
        Receive only. Tells the client the heartbeat interval.
    HEARTBEAT_ACK
        Receive only. Confirms receiving of a heartbeat. Not having it implies
        a connection issue.
    GUILD_SYNC
        Send only. Requests a guild sync.
    gateway
        The gateway to resume the session at. Without a session, the gateway we are currently connected to.
    token
        The authentication token for discord.
    """

    if TYPE_CHECKING:
        token: Optional[str]
        _connection: ConnectionState
        _discord_parsers: Dict[str, Callable[..., Any]]
        call_hooks: Callable[..., Any]
        _initial_identify: bool
        shard_id: Optional[int]
        shard_count: Optional[int]
        gateway: yarl.URL
        _max_heartbeat_timeout: float

    # fmt: off
    DEFAULT_GATEWAY    = yarl.URL('wss://gateway.discord.gg/')
    DISPATCH                    = 0
    HEARTBEAT                   = 1
    IDENTIFY                    = 2
    PRESENCE                    = 3
    VOICE_STATE                 = 4
    VOICE_PING                  = 5
    RESUME                      = 6
    RECONNECT                   = 7
    REQUEST_MEMBERS             = 8
    INVALIDATE_SESSION          = 9
    HELLO                       = 10
    HEARTBEAT_ACK               = 11
    GUILD_SYNC                  = 12
    # fmt: on

    def __init__(self, socket: aiohttp.ClientWebSocketResponse, *, loop: asyncio.AbstractEventLoop) -> None:
        self.socket: aiohttp.ClientWebSocketResponse = socket
        self.loop: asyncio.AbstractEventLoop = loop

        # an empty dispatcher to prevent crashes
        self._dispatch: Callable[..., Any] = lambda *args: None
        # generic event listeners
        self._dispatch_listeners: Dict[asyncio.Future[Any], EventListener] = {}
        # the keep alive
        self._keep_alive: Optional[KeepAliveHandler] = None
        self.thread_id: int = threading.get_ident()

        # ws related stuff
        self.session_id: Optional[str] = None
        self.sequence: Optional[int] = None
        self._decompressor: utils._DecompressionContext = utils._ActiveDecompressionContext()
        self._close_code: Optional[int] = None
        # Whether READY or RESUMED was received
        self._logged_in: bool = False
        # For GatewayBackoff, which counts each connection once
        self._login_time: Optional[float] = None
        self._identified: bool = False
        self._rate_limiter: GatewayRatelimiter = GatewayRatelimiter()
        self._presence_limiter: PresenceRatelimiter = PresenceRatelimiter(self)
        # Whether the connection was closed or lost
        self._over: bool = False

    @property
    def open(self) -> bool:
        return not self.socket.closed

    def is_ratelimited(self) -> bool:
        return self._rate_limiter.is_ratelimited()

    def debug_log_receive(self, data: Dict[str, Any], /) -> None:
        self._dispatch('socket_raw_receive', data)

    def log_receive(self, _: Dict[str, Any], /) -> None:
        pass

    def debug_log_send(self, data: Dict[str, Any], /) -> None:
        self._dispatch('socket_raw_send', utils._to_json(data))

    def log_send(self, _: Dict[str, Any], /) -> None:
        pass

    @classmethod
    async def from_client(
        cls,
        client: Client,
        *,
        initial: bool = False,
        gateway: Optional[yarl.URL] = None,
        resume_url: Optional[yarl.URL] = None,
        shard_id: Optional[int] = None,
        session: Optional[str] = None,
        sequence: Optional[int] = None,
        resume: bool = False,
        encoding: str = 'json',
        compress: bool = True,
        presences: Optional[PresenceRatelimiter] = None,
    ) -> Self:
        """Creates a main websocket for Discord from a :class:`Client`.

        This is for internal use only.
        """
        # Circular import
        from .http import INTERNAL_API_VERSION

        gateway = gateway or cls.DEFAULT_GATEWAY

        query = {'v': INTERNAL_API_VERSION, 'encoding': encoding}
        if compress:
            query['compress'] = utils._ActiveDecompressionContext.COMPRESSION_TYPE

        try:
            socket = await client.http.ws_connect(str(gateway.with_query(query)))
        except aiohttp.WSServerHandshakeError as e:
            # If the server errors out while connecting while under a non-default URL
            # due to resume_gateway_url, then fallback to the older default
            # See #10511
            if e.status >= 500 and gateway != cls.DEFAULT_GATEWAY:
                socket = await client.http.ws_connect(str(cls.DEFAULT_GATEWAY.with_query(query)))
                gateway = cls.DEFAULT_GATEWAY
                resume = False
            else:
                raise e

        ws = cls(socket, loop=client.loop)

        # dynamically add attributes needed
        ws.token = client.http.token
        ws._connection = client._connection
        ws._discord_parsers = client._connection.parsers
        ws._dispatch = client.dispatch
        # Only READY names the resume URL of a session. A RESUME that goes elsewhere must not lose it
        ws.gateway = resume_url or gateway
        ws.call_hooks = client._connection.call_hooks
        ws._initial_identify = initial
        ws.shard_id = shard_id
        ws._rate_limiter.shard_id = shard_id
        ws.shard_count = client._connection.shard_count
        ws.session_id = session
        ws.sequence = sequence
        ws._max_heartbeat_timeout = client._connection.heartbeat_timeout
        if presences is not None:
            ws._presence_limiter = presences

        if client._enable_debug_events:
            ws.send = ws.debug_send
            ws.log_receive = ws.debug_log_receive
            ws.log_send = ws.debug_log_send

        client._connection._update_references(ws)

        _log.debug('Created websocket connected to %s', gateway)

        try:
            # poll event for OP Hello
            await ws.poll_event()

            if not resume:
                await ws.identify()
            else:
                await ws.resume()
        except BaseException:
            await ws.abandon()
            raise
        return ws

    async def abandon(self) -> None:
        """Close a connection that nobody reads, such as one that nobody gets to see. Otherwise use close()."""
        # Say goodbye, but don't wait for the answer: this may be a cancellation
        closing = asyncio.create_task(self.close())
        try:
            await asyncio.sleep(0)
        finally:
            closing.cancel()

    def wait_for(
        self,
        event: str,
        predicate: Callable[[Dict[str, Any]], bool],
        result: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> asyncio.Future[Any]:
        """Waits for a DISPATCH'd event that meets the predicate.

        Parameters
        -----------
        event: :class:`str`
            The event name in all upper case to wait for.
        predicate
            A function that takes a data parameter to check for event
            properties. The data parameter is the 'd' key in the JSON message.
        result
            A function that takes the same data parameter and executes to send
            the result to the future. If ``None``, returns the data.

        Returns
        --------
        asyncio.Future
            A future to wait for.
        """

        future = self.loop.create_future()
        self._dispatch_listeners[future] = EventListener(event=event, predicate=predicate, result=result)
        future.add_done_callback(self._dispatch_listeners.pop)
        return future

    async def identify(self) -> None:
        """Sends the IDENTIFY packet."""
        payload = {
            'op': self.IDENTIFY,
            'd': {
                'token': self.token,
                'properties': {
                    'os': sys.platform,
                    'browser': 'discord.py',
                    'device': 'discord.py',
                },
                'compress': True,
                'large_threshold': 250,
            },
        }

        if self.shard_id is not None and self.shard_count is not None:
            payload['d']['shard'] = [self.shard_id, self.shard_count]

        state = self._connection
        if state._activity is not None or state._status is not None:
            payload['d']['presence'] = {
                'status': state._status,
                'game': state._activity,
                'since': 0,
                'afk': False,
            }

        if state._intents is not None:
            payload['d']['intents'] = state._intents.value

        presence = Presence.given(state._given_activity, state._given_status)

        await self.call_hooks('before_identify', self.shard_id, initial=self._initial_identify)
        self._identified = True
        self._presence_limiter.logging_in(self, presence)
        await self.send_as_json(payload)
        _log.debug('Shard ID %s has sent the IDENTIFY payload.', self.shard_id)

    async def resume(self) -> None:
        """Sends the RESUME packet."""
        payload = {
            'op': self.RESUME,
            'd': {
                'seq': self.sequence,
                'session_id': self.session_id,
                'token': self.token,
            },
        }

        await self.send_as_json(payload)
        _log.debug('Shard ID %s has sent the RESUME payload.', self.shard_id)

    async def received_message(self, msg: Any, /) -> None:
        if type(msg) is bytes:
            msg = self._decompressor.decompress(msg)

            # Received a partial gateway message
            if msg is None:
                return

        self.log_receive(msg)
        msg = utils._from_json(msg)

        _log.debug('For Shard ID %s: WebSocket Event: %s', self.shard_id, msg)
        event = msg.get('t')
        if event:
            self._dispatch('socket_event_type', event)

        op = msg.get('op')
        data = msg.get('d')
        seq = msg.get('s')
        if seq is not None:
            self.sequence = seq

        if self._keep_alive:
            self._keep_alive.tick()

        if op != self.DISPATCH:
            if op == self.RECONNECT:
                # "reconnect" can only be handled by the Client
                # so we terminate our connection and raise an
                # internal exception signalling to reconnect.
                _log.debug('Received RECONNECT opcode.')
                await self.close()
                raise ReconnectWebSocket(self.shard_id)

            if op == self.HEARTBEAT_ACK:
                if self._keep_alive:
                    self._keep_alive.ack()
                return

            if op == self.HEARTBEAT:
                if self._keep_alive:
                    beat = self._keep_alive.beat()
                    # This skips send(), and with it the event for debugging
                    self.log_send(beat)
                    await self.send_heartbeat(beat)
                return

            if op == self.HELLO:
                interval = data['heartbeat_interval'] / 1000.0
                self._keep_alive = KeepAliveHandler(ws=self, interval=interval, shard_id=self.shard_id)
                # send a heartbeat immediately
                await self.send_as_json(self._keep_alive.get_payload())
                self._keep_alive.start()
                return

            if op == self.INVALIDATE_SESSION:
                if data is True:
                    await self.close()
                    raise ReconnectWebSocket(self.shard_id)

                self.sequence = None
                self.session_id = None
                self.gateway = self.DEFAULT_GATEWAY
                _log.info('Shard ID %s session has been invalidated.', self.shard_id)
                await self.close(code=1000)
                raise ReconnectWebSocket(self.shard_id, resume=False)

            _log.warning('Unknown OP code %s.', op)
            return

        if event == 'READY':
            self.sequence = msg['s']
            self.session_id = data['session_id']
            self.gateway = yarl.URL(data['resume_gateway_url'])
            self._logged_in = True
            self._login_time = time.monotonic()
            self._presence_limiter.connected(self, resumed=False)
            _log.info('Shard ID %s has connected to Gateway (Session ID: %s).', self.shard_id, self.session_id)

        elif event == 'RESUMED':
            # pass back the shard ID to the resumed handler
            data['__shard_id__'] = self.shard_id
            self._logged_in = True
            self._login_time = time.monotonic()
            self._presence_limiter.connected(self, resumed=True)
            _log.info('Shard ID %s has successfully RESUMED session %s.', self.shard_id, self.session_id)

        try:
            func = self._discord_parsers[event]
        except KeyError:
            _log.debug('Unknown event %s.', event)
        else:
            func(data)

        if self._dispatch_listeners:
            for future, entry in tuple(self._dispatch_listeners.items()):
                if entry.event != event or future.done():
                    continue

                try:
                    if not entry.predicate(data):
                        continue
                    result = data if entry.result is None else entry.result(data)
                except (Exception, asyncio.CancelledError) as exc:
                    utils._fail_wait(future, exc)
                else:
                    if not future.done():  # The functions can have ended the wait
                        future.set_result(result)

    @property
    def latency(self) -> float:
        """:class:`float`: Measures latency between a HEARTBEAT and a HEARTBEAT_ACK in seconds."""
        heartbeat = self._keep_alive
        return float('inf') if heartbeat is None else heartbeat.latency

    def _can_handle_close(self) -> bool:
        code = self._close_code or self.socket.close_code
        # If the socket is closed remotely with 1000 and it's not our own explicit close
        # then it's an improper close that should be handled and reconnected
        is_improper_close = self._close_code is None and self.socket.close_code == 1000
        return is_improper_close or code not in (1000, 4004, 4010, 4011, 4012, 4013, 4014)

    async def poll_event(self) -> None:
        """Polls for a DISPATCH event and handles the general gateway loop.

        Raises
        ------
        ConnectionClosed
            The websocket connection was terminated for unhandled reasons.
        """
        try:
            msg = await self.socket.receive(timeout=self._max_heartbeat_timeout)
            if msg.type is aiohttp.WSMsgType.TEXT:
                await self.received_message(msg.data)
            elif msg.type is aiohttp.WSMsgType.BINARY:
                await self.received_message(msg.data)
            elif msg.type is aiohttp.WSMsgType.ERROR:
                _log.debug('Received error %s', msg)
                raise WebSocketClosure
            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSE):
                _log.debug('Received %s', msg)
                raise WebSocketClosure
        except (asyncio.TimeoutError, WebSocketClosure) as e:
            self._end_presences()
            # Ensure the keep alive handler is closed
            if self._keep_alive:
                self._keep_alive.stop()
                self._keep_alive = None

            # The close code has to be read before closing the socket ourselves
            # aiohttp replaces it with 1006 if the transport is already closing
            code = self._close_code or self.socket.close_code
            can_handle_close = self._can_handle_close()

            await self.socket.close(code=4000)
            closed = ConnectionClosed(self.socket, shard_id=self.shard_id, code=code)
            if isinstance(e, asyncio.TimeoutError):
                _log.debug('Timed out receiving packet. Attempting a reconnect.')
                raise ReconnectWebSocket(self.shard_id, lost=closed) from None

            if code in (4007, 4009):
                # Discord won't resume this session (invalid sequence, or timed out), so start a new one
                self.sequence = None
                self.session_id = None
                # The next attempt reads this. With sharding also the one after it, if the next one fails
                self.gateway = self.DEFAULT_GATEWAY
                raise ReconnectWebSocket(self.shard_id, resume=False, lost=closed) from None
            if can_handle_close:
                _log.debug('Websocket closed with %s, attempting a reconnect.', code)
                raise ReconnectWebSocket(self.shard_id, lost=closed) from None
            else:
                _log.debug('Websocket closed with %s, cannot reconnect.', code)
                raise closed from None

    async def reserve_send(self) -> ReservedSend:
        """Waits in line with all other messages, before there is a message. Set ``reserved_send`` to the result.

        After such a wait it may not be right to send anything any more, or a timeout is to start only then.
        """
        await self._rate_limiter.block()
        return ReservedSend(self._rate_limiter)

    def has_reserved_send(self) -> bool:
        """Whether the next message of this task goes out at once."""
        reserved = reserved_send.get()
        return reserved is not None and reserved.is_usable(self._rate_limiter)

    def _sends_at_once(self) -> bool:
        return not self._rate_limiter.lock.locked() and not self._rate_limiter.is_ratelimited()

    async def _wait_to_send(self, data: str) -> str:
        if self.has_reserved_send():
            reserved_send.get().use()  # type: ignore
        else:
            await self._rate_limiter.block()
        callback = before_write.get()
        if callback is not None:
            before_write.set(None)  # Tasks that start from here on, like those of an event, have a copy
            data = callback() or data
        return data

    async def wait_for_room(self) -> None:
        await self._rate_limiter.wait_for_room()

    def count_background(self) -> None:
        self._rate_limiter.count_background()

    async def debug_send(self, data: str, /) -> None:
        data = await self._wait_to_send(data)
        self._dispatch('socket_raw_send', data)
        await self.socket.send_str(data)

    async def send(self, data: str, /) -> None:
        data = await self._wait_to_send(data)
        await self.socket.send_str(data)

    async def send_as_json(self, data: Any) -> None:
        try:
            await self.send(utils._to_json(data))
        except RuntimeError as exc:
            if not self._can_handle_close():
                raise ConnectionClosed(self.socket, shard_id=self.shard_id) from exc

    async def send_heartbeat(self, data: Any) -> None:
        # This bypasses the rate limit handling code since it has a higher priority
        try:
            await self.socket.send_str(utils._to_json(data))
        except RuntimeError as exc:
            if not self._can_handle_close():
                raise ConnectionClosed(self.socket, shard_id=self.shard_id) from exc

    async def change_presence(
        self,
        *,
        activity: Optional[BaseActivity] = None,
        status: Optional[str] = None,
        since: float = 0.0,
        number: Optional[int] = None,
    ) -> bool:
        """Returns whether this is still the last presence that was sent. If not, a later one is sent or was sent after it.

        The status is what guild.me shows then. Discord calls 'offline' 'invisible' here.

        The number is from ``presence_numbers``. It tells which call came first.
        """
        if number is None:
            number = next(presence_numbers)

        if activity is not None:
            if not isinstance(activity, BaseActivity):
                raise TypeError('activity must derive from BaseActivity.')
            activities = [activity.to_dict()]
        else:
            activities = []

        if status == 'idle':
            since = int(time.time() * 1000)

        payload = {
            'op': self.PRESENCE,
            'd': {
                'activities': activities,
                'afk': False,
                'since': since,
                'status': 'invisible' if status == 'offline' else status,
            },
        }

        sent = utils._to_json(payload)
        _log.debug('Sending "%s" to change status', sent)
        if self._over:
            await self.send(sent)  # Raises, unless the connection is only just closing
            return False
        return await self._presence_limiter.send(PresenceChange(number, sent, Presence.given(activity, status)))

    async def request_chunks(
        self,
        guild_id: int,
        query: Optional[str] = None,
        *,
        limit: int,
        user_ids: Optional[List[int]] = None,
        presences: bool = False,
        nonce: Optional[str] = None,
    ) -> None:
        payload = {
            'op': self.REQUEST_MEMBERS,
            'd': {
                'guild_id': guild_id,
                'presences': presences,
                'limit': limit,
            },
        }

        if nonce:
            payload['d']['nonce'] = nonce

        if user_ids:
            payload['d']['user_ids'] = user_ids

        if query is not None:
            payload['d']['query'] = query

        await self.send_as_json(payload)

    async def voice_state(
        self,
        guild_id: int,
        channel_id: Optional[int],
        self_mute: bool = False,
        self_deaf: bool = False,
    ) -> None:
        payload = {
            'op': self.VOICE_STATE,
            'd': {
                'guild_id': guild_id,
                'channel_id': channel_id,
                'self_mute': self_mute,
                'self_deaf': self_deaf,
            },
        }

        _log.debug('Updating our voice state to %s.', payload)
        await self.send_as_json(payload)

    def _end_presences(self) -> None:
        self._over = True
        self._presence_limiter.lost(self)

    async def close(self, code: int = 4000) -> None:
        self._end_presences()
        if self._keep_alive:
            self._keep_alive.stop()
            self._keep_alive = None

        self._close_code = code
        await self.socket.close(code=code)


DVWS = TypeVar('DVWS', bound='DiscordVoiceWebSocket')


class DiscordVoiceWebSocket:
    """Implements the websocket protocol for handling voice connections.

    Attributes
    -----------
    IDENTIFY
        Send only. Starts a new voice session.
    SELECT_PROTOCOL
        Send only. Tells discord what encryption mode and how to connect for voice.
    READY
        Receive only. Tells the websocket that the initial connection has completed.
    HEARTBEAT
        Send only. Keeps your websocket connection alive.
    SESSION_DESCRIPTION
        Receive only. Gives you the secret key required for voice.
    SPEAKING
        Send only. Notifies the client if you are currently speaking.
    HEARTBEAT_ACK
        Receive only. Tells you your heartbeat has been acknowledged.
    RESUME
        Sent only. Tells the client to resume its session.
    HELLO
        Receive only. Tells you that your websocket connection was acknowledged.
    RESUMED
        Sent only. Tells you that your RESUME request has succeeded.
    CLIENTS_CONNECT
        Receive only. Indicates the users that are connected to voice.
    CLIENT_CONNECT
        Indicates a user has connected to voice.
    CLIENT_DISCONNECT
        Receive only.  Indicates a user has disconnected from voice.
    MEDIA_SINK_WANTS
        Receive only. Indicates the quality the server wants each stream to be sent at.
    FLAGS
        Receive only. Indicates the voice flags of a user.
    PLATFORM
        Receive only. Indicates the platform a user is connected from.
    """

    if TYPE_CHECKING:
        thread_id: int
        _connection: VoiceConnectionState
        gateway: str
        _max_heartbeat_timeout: float

    # fmt: off
    IDENTIFY                       = 0
    SELECT_PROTOCOL                = 1
    READY                          = 2
    HEARTBEAT                      = 3
    SESSION_DESCRIPTION            = 4
    SPEAKING                       = 5
    HEARTBEAT_ACK                  = 6
    RESUME                         = 7
    HELLO                          = 8
    RESUMED                        = 9
    CLIENTS_CONNECT                = 11
    CLIENT_CONNECT                 = 12
    CLIENT_DISCONNECT              = 13
    MEDIA_SINK_WANTS               = 15
    FLAGS                          = 18
    PLATFORM                       = 20
    DAVE_PREPARE_TRANSITION        = 21
    DAVE_EXECUTE_TRANSITION        = 22
    DAVE_TRANSITION_READY          = 23
    DAVE_PREPARE_EPOCH             = 24
    MLS_EXTERNAL_SENDER            = 25
    MLS_KEY_PACKAGE                = 26
    MLS_PROPOSALS                  = 27
    MLS_COMMIT_WELCOME             = 28
    MLS_ANNOUNCE_COMMIT_TRANSITION = 29
    MLS_WELCOME                    = 30
    MLS_INVALID_COMMIT_WELCOME     = 31
    # fmt: on

    def __init__(
        self,
        socket: aiohttp.ClientWebSocketResponse,
        loop: asyncio.AbstractEventLoop,
        *,
        hook: Optional[Callable[..., Coroutine[Any, Any, Any]]] = None,
        binary_hook: Optional[Callable[..., Coroutine[Any, Any, Any]]] = None,
    ) -> None:
        self.ws: aiohttp.ClientWebSocketResponse = socket
        self.loop: asyncio.AbstractEventLoop = loop
        self._keep_alive: Optional[VoiceKeepAliveHandler] = None
        self._close_code: Optional[int] = None
        self.secret_key: Optional[List[int]] = None
        # defaulting to -1
        self.seq_ack: int = -1
        # Duration of process_commit/process_welcome for the current binary frame,
        # in milliseconds; available to the post-processing binary hook.
        self.dave_mls_processing_ms: Optional[float] = None
        if hook:
            self._hook = hook  # type: ignore
        if binary_hook:
            self._binary_hook = binary_hook  # type: ignore

    async def _hook(self, *args: Any) -> None:
        pass

    async def _binary_hook(self, *args: Any) -> None:
        pass

    async def send_as_json(self, data: Any) -> None:
        _log.debug('Sending voice websocket frame: %s.', data)
        await self.ws.send_str(utils._to_json(data))

    async def send_binary(self, opcode: int, data: bytes) -> None:
        _log.debug('Sending voice websocket binary frame: opcode=%s size=%d', opcode, len(data))
        await self.ws.send_bytes(bytes([opcode]) + data)

    send_heartbeat = send_as_json

    async def resume(self) -> None:
        state = self._connection
        payload = {
            'op': self.RESUME,
            'd': {
                'token': state.token,
                'server_id': str(state.server_id),
                'session_id': state.session_id,
                'seq_ack': self.seq_ack,
            },
        }
        await self.send_as_json(payload)

    async def identify(self) -> None:
        state = self._connection
        payload = {
            'op': self.IDENTIFY,
            'd': {
                'server_id': str(state.server_id),
                'user_id': str(state.user.id),
                'session_id': state.session_id,
                'token': state.token,
                'max_dave_protocol_version': state.max_dave_protocol_version,
            },
        }
        await self.send_as_json(payload)

    @classmethod
    async def from_connection_state(
        cls,
        state: VoiceConnectionState,
        *,
        resume: bool = False,
        hook: Optional[Callable[..., Coroutine[Any, Any, Any]]] = None,
        binary_hook: Optional[Callable[..., Coroutine[Any, Any, Any]]] = None,
        seq_ack: int = -1,
    ) -> Self:
        """Creates a voice websocket for the :class:`VoiceClient`."""
        gateway = f'wss://{state.endpoint}/?v=8'
        client = state.voice_client
        http = client._state.http
        socket = await http.ws_connect(gateway, compress=15)
        ws = cls(socket, loop=client.loop, hook=hook, binary_hook=binary_hook)
        ws.gateway = gateway
        ws.seq_ack = seq_ack
        ws._connection = state
        ws._max_heartbeat_timeout = 60.0
        ws.thread_id = threading.get_ident()

        if resume:
            await ws.resume()
        else:
            await ws.identify()

        return ws

    async def select_protocol(self, ip: str, port: int, mode: str) -> None:
        payload = {
            'op': self.SELECT_PROTOCOL,
            'd': {
                'protocol': 'udp',
                'data': {
                    'address': ip,
                    'port': port,
                    'mode': mode,
                },
            },
        }

        await self.send_as_json(payload)

    async def client_connect(self) -> None:
        payload = {
            'op': self.CLIENT_CONNECT,
            'd': {
                'audio_ssrc': self._connection.ssrc,
            },
        }

        await self.send_as_json(payload)

    async def speak(self, state: SpeakingState = SpeakingState.voice) -> None:
        payload = {
            'op': self.SPEAKING,
            'd': {
                'speaking': int(state),
                'delay': 0,
                'ssrc': self._connection.ssrc,
            },
        }

        await self.send_as_json(payload)

    async def send_transition_ready(self, transition_id: int):
        payload = {
            'op': DiscordVoiceWebSocket.DAVE_TRANSITION_READY,
            'd': {
                'transition_id': transition_id,
            },
        }

        await self.send_as_json(payload)

    async def received_message(self, msg: Dict[str, Any]) -> None:
        _log.debug('Voice websocket frame received: %s', msg)
        op = msg['op']
        data = msg['d']  # According to Discord this key is always given
        self.seq_ack = msg.get('seq', self.seq_ack)  # this key could not be given

        if op == self.READY:
            await self.initial_connection(data)
        elif op == self.HEARTBEAT_ACK:
            if self._keep_alive:
                self._keep_alive.ack()
        elif op == self.RESUMED:
            _log.debug('Voice RESUME succeeded.')
        elif op == self.SESSION_DESCRIPTION:
            self._connection.mode = data['mode']
            await self.load_secret_key(data)
            with self._connection.dave_lock:
                self._connection.dave_protocol_version = data['dave_protocol_version']
            if data['dave_protocol_version'] > 0:
                await self._connection.reinit_dave_session()
        elif op == self.HELLO:
            interval = data['heartbeat_interval'] / 1000.0
            self._keep_alive = VoiceKeepAliveHandler(ws=self, interval=min(interval, 5.0))
            self._keep_alive.start()
        elif op in (self.DAVE_PREPARE_TRANSITION, self.DAVE_EXECUTE_TRANSITION, self.DAVE_PREPARE_EPOCH):
            await self._handle_dave_json(op, data)
        elif op in (self.SPEAKING, self.CLIENTS_CONNECT, self.CLIENT_DISCONNECT):
            self._track_dave_membership(op, data)

        await self._hook(self, msg)

    def _track_dave_membership(self, op: int, data: Dict[str, Any]) -> None:
        # The set of users the server says are in the call, used to validate MLS
        # proposals. Our own id is not included; the proposal check adds it.
        with self._connection.dave_lock:
            known = self._connection.dave_known_user_ids
            try:
                if op == self.CLIENTS_CONNECT:
                    known.update(int(user_id) for user_id in data['user_ids'])
                elif op == self.CLIENT_DISCONNECT:
                    known.discard(int(data['user_id']))
                elif op == self.SPEAKING:
                    known.add(int(data['user_id']))
            except (KeyError, TypeError, ValueError):
                _log.debug('Could not track DAVE membership from voice op %d: %s', op, data)

    def _call_dave_callback(self, callback: Callable[[int, int], None], identifier: int, protocol_version: int) -> None:
        # Application callbacks must not interrupt the handshake or trigger re-keying.
        try:
            callback(identifier, protocol_version)
        except Exception:
            _log.exception('Exception in DAVE lifecycle callback')

    async def _handle_dave_json(self, op: int, data: Dict[str, Any]) -> None:
        state = self._connection
        transition_id = data.get('transition_id', 0)

        try:
            if op == self.DAVE_PREPARE_TRANSITION:
                protocol_version = data['protocol_version']
                _log.debug(
                    'Preparing for DAVE transition id %d for protocol version %d',
                    transition_id,
                    protocol_version,
                )
                with state.dave_lock:
                    needs_session = protocol_version > 0 and state.dave_session is None
                    if protocol_version == 0 and state.dave_session is not None:
                        state.dave_session.set_passthrough_mode(True, 120)
                    elif needs_session:
                        state.dave_protocol_version = protocol_version
                    state._prepare_transition(transition_id, protocol_version)
                if needs_session:
                    await state.reinit_dave_session()

                self._call_dave_callback(state.voice_client.on_dave_transition_prepared, transition_id, protocol_version)

                if transition_id == 0:
                    state._transition_executed(protocol_version)
                    self._call_dave_callback(
                        state.voice_client.on_dave_transition_executed, transition_id, state.dave_protocol_version
                    )
                else:
                    await self.send_transition_ready(transition_id)
            elif op == self.DAVE_EXECUTE_TRANSITION:
                _log.debug('Executing DAVE transition id %d', transition_id)
                if await state._execute_transition(transition_id):
                    self._call_dave_callback(
                        state.voice_client.on_dave_transition_executed, transition_id, state.dave_protocol_version
                    )
            elif op == self.DAVE_PREPARE_EPOCH:
                epoch = data['epoch']
                protocol_version = data['protocol_version']
                _log.debug('Preparing for DAVE epoch %d', epoch)
                # When the epoch ID is equal to 1, this message indicates that a new MLS
                # group is to be created for the given protocol version.
                if epoch == 1:
                    with state.dave_lock:
                        state.dave_protocol_version = protocol_version
                        # They were for the group this one replaces.
                        state.dave_pending_transitions.clear()
                    await state.reinit_dave_session()
                self._call_dave_callback(state.voice_client.on_dave_epoch_prepared, epoch, protocol_version)
        except Exception:
            _log.exception('Failed to handle DAVE voice op %d, re-keying', op)
            try:
                await state._recover_from_invalid_commit(transition_id)
            except Exception:
                _log.exception('Failed to recover from DAVE voice op %d', op)

    async def received_binary_message(self, msg: bytes) -> None:
        """Process a binary voice frame without letting handler failures stop polling."""
        self.dave_mls_processing_ms = None
        if len(msg) < 3:
            _log.warning('Ignoring truncated voice binary frame: %d bytes', len(msg))
            return

        seq = self.seq_ack = struct.unpack_from('>H', msg, 0)[0]
        op = msg[2]
        payload = msg[3:]
        _log.debug('Voice websocket binary frame received: %d bytes; seq=%s op=%s', len(msg), self.seq_ack, op)
        state = self._connection

        try:
            if op == self.MLS_EXTERNAL_SENDER:
                with state.dave_lock:
                    state.dave_external_sender = payload
            if state.dave_session is not None:
                await self._handle_dave_binary(op, msg)
        except Exception:  # noqa: BLE001 - contain handler failures at the polling boundary
            _log.exception('Failed to handle DAVE binary op %d', op)

        try:
            await self._binary_hook(self, op, seq, payload)
        except Exception:  # noqa: BLE001 - extension hooks must not stop voice polling
            _log.exception('Failed to run binary voice hook for op %d', op)

        try:
            state.voice_client._dave_state_changed(f'binary_op_{op}')
        except Exception:  # noqa: BLE001 - extension callbacks must not stop voice polling
            _log.exception('Failed to notify DAVE state change for binary op %d', op)

    async def _handle_dave_binary(self, op: int, msg: bytes) -> None:
        """Apply MLS messages and recover from invalid proposals or transitions."""
        state = self._connection
        assert state.dave_session is not None

        if op == self.MLS_EXTERNAL_SENDER:
            with state.dave_lock:
                state.dave_session.set_external_sender(msg[3:])
            _log.debug('Set MLS external sender')
        elif op == self.MLS_PROPOSALS:
            try:
                if len(msg) < 4 or msg[3] not in (0, 1):
                    raise ValueError('Missing or invalid MLS proposal operation type')
                expected_user_ids = (
                    sorted(state.dave_known_user_ids | {state.user.id}) if state.dave_known_user_ids else None
                )
                with state.dave_lock:
                    result = state.dave_session.process_proposals(
                        davey.ProposalsOperationType.append if msg[3] == 0 else davey.ProposalsOperationType.revoke,
                        msg[4:],
                        expected_user_ids=expected_user_ids,
                    )
            except ValueError:
                with state.dave_lock:
                    in_group = bool(state.dave_session.epoch)
                if not in_group:
                    # We aren't in the group, so these are for the one we just left. A new key package now would
                    # make the one on its way useless.
                    _log.debug('Ignoring MLS proposals while waiting to join the group', exc_info=True)
                    return
                _log.warning('Invalid MLS proposals, re-keying', exc_info=True)
                await state.reinit_dave_session()
                return
            if isinstance(result, davey.CommitWelcome):
                await self.send_binary(
                    DiscordVoiceWebSocket.MLS_COMMIT_WELCOME,
                    result.commit + result.welcome if result.welcome else result.commit,
                )
            _log.debug('MLS proposals processed')
        elif op == self.MLS_ANNOUNCE_COMMIT_TRANSITION:
            transition_id = 0
            try:
                if len(msg) < 5:
                    raise ValueError('Missing MLS commit transition ID')
                transition_id = struct.unpack_from('>H', msg, 3)[0]
                with state.dave_lock:
                    if state.dave_session.status in (davey.SessionStatus.inactive, davey.SessionStatus.pending):
                        _log.debug('Ignoring MLS commit for transition id %d while waiting to join the group', transition_id)
                        return
                    started = time.perf_counter()
                    try:
                        state.dave_session.process_commit(msg[5:])
                    finally:
                        self.dave_mls_processing_ms = (time.perf_counter() - started) * 1000
                    state._prepare_transition(transition_id, state.dave_protocol_version)
                    if transition_id == 0:
                        state._transition_executed(state.dave_protocol_version)
            except Exception:
                _log.exception('Failed to process MLS commit for transition id %d', transition_id)
                await state._recover_from_invalid_commit(transition_id)
            else:
                # A transport failure must not invalidate an already applied commit.
                if transition_id == 0:
                    state._log_dave_ready()
                else:
                    await self.send_transition_ready(transition_id)
                _log.debug('MLS commit processed for transition id %d', transition_id)
        elif op == self.MLS_WELCOME:
            transition_id = 0
            try:
                if len(msg) < 5:
                    raise ValueError('Missing MLS welcome transition ID')
                transition_id = struct.unpack_from('>H', msg, 3)[0]
                with state.dave_lock:
                    started = time.perf_counter()
                    try:
                        state.dave_session.process_welcome(msg[5:])
                    finally:
                        self.dave_mls_processing_ms = (time.perf_counter() - started) * 1000
                    state._prepare_transition(transition_id, state.dave_protocol_version)
                    if transition_id == 0:
                        state._transition_executed(state.dave_protocol_version)
            except Exception:
                _log.exception('Failed to process MLS welcome for transition id %d', transition_id)
                await state._recover_from_invalid_commit(transition_id)
            else:
                # A transport failure must not invalidate an already applied welcome.
                if transition_id == 0:
                    state._log_dave_ready()
                else:
                    await self.send_transition_ready(transition_id)
                _log.debug('MLS welcome processed for transition id %d', transition_id)

    async def initial_connection(self, data: Dict[str, Any]) -> None:
        state = self._connection
        state.ssrc = data['ssrc']
        state.voice_port = data['port']
        state.endpoint_ip = data['ip']

        # Seed the membership set from the cache so the first MLS proposal can be
        # validated. Needs the voice_states intent and a warm cache; when the cache
        # is cold this stays empty and proposal validation is skipped rather than
        # rejecting every user.
        channel = state.voice_client.channel
        voice_states = getattr(channel, 'voice_states', None)
        with state.dave_lock:
            state.dave_known_user_ids.clear()
            if voice_states:
                state.dave_known_user_ids.update(user_id for user_id in voice_states if user_id != state.user.id)
                _log.debug('Seeded DAVE membership with %d user(s)', len(state.dave_known_user_ids))

        _log.debug('Connecting to voice socket')
        await self.loop.sock_connect(state.socket, (state.endpoint_ip, state.voice_port))

        state.ip, state.port = await self.discover_ip()
        # there *should* always be at least one supported mode (xsalsa20_poly1305)
        modes = [mode for mode in data['modes'] if mode in self._connection.supported_modes]
        _log.debug('received supported encryption modes: %s', ', '.join(modes))

        mode = modes[0]
        await self.select_protocol(state.ip, state.port, mode)
        _log.debug('selected the voice protocol for use (%s)', mode)

    async def discover_ip(self) -> Tuple[str, int]:
        state = self._connection
        packet = bytearray(74)
        struct.pack_into('>H', packet, 0, 1)  # 1 = Send
        struct.pack_into('>H', packet, 2, 70)  # 70 = Length
        struct.pack_into('>I', packet, 4, state.ssrc)

        fut: asyncio.Future[bytes] = self.loop.create_future()

        def get_ip_packet(data: bytes):
            if data[1] == 0x02 and len(data) == 74:
                self.loop.call_soon_threadsafe(set_result, data)

        def set_result(data: bytes):
            if not fut.done():
                fut.set_result(data)

        fut.add_done_callback(lambda f: state.remove_socket_listener(get_ip_packet))
        state.add_socket_listener(get_ip_packet)
        try:
            # UDP packets get lost, so ask again until there's an answer.
            while not fut.done():
                _log.debug('Sending ip discovery packet')
                await self.loop.sock_sendall(state.socket, packet)
                await asyncio.wait([fut], timeout=1.0)
        finally:
            fut.cancel()
        recv = fut.result()

        _log.debug('Received ip discovery packet: %s', recv)

        # the ip is ascii starting at the 8th byte and ending at the first null
        ip_start = 8
        ip_end = recv.index(0, ip_start)
        ip = recv[ip_start:ip_end].decode('ascii')

        port = struct.unpack_from('>H', recv, len(recv) - 2)[0]
        _log.debug('detected ip: %s port: %s', ip, port)

        return ip, port

    @property
    def latency(self) -> float:
        """:class:`float`: Latency between a HEARTBEAT and its HEARTBEAT_ACK in seconds."""
        heartbeat = self._keep_alive
        return float('inf') if heartbeat is None else heartbeat.latency

    @property
    def average_latency(self) -> float:
        """:class:`float`: Average of last 20 HEARTBEAT latencies."""
        heartbeat = self._keep_alive
        if heartbeat is None or not heartbeat.recent_ack_latencies:
            return float('inf')

        return sum(heartbeat.recent_ack_latencies) / len(heartbeat.recent_ack_latencies)

    async def load_secret_key(self, data: Dict[str, Any]) -> None:
        _log.debug('received secret key for voice connection')
        self.secret_key = self._connection.secret_key = data['secret_key']

        # Send a speak command with the "not speaking" state.
        # This also tells Discord our SSRC value, which Discord requires before
        # sending any voice data (and is the real reason why we call this here).
        await self.speak(SpeakingState.none)

    async def poll_event(self) -> None:
        # This exception is handled up the chain
        async with time_limit(30.0):
            msg = await self.ws.receive()
        if msg.type is aiohttp.WSMsgType.TEXT:
            await self.received_message(utils._from_json(msg.data))
        elif msg.type is aiohttp.WSMsgType.BINARY:
            await self.received_binary_message(msg.data)
        elif msg.type is aiohttp.WSMsgType.ERROR:
            _log.debug('Received voice %s', msg)
            raise ConnectionClosed(self.ws, shard_id=None) from msg.data
        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING):
            _log.debug('Received voice %s', msg)
            raise ConnectionClosed(self.ws, shard_id=None, code=self._close_code)

    async def close(self, code: int = 1000) -> None:
        if self._keep_alive is not None:
            self._keep_alive.stop()

        self._close_code = code
        await self.ws.close(code=code)
