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
import logging
import random

import aiohttp
import yarl

from . import utils
from .state import AutoShardedConnectionState
from .client import Client
from .gateway import *
from .gateway import CONNECTION_ERRORS, GatewayBackoff, presence_numbers
from .errors import (
    ClientException,
    HTTPException,
    GatewayNotFound,
    ConnectionClosed,
    PrivilegedIntentsRequired,
)
from .utils import MISSING

from .enums import Status

from typing import TYPE_CHECKING, Any, Callable, Coroutine, Tuple, Type, Optional, List, Dict

if TYPE_CHECKING:
    from typing_extensions import Unpack
    from .gateway import DiscordWebSocket
    from .activity import BaseActivity
    from .flags import Intents
    from .guild import Guild
    from .types.gateway import SessionStartLimit
    from .client import _ClientOptions

    class _AutoShardedClientOptions(_ClientOptions, total=False):
        shard_ids: List[int]
        shard_connect_timeout: Optional[float]


__all__ = (
    'AutoShardedClient',
    'ShardInfo',
    'SessionStartLimits',
)

_log = logging.getLogger(__name__)


class EventType:
    close = 0
    reconnect = 1
    resume = 2
    identify = 3
    terminate = 4
    clean_close = 5


class EventItem:
    __slots__ = ('type', 'shard', 'error')

    def __init__(self, etype: int, shard: Optional['Shard'], error: Optional[Exception]) -> None:
        self.type: int = etype
        # Only clean_close has no shard, and only a cancelled ShardInfo.connect has no error
        self.shard: Any = shard
        self.error: Any = error


class Shard:
    def __init__(self, ws: DiscordWebSocket, client: AutoShardedClient, queue_put: Callable[[EventItem], None]) -> None:
        self.ws: DiscordWebSocket = ws
        self._client: Client = client
        # A shard belongs to one opening of the client, and stays closed after it
        self._closing = client._closing
        self._dispatch: Callable[..., None] = client.dispatch
        self._queue_put: Callable[[EventItem], None] = queue_put
        self._disconnect: bool = False
        self._reconnect = client._reconnect
        self._backoff: GatewayBackoff = GatewayBackoff()
        # Reads the connection, or waits before the next attempt
        self._task: Optional[asyncio.Task] = None
        # Asks for the next attempt. Any older event is out of date
        self._event: Optional[EventItem] = None
        # Held while connecting, so that a shard never gets two connections
        self._lock: asyncio.Lock = asyncio.Lock()
        self._handled_exceptions: Tuple[Type[Exception], ...] = (
            OSError,
            HTTPException,
            GatewayNotFound,
            ConnectionClosed,
            aiohttp.ClientError,
            asyncio.TimeoutError,
        )

    @property
    def id(self) -> int:
        # DiscordWebSocket.shard_id is set in the from_client classmethod
        return self.ws.shard_id  # type: ignore

    def _start_task(self, coro: Coroutine[Any, Any, None]) -> None:
        self._task = asyncio.create_task(coro)

    def is_read(self) -> bool:
        return self.ws.open and self._task is not None and not self._task.done()

    def launch(self) -> None:
        self._start_task(self.worker())

    def _request(self, etype: int, error: Optional[Exception]) -> None:
        self._event = EventItem(etype, self, error)
        self._queue_put(self._event)

    def _stop(self, etype: int, error: Exception) -> None:
        # The client closes because of this. That can take a while, as it may be connecting another shard
        self.ws._presence_limiter.finish()
        self._queue_put(EventItem(etype, self, error))

    def _cancel_task(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def close(self) -> None:
        self.ws._presence_limiter.close()
        self._cancel_task()
        # Nobody reads the answers any more, though the socket stays open for a moment. The next connection is a new session
        self._task = None
        self._client._connection.clear_chunk_requests(self.id)
        # Goes on if the caller is cancelled, as nobody reads this connection any more
        await asyncio.shield(asyncio.create_task(self.ws.close(code=1000)))

    async def disconnect(self) -> None:
        # Discord ends the session when we close the connection with 1000
        self.ws.session_id = None
        try:
            await self.close()
        finally:
            self._dispatch('shard_disconnect', self.id)

    async def _handle_reconnect(self, e: ReconnectWebSocket, *, resuming: bool = False) -> None:
        if e.lost is not None and not self._reconnect:
            return await self._handle_disconnect(e.lost)

        if self._closing.started:
            return

        if not e.resume:
            self.ws.session_id = None

        retry = self._backoff.lost(self.ws)
        if not self.ws._logged_in:
            if resuming and not e.resume:
                # Discord answered, but the session is gone. That happens once per session, so it needs no backoff.
                # A new session that is refused does, because Discord limits how many a bot can start per day
                retry = random.uniform(1.0, 5.0)
            else:
                retry = self._backoff.delay()
        if retry is not None:
            _log.info('Attempting a reconnect for shard ID %s in %.2fs', self.id, retry)
            await asyncio.sleep(retry)

        self._request(EventType.resume if e.resume else EventType.identify, e)

    async def _handle_disconnect(self, e: Exception) -> None:
        # First, because closing waits for Discord and can be cancelled. After clear() the client isn't ours any more
        if self._closing is self._client._closing:
            self._dispatch('disconnect')
            self._dispatch('shard_disconnect', self.id)

        await self.ws.close()
        if self._closing.started:
            return

        if not self._reconnect:
            self._stop(EventType.close, e)
            return

        if isinstance(e, OSError) and e.errno in (54, 10054):
            # If we get Connection reset by peer then always try to RESUME the connection.
            exc = ReconnectWebSocket(self.id, resume=True)
            return await self._handle_reconnect(exc)

        if isinstance(e, ConnectionClosed):
            if e.code == 4014:
                self._stop(EventType.terminate, PrivilegedIntentsRequired(self.id))
                return
            if e.code != 1000:
                self._stop(EventType.close, e)
                return

        retry = self._backoff.lost(self.ws)
        if retry is None:
            retry = self._backoff.delay()
        _log.error('Attempting a reconnect for shard ID %s in %.2fs', self.id, retry, exc_info=e)
        await asyncio.sleep(retry)
        self._request(EventType.reconnect, e)

    async def _poll_event(self) -> None:
        try:
            await self.ws.poll_event()
        except Exception:
            if self._client._gateway_ended:
                # Nobody will connect the shard again. Before the pause, because the closing can wait for these
                self._client._connection.clear_chunk_requests(self.id)
            raise

    async def worker(self) -> None:
        resuming = self.ws.session_id is not None
        while True:  # Until close() cancels it
            try:
                await self._poll_event()
            except ReconnectWebSocket as e:
                await self._handle_reconnect(e, resuming=resuming)
                break
            except self._handled_exceptions as e:
                await self._handle_disconnect(e)
                break
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._stop(EventType.terminate, e)
                break

    async def reconnect(self) -> None:
        self._cancel_task()
        self._event = None
        if self._closing.started:
            return

        # If close() has closed it
        self.ws._presence_limiter.reopen()
        params: Dict[str, Any] = {}
        if self.ws.session_id is not None:
            # Only Discord, or closing the connection ourselves, ends a session. A failed attempt doesn't,
            # but the next one goes around the resume URL, which may be dead
            gateway = self.ws.gateway if self.ws._logged_in else DiscordWebSocket.DEFAULT_GATEWAY
            params.update(
                sequence=self.ws.sequence,
                session=self.ws.session_id,
                resume=True,
                gateway=gateway,
                resume_url=self.ws.gateway,
            )

        try:
            presences = self.ws._presence_limiter
            coro = DiscordWebSocket.from_client(self._client, shard_id=self.id, presences=presences, **params)
            ws = await utils._wait_for(coro, 60.0, DiscordWebSocket.abandon, CONNECTION_ERRORS)
        except ReconnectWebSocket as e:
            self.ws._logged_in = False
            retry = self._handle_reconnect(e, resuming=bool(params))
        except self._handled_exceptions as e:
            self.ws._logged_in = False
            retry = self._handle_disconnect(e)
        except Exception as e:
            self._stop(EventType.terminate, e)
            return
        else:
            if self._closing.started:
                await ws.close(code=1000)
                return
            self.ws = ws
            retry = self.worker()

        # Neither the caller nor the other shards wait for this
        self._start_task(retry)

    async def reidentify(self, exc: ReconnectWebSocket) -> None:
        self._dispatch('disconnect')
        self._dispatch('shard_disconnect', self.id)
        _log.debug('Got a request to %s the websocket at Shard ID %s.', exc.op, self.id)
        await self.reconnect()

    async def connect(self, *, restart: bool) -> None:
        async with self._lock:
            if self.ws.open and not restart:
                return
            try:
                if self.ws.open:
                    await self.disconnect()
                await self.reconnect()
            except asyncio.CancelledError:
                # Only the caller gives up. This has replaced our own attempts, so go on with those
                self._request(EventType.reconnect, None)
                raise


class ShardInfo:
    """A class that gives information and control over a specific shard.

    You can retrieve this object via :meth:`AutoShardedClient.get_shard`
    or :attr:`AutoShardedClient.shards`.

    .. versionadded:: 1.4

    Attributes
    ------------
    id: :class:`int`
        The shard ID for this shard.
    shard_count: Optional[:class:`int`]
        The shard count for this cluster. If this is ``None`` then the bot has not started yet.
    """

    __slots__ = ('_parent', 'id', 'shard_count')

    def __init__(self, parent: Shard, shard_count: Optional[int]) -> None:
        self._parent: Shard = parent
        self.id: int = parent.id
        self.shard_count: Optional[int] = shard_count

    def is_closed(self) -> bool:
        """:class:`bool`: Whether the shard connection is currently closed."""
        return not self._parent.ws.open

    async def disconnect(self) -> None:
        """|coro|

        Disconnects a shard. When this is called, the shard connection will no
        longer be open. Until :meth:`connect` or :meth:`reconnect` is called, members of its guilds
        can't be requested. A :meth:`Guild.chunk` that waits returns those that have arrived, and a
        :meth:`Guild.query_members` raises :exc:`asyncio.TimeoutError`.

        If the shard is already disconnected this does nothing.
        """
        if self.is_closed():
            return

        await self._parent.disconnect()

    async def reconnect(self) -> None:
        """|coro|

        Disconnects and then connects the shard again.
        """
        await self._parent.connect(restart=True)

    async def connect(self) -> None:
        """|coro|

        Connects a shard. If the shard is already connected this does nothing.
        """
        await self._parent.connect(restart=False)

    @property
    def latency(self) -> float:
        """:class:`float`: Measures latency between a HEARTBEAT and a HEARTBEAT_ACK in seconds for this shard."""
        return self._parent.ws.latency

    def is_ws_ratelimited(self) -> bool:
        """:class:`bool`: Whether the websocket is currently rate limited.

        This can be useful to know when deciding whether you should query members
        using HTTP or via the gateway.

        .. versionadded:: 1.6
        """
        return self._parent.ws.is_ratelimited()


class SessionStartLimits:
    """A class that holds info about session start limits

    .. versionadded:: 2.5

    Attributes
    ----------
    total: :class:`int`
        The total number of session starts the current user is allowed
    remaining: :class:`int`
        Remaining number of session starts the current user is allowed
    reset_after: :class:`int`
        The number of milliseconds until the limit resets
    max_concurrency: :class:`int`
        The number of identify requests allowed per 5 seconds
    """

    __slots__ = ('total', 'remaining', 'reset_after', 'max_concurrency')

    def __init__(self, **kwargs: Unpack[SessionStartLimit]):
        self.total: int = kwargs['total']
        self.remaining: int = kwargs['remaining']
        self.reset_after: int = kwargs['reset_after']
        self.max_concurrency: int = kwargs['max_concurrency']


class AutoShardedClient(Client):
    """A client similar to :class:`Client` except it handles the complications
    of sharding for the user into a more manageable and transparent single
    process bot.

    When using this client, you will be able to use it as-if it was a regular
    :class:`Client` with a single shard when implementation wise internally it
    is split up into multiple shards. This allows you to not have to deal with
    IPC or other complicated infrastructure.

    It is recommended to use this client only if you have surpassed at least
    1000 guilds.

    If no :attr:`.shard_count` is provided, then the library will use the
    Bot Gateway endpoint call to figure out how many shards to use.

    If a ``shard_ids`` parameter is given, then those shard IDs will be used
    to launch the internal shards. Note that :attr:`.shard_count` must be provided
    if this is used. By default, when omitted, the client will launch shards from
    0 to ``shard_count - 1``.

    .. container:: operations

        .. describe:: async with x

            Asynchronously initialises the client and automatically cleans up.

            .. versionadded:: 2.0

    Attributes
    ------------
    shard_ids: Optional[List[:class:`int`]]
        An optional list of shard_ids to launch the shards with.
    shard_connect_timeout: Optional[:class:`float`]
        The maximum number of seconds to wait before timing out when launching a shard.
        Defaults to 180 seconds.

        .. versionadded:: 2.4
    """

    if TYPE_CHECKING:
        _connection: AutoShardedConnectionState

    def __init__(self, *args: Any, intents: Intents, **kwargs: Unpack[_AutoShardedClientOptions]) -> None:
        kwargs.pop('shard_id', None)
        self.shard_ids: Optional[List[int]] = kwargs.pop('shard_ids', None)
        self.shard_connect_timeout: Optional[float] = kwargs.pop('shard_connect_timeout', 180.0)

        super().__init__(*args, intents=intents, **kwargs)

        if self.shard_ids is not None:
            if self.shard_count is None:
                raise ClientException('When passing manual shard_ids, you must provide a shard_count.')
            elif not isinstance(self.shard_ids, (list, tuple)):
                raise ClientException('shard_ids parameter must be a list or a tuple.')

        # instead of a single websocket, we have multiple
        # the key is the shard_id
        self.__shards = {}
        self._connection._get_websocket = self._get_websocket
        self._connection._get_client = lambda: self
        self.__locking: Optional[asyncio.Task[bool]] = None
        self.__queue: asyncio.Queue[EventItem] = MISSING

    def _get_websocket(self, guild_id: Optional[int] = None, *, shard_id: Optional[int] = None) -> DiscordWebSocket:
        if shard_id is None:
            # guild_id won't be None if shard_id is None and shard_count won't be None here
            shard_id = (guild_id >> 22) % self.shard_count  # type: ignore
        return self.__shards[shard_id].ws

    def _get_state(self, **options: Any) -> AutoShardedConnectionState:
        return AutoShardedConnectionState(
            dispatch=self.dispatch,
            handlers=self._handlers,
            hooks=self._hooks,
            http=self.http,
            **options,
        )

    @property
    def latency(self) -> float:
        """:class:`float`: Measures latency between a HEARTBEAT and a HEARTBEAT_ACK in seconds.

        This operates similarly to :meth:`Client.latency` except it uses the average
        latency of every shard's latency. To get a list of shard latency, check the
        :attr:`latencies` property. Returns ``nan`` if there are no shards ready.
        """
        if not self.__shards:
            return float('nan')
        return sum(latency for _, latency in self.latencies) / len(self.__shards)

    @property
    def latencies(self) -> List[Tuple[int, float]]:
        """List[Tuple[:class:`int`, :class:`float`]]: A list of latencies between a HEARTBEAT and a HEARTBEAT_ACK in seconds.

        This returns a list of tuples with elements ``(shard_id, latency)``.
        """
        return [(shard_id, shard.ws.latency) for shard_id, shard in self.__shards.items()]

    def get_shard(self, shard_id: int, /) -> Optional[ShardInfo]:
        """
        Gets the shard information at a given shard ID or ``None`` if not found.

        .. versionchanged:: 2.0

            ``shard_id`` parameter is now positional-only.

        Returns
        --------
        Optional[:class:`ShardInfo`]
            Information about the shard with given ID. ``None`` if not found.
        """
        try:
            parent = self.__shards[shard_id]
        except KeyError:
            return None
        else:
            return ShardInfo(parent, self.shard_count)

    @property
    def shards(self) -> Dict[int, ShardInfo]:
        """Mapping[int, :class:`ShardInfo`]: Returns a mapping of shard IDs to their respective info object."""
        return {shard_id: ShardInfo(parent, self.shard_count) for shard_id, parent in self.__shards.items()}

    async def fetch_session_start_limits(self) -> SessionStartLimits:
        """|coro|

        Get the session start limits.

        This is not typically needed, and will be handled for you by default.

        At the point where you are launching multiple instances
        with manual shard ranges and are considered required to use large bot
        sharding by Discord, this function when used along IPC and a
        before_identity_hook can speed up session start.

        .. versionadded:: 2.5

        Returns
        -------
        :class:`SessionStartLimits`
            A class containing the session start limits

        Raises
        ------
        GatewayNotFound
            The gateway was unreachable
        """
        _, _, limits = await self.http.get_bot_gateway()
        return SessionStartLimits(**limits)

    async def launch_shard(self, gateway: yarl.URL, shard_id: int, *, initial: bool = False) -> None:
        closing = self._closing
        while not closing.started:
            try:
                coro = DiscordWebSocket.from_client(self, initial=initial, gateway=gateway, shard_id=shard_id)
                timeout = self.shard_connect_timeout
                ws = await utils._wait_for(coro, timeout, DiscordWebSocket.abandon, CONNECTION_ERRORS)
            except Exception as exc:
                if closing.started:
                    return

                error = exc.lost if isinstance(exc, ReconnectWebSocket) else exc
                if error is not None and not self._reconnect:
                    await self._close_after_loss()
                    if isinstance(error, ConnectionClosed) and error.code == 1000:
                        return
                    raise error from None

                _log.exception('Failed to connect for shard_id: %s. Retrying...', shard_id)
                await closing.wait(5.0)
                initial = False
                continue

            if closing.started:
                await ws.close(code=1000)
                return

            # keep reading the shard while others connect
            self.__shards[shard_id] = ret = Shard(ws, self, self.__queue.put_nowait)
            ret.launch()
            return

    async def launch_shards(self) -> None:
        closing = self._closing
        if closing.started:
            return

        if self.shard_count is None:
            self.shard_count: int
            shard_count, gateway_url, _session_start_limit = await self.http.get_bot_gateway()
            if closing.started:
                # clear() can have reopened the client since, and that may have another number of shards
                return
            self.shard_count = shard_count
            gateway = yarl.URL(gateway_url)
        else:
            gateway = DiscordWebSocket.DEFAULT_GATEWAY

        self._connection.shard_count = self.shard_count

        shard_ids = self.shard_ids or range(self.shard_count)
        self._connection.shard_ids = shard_ids

        for shard_id in shard_ids:
            if closing.started:
                # Not left to launch_shard(), as clear() can have reopened the client since
                return
            initial = shard_id == shard_ids[0]
            await self.launch_shard(gateway, shard_id, initial=initial)

    async def _async_setup_hook(self) -> None:
        await super()._async_setup_hook()
        self.__queue = asyncio.Queue()

    async def _lock_shard(self, shard: Shard) -> bool:
        # A call on the shard can hold the lock for up to a minute. close() doesn't end that call, only this wait
        self.__locking = locking = asyncio.create_task(shard._lock.acquire())
        try:
            await asyncio.wait([locking])
        except asyncio.CancelledError:
            if not locking.cancel() and not locking.cancelled():
                shard._lock.release()
            raise
        return not locking.cancelled()

    def _end_gateway(self) -> None:
        self._gateway_ended = True
        for shard in self.__shards.values():
            shard.ws._presence_limiter.finish()
            # The other shards are still read, until they lose their connection
            if not shard.is_read():
                self._connection.clear_chunk_requests(shard.id)

    def _ignores_answers(self, shard_id: int) -> bool:
        shard = self.__shards.get(shard_id)
        return shard is not None and shard.ws.open and (self._closing.started or not shard.is_read())

    async def _run_gateway(self, *, reconnect: bool) -> None:
        self._reconnect = reconnect
        closing = self._closing
        await self.launch_shards()

        while not closing.started:
            item = await self.__queue.get()
            if closing.started:
                break
            if item.type == EventType.close:
                await self._close_after_loss()
                if isinstance(item.error, ConnectionClosed):
                    if item.error.code == 4014:
                        raise PrivilegedIntentsRequired(item.shard.id) from None
                    if item.error.code == 1000:
                        return
                raise item.error
            elif item.type == EventType.terminate:
                await self._close_after_loss()
                raise item.error

            if not await self._lock_shard(item.shard):
                break
            try:
                if item is not item.shard._event:
                    # Somebody else has connected this shard since, or tried to
                    continue
                if item.type == EventType.reconnect:
                    await item.shard.reconnect()
                else:
                    await item.shard.reidentify(item.error)
            finally:
                item.shard._lock.release()

        # If clear() came first, the closing task can already be the one of the next opening.
        # It is our own task if a cleanup calls connect(). One that is done can belong to an event loop that is closed
        if (
            closing is self._closing
            and self._closing_task not in (None, asyncio.current_task())
            and not self._closing_task.done()
        ):
            # Return once the client is closed, so that clear() can follow. Errors go to whoever called close()
            await asyncio.wait([self._closing_task])

    async def close(self) -> None:
        """|coro|

        Closes the connection to Discord.
        """
        if not await self._must_close():
            return

        async def _close():
            # With asyncio.eager_task_factory the cleanups run before create_task() returns
            self._closing_task = asyncio.current_task()
            try:
                await self._connection.close()
            finally:
                # Each of these can be cancelled, for example when asyncio.run() ends
                try:
                    to_close = [asyncio.create_task(shard.close()) for shard in self.__shards.values()]
                    if to_close:
                        await asyncio.wait(to_close)
                finally:
                    try:
                        await self.http.close()
                    finally:
                        self._connection.stop()
                        if self._ready is not MISSING:
                            self._ready.clear()

                        if self.__queue is not MISSING:
                            self.__queue.put_nowait(EventItem(EventType.clean_close, None, None))

        self._start_closing()
        self._end_gateway()
        # Cleanups can wait for these, and the closing waits for the cleanups
        self._connection.clear_chunk_requests(None)
        self._closing_task = asyncio.create_task(_close())
        if self.__locking is not None:
            self.__locking.cancel()
        await asyncio.shield(self._closing_task)

    def clear(self) -> None:
        """Clears the internal state of the bot and forgets its shards if it was closed. See :meth:`Client.clear`."""
        closed = self._closing_task is not None
        super().clear()  # Raises if the client is still closing
        if closed:
            self.__shards = {}

    async def change_presence(
        self,
        *,
        activity: Optional[BaseActivity] = None,
        status: Optional[Status] = None,
        shard_id: Optional[int] = None,
    ) -> None:
        """|coro|

        Changes the client's presence.

        Example: ::

            game = discord.Game("with the API")
            await client.change_presence(status=discord.Status.idle, activity=game)

        Discord shows at most 5 changes in 20 seconds for each shard. Further ones wait until
        there is room, which can take about 20 seconds. It takes longer if the bot has sent too
        many other messages, or if the connection is lost: then the change is sent on the next
        one. If this is called again meanwhile, only the last change is sent, and the earlier
        calls return together with the last one.

        .. versionchanged:: 2.0
            Removed the ``afk`` keyword-only parameter.

        .. versionchanged:: 2.0
            This function will now raise :exc:`TypeError` instead of
            ``InvalidArgument``.

        Parameters
        ----------
        activity: Optional[:class:`BaseActivity`]
            The activity being done. ``None`` if no currently active activity is done.
        status: Optional[:class:`Status`]
            Indicates what status to change to. If ``None``, then
            :attr:`Status.online` is used.
        shard_id: Optional[:class:`int`]
            The shard_id to change the presence to. If not specified
            or ``None``, then it will change the presence of every
            shard the bot can see.

        Raises
        ------
        TypeError
            If the ``activity`` parameter is not of proper type.
        ConnectionResetError
            A shard isn't connected, or was closed before the change could be sent, also by
            :meth:`ShardInfo.disconnect` or :meth:`ShardInfo.reconnect`. Or it lost its connection
            while the client was closing, and doesn't connect again.
        """

        if status is None:
            status_value = 'online'
            status_enum = Status.online
        elif status is Status.offline:
            status_value = 'invisible'
            status_enum = Status.offline
        else:
            status_enum = status
            status_value = str(status)

        if shard_id is None:
            # A copy, because shards can be launched meanwhile. Those don't get this presence
            shards = list(self.__shards.values())
        else:
            shards = [self.__shards[shard_id]]

        activities = () if activity is None else (activity,)
        guilds: Optional[Dict[int, List[Guild]]] = None

        def forget() -> None:
            nonlocal guilds
            guilds = None

        number = next(presence_numbers)
        for shard in shards:
            latest = await shard.ws.change_presence(activity=activity, status=status_value, number=number)
            if not latest:
                # The guilds show a later presence, or belong to a later connection
                continue

            # Right away. While the next shard waits for its send limit, this one can get another presence or a new session,
            # and the client can be closed and reopened.
            if guilds is None:
                # By shard, as a look at every guild for each shard would block a big bot for seconds. Guilds can only come, go or
                # be replaced while this task waits, and then forget() runs before it goes on.
                asyncio.get_running_loop().call_soon(forget)
                guilds = {}
                count = self.shard_count or 1
                for guild in self._connection.guilds:
                    # The same as Guild.shard_id, which would be slow for every guild
                    guilds.setdefault((guild.id >> 22) % count, []).append(guild)

            for guild in guilds.get(shard.id, ()):
                me = guild.me
                if me is not None:
                    # Member.activities is typehinted as Tuple[ActivityType, ...], we may be setting it as Tuple[BaseActivity, ...]
                    me.activities = activities  # type: ignore
                    me.status = status_enum

    def is_ws_ratelimited(self) -> bool:
        """:class:`bool`: Whether the websocket is currently rate limited.

        This can be useful to know when deciding whether you should query members
        using HTTP or via the gateway.

        This implementation checks if any of the shards are rate limited.
        For more granular control, consider :meth:`ShardInfo.is_ws_ratelimited`.

        .. versionadded:: 1.6
        """
        return any(shard.ws.is_ratelimited() for shard in self.__shards.values())
