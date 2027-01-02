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


Some documentation to refer to:

- Our main web socket (mWS) sends opcode 4 with a guild ID and channel ID.
- The mWS receives VOICE_STATE_UPDATE and VOICE_SERVER_UPDATE.
- We pull the session_id from VOICE_STATE_UPDATE.
- We pull the token, endpoint and server_id from VOICE_SERVER_UPDATE.
- Then we initiate the voice web socket (vWS) pointing to the endpoint.
- We send opcode 0 with the user_id, server_id, session_id and token using the vWS.
- The vWS sends back opcode 2 with an ssrc, port, modes(array) and heartbeat_interval.
- We send a UDP discovery packet to endpoint:port and receive our IP and our port in LE.
- Then we send our IP and port via vWS with opcode 1.
- When that's all done, we receive opcode 4 from the vWS.
- Finally we can transmit data to endpoint:port.
"""

from __future__ import annotations

import select
import socket
import asyncio
import copy
import logging
import sys
import threading
import time

from typing import TYPE_CHECKING, Optional, Dict, List, Callable, Coroutine, Any, Set, Tuple

from .enums import Enum
from .utils import MISSING, _get_as_snowflake
from .errors import ClientException, ConnectionClosed
from .object import Object
from .backoff import ExponentialBackoff
from .gateway import DiscordVoiceWebSocket, before_write, reserved_send
from .gateway import time_limit  # type: ignore  # Only known to a type checker for Python 3.11 or later

if TYPE_CHECKING:
    from . import abc
    from .gateway import DiscordWebSocket
    from .guild import Guild
    from .user import ClientUser
    from .member import VoiceState
    from .voice_client import VoiceClient

    from .types.voice import (
        GuildVoiceState as GuildVoiceStatePayload,
        VoiceServerUpdate as VoiceServerUpdatePayload,
        SupportedModes,
    )

    WebsocketHook = Optional[Callable[[DiscordVoiceWebSocket, Dict[str, Any]], Coroutine[Any, Any, Any]]]
    BinaryWebsocketHook = Optional[Callable[[DiscordVoiceWebSocket, int, int, bytes], Coroutine[Any, Any, Any]]]
    SocketReaderCallback = Callable[[bytes], Any]

# After these close codes, Discord doesn't want us to reconnect, whether they end a connection or refuse a handshake.
RATE_LIMITED = 4021
# We were kicked, the channel is gone, or the call has ended. But we may also have been moved. Then the events of the
# move say where to connect.
DISCONNECTED = (4014, 4022)

has_dave: bool

try:
    import davey  # type: ignore

    has_dave = True
except ImportError:
    has_dave = False

__all__ = ('VoiceConnectionState',)

_log = logging.getLogger(__name__)


def _wait_readable(sock: socket.socket, timeout: float) -> bool:
    # select() can't watch a descriptor of 1024 or more. Windows has no such limit, and no poll().
    # Elsewhere, a library that patches the select module can have removed poll().
    if sys.platform != 'win32' and hasattr(select, 'poll'):
        poller = select.poll()
        poller.register(sock, select.POLLIN)
        return bool(poller.poll(timeout * 1000))
    readable, _, _ = select.select([sock], [], [], timeout)
    return bool(readable)


class SocketReader(threading.Thread):
    def __init__(self, state: VoiceConnectionState, *, start_paused: bool = True) -> None:
        super().__init__(daemon=True, name=f'voice-socket-reader:{id(self):#x}')
        self.state: VoiceConnectionState = state
        self.start_paused = start_paused
        # Any thread can call the methods below. Never held while calling a callback.
        self._lock = threading.RLock()
        self._callbacks: List[SocketReaderCallback] = []
        self._running = threading.Event()
        self._end = threading.Event()
        # If we have paused reading due to having no callbacks
        self._idle_paused: bool = False
        # Not in run(), which can come after the first calls.
        if not start_paused:
            self._running.set()

    def register(self, callback: SocketReaderCallback) -> None:
        with self._lock:
            self._callbacks.append(callback)
            if self._idle_paused:
                self._idle_paused = False
                self._running.set()

    def unregister(self, callback: SocketReaderCallback) -> None:
        with self._lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                return
            # Once stopped, clearing running could leave the thread waiting forever.
            if not self._callbacks and self._running.is_set() and not self._end.is_set():
                # If running is not set, we are either explicitly paused and
                # should be explicitly resumed, or we are already idle paused
                self._idle_paused = True
                self._running.clear()

    def pause(self) -> None:
        with self._lock:
            if self._end.is_set():
                return
            self._idle_paused = False
            self._running.clear()

    def resume(self, *, force: bool = False) -> None:
        with self._lock:
            if self._running.is_set():
                return
            # Don't resume if there are no callbacks registered
            if not force and not self._callbacks:
                # We tried to resume but there was nothing to do, so resume when ready
                self._idle_paused = True
                return
            self._idle_paused = False
            self._running.set()

    def stop(self) -> None:
        with self._lock:
            self._end.set()
            self._running.set()

    def run(self) -> None:
        try:
            self._do_run()
        except Exception:
            _log.exception('Error in %s', self)
        finally:
            self.stop()
            self._running.clear()
            self._callbacks.clear()

    def _do_run(self) -> None:
        while not self._end.is_set():
            if not self._running.is_set():
                self._running.wait()
                continue

            # Since this socket is a non blocking socket, we have to wait until it can be read.
            # On Linux, it doesn't notice another thread closing the socket, so the timeout is how long
            # a reconnect can wait for this thread to start reading the new one.
            try:
                readable = _wait_readable(self.state.socket, 0.25)
            except (ValueError, TypeError, OSError) as e:
                _log.debug(
                    'Select error handling socket in reader, this should be safe to ignore: %s: %s', e.__class__.__name__, e
                )
                # The socket is either closed or doesn't exist at the moment
                continue

            if not readable:
                continue

            try:
                data, sender = self.state.socket.recvfrom(2048)
            except OSError:
                _log.debug('Error reading from socket in %s, this should be safe to ignore', self, exc_info=True)
            else:
                self._deliver(data, sender)

    def _deliver(self, data: bytes, sender: Tuple[Any, ...]) -> None:
        # A copy, because callbacks come and go while we call them. It's taken before looking at the server,
        # so a callback for a new server can't get a packet from the old one.
        callbacks = list(self._callbacks)
        try:
            server = self.state.socket.getpeername()
        except OSError:
            server = sender  # Not connected.
        # Only host and port: IPv6 addresses have more fields, which can differ for the same server.
        if sender[:2] != server[:2]:
            # It has been waiting since before the socket was connected to another server.
            return
        for cb in callbacks:
            # Another callback or another thread may have removed it meanwhile.
            if cb not in self._callbacks:
                continue
            try:
                cb(data)
            except Exception:
                _log.exception('Error calling %s in %s', cb, self)


class ConnectionFlowState(Enum):
    """Enum representing voice connection flow state."""

    # fmt: off
    disconnected            = 0
    set_guild_voice_state   = 1
    got_voice_state_update  = 2
    got_voice_server_update = 3
    got_both_voice_updates  = 4
    websocket_connected     = 5
    got_websocket_ready     = 6
    got_ip_discovery        = 7
    connected               = 8
    # fmt: on


class VoiceEvents:
    """Which channels and voice servers Discord has told us of.

    A join or a move to another channel brings two events, one with the channel and one with the voice server, in
    either order. Nothing in them says which belong together, but the first of one kind goes with the first of the
    other, and so on. So it's enough to count them.
    """

    def __init__(self) -> None:
        self.channel_id: Optional[int] = None
        self.channels: int = 0
        self.servers: int = 0
        # For each leave of ours that Discord hasn't confirmed: how many servers had come when we asked to join again, or
        # None if we haven't.
        self.leaves: List[Optional[int]] = []
        # How many servers came without a new channel, because the voice server changed: until we last left voice, and
        # since then. Nothing in the events says so. We note it when move_to() is called and nothing of ours is on its way.
        self.old_server_changes: int = 0
        self.server_changes: int = 0

    @property
    def balance(self) -> int:
        """Voice servers minus channels. Below 0, the server of the current channel is still to come."""
        return self.servers - self.channels - self.old_server_changes

    def add_channel(self, channel_id: int) -> None:
        # Muting the bot, for example, brings an event for the same channel.
        if channel_id != self.channel_id:
            self.channel_id = channel_id
            self.channels += 1

    def add_server(self) -> None:
        self.servers += 1

    def ask_to_leave(self) -> None:
        # Discord confirms only one of two leaves without a join between them.
        if not self.leaves or self.leaves[-1] is not None:
            self.leaves.append(None)

    def ask_to_join(self) -> None:
        if self.leaves:
            self.leaves[-1] = self.servers

    def join_failed(self) -> None:
        if self.leaves:
            self.leaves[-1] = None

    def note_server_changes(self) -> None:
        self.server_changes = max(self.balance, 0)

    def leave(self) -> None:
        # All events from before we left have come. A server that is still missing won't come any more. The server of the
        # next join may have come too, but not before we asked for it. Between those bounds, we go by what we have noted.
        servers_before_join = self.leaves.pop(0) if self.leaves else None
        most = self.servers - self.channels
        least = most if servers_before_join is None else servers_before_join - self.channels
        self.old_server_changes = max(least, min(self.old_server_changes + self.server_changes, most))
        self.server_changes = 0
        self.channel_id = None


class VoiceConnectionState:
    """Represents the internal state of a voice connection."""

    # Set once by disconnect(), before it awaits anything. From then on, nothing may join voice again.
    _closed: bool = False
    _cleaned_up: bool = False
    _connector: Optional[asyncio.Task] = None
    _connected_at: float = 0.0
    # The gateway session was replaced, and we haven't asked to join again yet.
    _out_of_voice: bool = False
    # Discord may have got a request to join from us in this gateway session. Otherwise it ignores a leave.
    _asked_to_join: bool = False
    # Until new_session(), which follows session_lost() once Discord has sent the guild.
    _awaits_guild: bool = False
    # Our channel was deleted between two sessions. Until Discord tells us of another one, we can only join for a move_to().
    _channel_is_gone: bool = False
    # A connect() is waiting for the connection.
    _connecting: bool = False
    # When connecting times out, on the clock of the event loop. It is missing until connect() is called.
    _deadline: Optional[float] = MISSING

    def __init__(
        self,
        voice_client: VoiceClient,
        *,
        hook: Optional[WebsocketHook] = None,
        binary_hook: Optional[BinaryWebsocketHook] = None,
    ) -> None:
        self.voice_client = voice_client
        self.hook = hook
        self.binary_hook = binary_hook

        self.timeout: float = 30.0
        self.reconnect: bool = True
        self.self_deaf: bool = False
        self.self_mute: bool = False
        self.token: Optional[str] = None
        self.session_id: Optional[str] = None
        self.endpoint: Optional[str] = None
        self.endpoint_ip: Optional[str] = None
        self.server_id: Optional[int] = None
        self.ip: Optional[str] = None
        self.port: Optional[int] = None
        self.voice_port: Optional[int] = None
        self.secret_key: List[int] = MISSING
        self.ssrc: int = MISSING
        self.mode: SupportedModes = MISSING
        self.socket: socket.socket = MISSING
        self.ws: DiscordVoiceWebSocket = MISSING
        # Shared with the player and receive extension. Never hold across an await.
        self.dave_lock = threading.RLock()
        # Changes on group reset/reinitialization, including in-place native reinit.
        # Readers compare this under dave_lock before retrying ciphertext.
        self.dave_session_generation: int = 0
        self.dave_session: Optional[davey.DaveSession] = None
        self.dave_protocol_version: int = 0
        self.dave_pending_transitions: Dict[int, int] = {}
        self.dave_downgraded: bool = False
        self.dave_known_user_ids: Set[int] = set()
        # The server may send it before there is a session, or while the session can't take it.
        self.dave_external_sender: Optional[bytes] = None

        self._state: ConnectionFlowState = ConnectionFlowState.disconnected
        self._expecting_disconnect: bool = False
        self._connected = threading.Event()
        self._state_waiters: Set[asyncio.Future[None]] = set()
        self._disconnected = asyncio.Event()
        self._runner: Optional[asyncio.Task] = None
        # What ended the connection attempt that connect() waits for.
        self._connect_error: Optional[Exception] = None
        self._events = VoiceEvents()
        # The channel move_to() last asked Discord for since we last left, or 0 if Discord may not have got that request.
        self._requested_channel_id: Optional[int] = None
        # The move_to() calls that are still waiting and the channels that they want, the latest last.
        self._moves: Dict[object, int] = {}
        # The one of them that our last join was for. If Discord ignores that join, the next one is for our own channel again.
        self._followed: Optional[object] = None
        self._socket_reader = SocketReader(self)
        self._socket_reader.start()

    @property
    def state(self) -> ConnectionFlowState:
        return self._state

    @state.setter
    def state(self, state: ConnectionFlowState) -> None:
        if state is not self._state:
            _log.debug('Connection state changed to %s', state.name)
        self._state = state
        self._wake_waiters()

        if state is ConnectionFlowState.connected:
            self._connected.set()
            self.voice_client._connection_ready()
        else:
            self._connected.clear()

    def _wake_waiters(self) -> None:
        for waiter in self._state_waiters:
            if not waiter.done():
                waiter.set_result(None)

    @property
    def guild(self) -> Guild:
        return self.voice_client.guild

    @property
    def user(self) -> ClientUser:
        return self.voice_client.user

    @property
    def supported_modes(self) -> Tuple[SupportedModes, ...]:
        return self.voice_client.supported_modes

    @property
    def self_voice_state(self) -> Optional[VoiceState]:
        me = self.guild.me
        return me and me.voice

    @property
    def max_dave_protocol_version(self) -> int:
        return davey.DAVE_PROTOCOL_VERSION if has_dave else 0

    @property
    def can_encrypt(self) -> bool:
        with self.dave_lock:
            return (
                self.dave_protocol_version != 0 and self.dave_session is not None and self._dave_has_key(self.dave_session)
            )

    @staticmethod
    def _dave_has_key(session: davey.DaveSession) -> bool:
        # Since davey 0.2.0 a ready session can be without a key.
        return getattr(session, 'can_encrypt', session.ready)

    def _prepare_transition(self, transition_id: int, protocol_version: int) -> None:
        """Get ready for a transition. Must be called with ``dave_lock`` held."""
        if transition_id != 0:
            self.dave_pending_transitions[transition_id] = protocol_version
        # davey before 0.2.0 installs the keys as soon as it processes a commit or welcome.
        if self.dave_session is not None and hasattr(self.dave_session, 'prepare_transition'):
            self.dave_session.prepare_transition(transition_id, protocol_version)

    def _reset_dave_state(self) -> None:
        with self.dave_lock:
            self.dave_session_generation += 1
            try:
                if self.dave_session is not None:
                    self.dave_session.reset()
            except Exception:
                _log.exception('Failed to reset DAVE session')
            finally:
                self.dave_session = None
                self.dave_protocol_version = 0
                self.dave_pending_transitions.clear()
                self.dave_downgraded = False
                self.dave_known_user_ids.clear()
                self.dave_external_sender = None

    def _log_dave_ready(self) -> None:
        with self.dave_lock:
            if self.can_encrypt and self.dave_session is not None:
                _log.info(
                    'DAVE group ready: epoch=%s, voice_privacy_code=%s',
                    self.dave_session.epoch,
                    self.dave_session.voice_privacy_code,
                )

    async def reinit_dave_session(self) -> None:
        with self.dave_lock:
            ws = self.ws
            channel = self.voice_client.channel
            if ws is MISSING or channel is None:
                _log.debug('Skipping DAVE reinitialization without a websocket or channel')
                return
            self.dave_session_generation += 1
            if self.dave_protocol_version > 0:
                if not has_dave:
                    raise RuntimeError('davey library needed in order to use E2EE voice')
                if self.dave_session is not None:
                    self.dave_session.reinit(self.dave_protocol_version, self.user.id, channel.id)
                else:
                    self.dave_session = davey.DaveSession(self.dave_protocol_version, self.user.id, channel.id)
                assert self.dave_session is not None
                if self.dave_external_sender is not None:
                    # davey refuses a new one while it's in a group, and then keeps the old one.
                    self.dave_session.set_external_sender(self.dave_external_sender)
                key_package = self.dave_session.get_serialized_key_package()
            else:
                if self.dave_session is not None:
                    self.dave_session.reset()
                    self.dave_session.set_passthrough_mode(True, 10)
                return
        await ws.send_binary(DiscordVoiceWebSocket.MLS_KEY_PACKAGE, key_package)

    async def _recover_from_invalid_commit(self, transition_id: int) -> None:
        payload = {
            'op': DiscordVoiceWebSocket.MLS_INVALID_COMMIT_WELCOME,
            'd': {
                'transition_id': transition_id,
            },
        }

        if self.ws is MISSING or self.voice_client.channel is None:
            return
        await self.ws.send_as_json(payload)
        await self.reinit_dave_session()

    async def _execute_transition(self, transition_id: int) -> bool:
        with self.dave_lock:
            _log.debug('Executing transition id %d', transition_id)
            if transition_id not in self.dave_pending_transitions:
                _log.warning("Received execute transition, but we don't have a pending transition for id %d", transition_id)
                return False

            protocol_version = self.dave_pending_transitions.pop(transition_id)
            if self.dave_session is not None and hasattr(self.dave_session, 'execute_transition'):
                self.dave_session.execute_transition(transition_id)
            self._transition_executed(protocol_version)
            _log.debug('Transition id %d executed', transition_id)
            self._log_dave_ready()
            return True

    def _transition_executed(self, protocol_version: int) -> None:
        with self.dave_lock:
            old_version = self.dave_protocol_version
            self.dave_protocol_version = protocol_version
            if protocol_version == 0 and hasattr(self.dave_session, 'execute_transition'):
                self.dave_session_generation += 1  # davey dropped the group.

            if old_version != self.dave_protocol_version and self.dave_protocol_version == 0:
                self.dave_downgraded = True
                _log.info('DAVE Session downgraded')
            elif self.dave_protocol_version > 0:
                # Always: a downgrade that was announced and never executed opened it too. This never extends it.
                if self.dave_session:
                    self.dave_session.set_passthrough_mode(False, 10)
                if self.dave_downgraded:
                    self.dave_downgraded = False
                    _log.info('DAVE Session upgraded')

    async def voice_state_update(self, data: GuildVoiceStatePayload) -> None:
        channel_id = data['channel_id']

        if not self.voice_client._state._is_gateway_session(self.guild.id, data['session_id']):
            # This is the ID of the session that joined. Discord may still have us in voice in an old one.
            _log.debug('Ignoring a voice_state_update of another gateway session.')
            return

        if self.voice_client._state._get_guild(self.guild.id) is None:
            # Client.clear() has emptied the cache, so nobody else updates this guild. It tells how we're muted when we join again.
            self.guild._update_voice_state(data, _get_as_snowflake(data, 'channel_id'))  # type: ignore

        if channel_id is None:
            if self.session_id is None:
                # Discord confirms our join before anything else, so an earlier client left.
                _log.debug('Ignoring a disconnect from before we joined.')
                return

            self._events.leave()
            self._disconnected.set()
            self._wake_waiters()

            # If we know we're going to get a voice_state_update where we have no channel due to
            # being in the reconnect or disconnect flow, we ignore it.  Otherwise, it probably wasn't from us.
            if self._expecting_disconnect:
                self._expecting_disconnect = False
            else:
                _log.debug('We were externally disconnected from voice.')
                await self.disconnect()

            return

        channel_id = int(channel_id)
        self.session_id = data['session_id']
        self._events.add_channel(channel_id)

        # Whatever we're doing, the next join has to be for the channel we're in now.
        moved = channel_id != self.voice_client.channel.id
        if moved:
            self._update_voice_channel(channel_id)

        # we got the event while connecting
        if self.state is ConnectionFlowState.set_guild_voice_state:
            self.state = ConnectionFlowState.got_voice_state_update

        elif self.state is ConnectionFlowState.got_voice_server_update:
            self.state = ConnectionFlowState.got_both_voice_updates

        elif self.state not in (ConnectionFlowState.connected, ConnectionFlowState.disconnected):
            if moved:
                # For some unfortunate reason we were moved during the connection flow
                _log.info('Handling channel move while connecting...')
                if self._events.balance < 0:
                    await self._start_over(ConnectionFlowState.got_voice_state_update)
                else:  # The new voice server came first.
                    await self._start_over(ConnectionFlowState.got_both_voice_updates)
            else:
                _log.debug('Ignoring unexpected voice_state_update event')

    async def voice_server_update(self, data: VoiceServerUpdatePayload) -> None:
        previous_token = self.token
        previous_server_id = self.server_id
        previous_endpoint = self.endpoint

        token = data['token']
        endpoint = data.get('endpoint')

        if token is None or endpoint is None:
            _log.warning(
                'Awaiting endpoint... This requires waiting. '
                'If timeout occurred considering raising the timeout and reconnecting.'
            )
            return

        self._events.add_server()
        self.token = token
        self.server_id = int(data['guild_id'])
        self.endpoint = endpoint
        if self.endpoint.startswith('wss://'):
            # Just in case, strip it off since we're going to add it later
            self.endpoint = self.endpoint[6:]

        # we got the event while connecting
        if self.state in (ConnectionFlowState.set_guild_voice_state, ConnectionFlowState.got_voice_state_update):
            # This gets set after READY is received
            self.endpoint_ip = MISSING
            self._create_socket()

            if self.state is ConnectionFlowState.set_guild_voice_state:
                self.state = ConnectionFlowState.got_voice_server_update
            else:
                self.state = ConnectionFlowState.got_both_voice_updates

        elif self.state is ConnectionFlowState.connected:
            _log.debug('Voice server update, closing old voice websocket')
            # Closing takes a while, and we may be connected to the new server by then.
            self.state = ConnectionFlowState.got_voice_server_update
            await self.ws.close(4014)

        elif self.state is not ConnectionFlowState.disconnected:
            # eventual consistency
            if previous_token == self.token and previous_server_id == self.server_id and previous_endpoint == self.endpoint:
                return

            _log.debug('Unexpected server update event, attempting to handle')

            # The channel hasn't changed, so there may be no voice_state_update to wait for.
            known = ConnectionFlowState.got_both_voice_updates
            await self._start_over(known if self.session_id else ConnectionFlowState.got_voice_server_update)

    async def _start_over(self, with_state: ConnectionFlowState) -> None:
        await self.soft_disconnect(with_state=with_state)
        # Closing the websocket takes a while. Meanwhile, we may have been disconnected, or moved again, or the gateway
        # session was replaced.
        if self._closed or self._connector or self._runner:
            return
        await self.connect(
            reconnect=self.reconnect,
            timeout=self.timeout,
            self_deaf=(self.self_voice_state or self).self_deaf,
            self_mute=(self.self_voice_state or self).self_mute,
            resume=False,
            wait=False,
        )
        if with_state is not ConnectionFlowState.got_voice_state_update:
            self._create_socket()  # Otherwise, the voice server's event does it.

    async def connect(
        self, *, reconnect: bool, timeout: float, self_deaf: bool, self_mute: bool, resume: bool, wait: bool = True
    ) -> None:
        if self._closed:
            raise ClientException('This voice client was disconnected. Connect to the channel again instead.')

        if self._connector:
            self._connector.cancel()
            self._connector = None

        if self._runner:
            self._runner.cancel()
            self._runner = None

        self.timeout = timeout
        self.reconnect = reconnect
        self.self_deaf = self_deaf
        self.self_mute = self_mute
        self._deadline = None if timeout is None else self.voice_client.loop.time() + timeout
        self._connector = self.voice_client.loop.create_task(
            self._wrap_connect(reconnect, timeout, self_deaf, self_mute, resume), name='Voice connector'
        )
        if not wait:
            return

        # Not for the connector itself, because another one takes over if we're moved meanwhile.
        self._connecting = True
        try:
            await self._wait_until(lambda: self._runner is not None or self._cleaned_up)
        except asyncio.CancelledError:
            # Nobody else will clean up.
            await self.disconnect()
            raise
        finally:
            self._connecting = False

        if self._cleaned_up:
            raise self._connect_error or ClientException('Disconnected from voice while connecting.')

    async def _wrap_connect(self, *args: Any) -> None:
        try:
            await self._connect(*args)
        except Exception as exc:
            if self.reconnect and not self._connecting and not self._is_final(exc):
                # We were moved, so this isn't the first connection and no connect() waits for it.
                _log.warning('Could not connect to voice after a move. Retrying...', exc_info=True)
                self._runner, self._connector = self._connector, None
                await self._reconnect_until_connected(ExponentialBackoff())
                await self._poll_voice_ws(True)
                return
            if isinstance(exc, asyncio.TimeoutError):
                _log.info('Timed out connecting to voice')
            else:
                _log.exception('Error connecting to voice... disconnecting')
            self._connect_error = exc
            await self.disconnect()

    async def _inner_connect(self, reconnect: bool, self_deaf: bool, self_mute: bool, resume: bool) -> None:
        for i in range(5):
            # A join that is for a move_to() waits for its turn first, because that call may give up meanwhile. connect() still
            # fails at once if the gateway is closed.
            joins = self.state is ConnectionFlowState.disconnected
            if i > 0 or self._out_of_voice or (joins and self._moves and self._gateway_is_open()):
                await self._wait_for_gateway()
            if not resume:
                self._reset_dave_state()
            _log.info('Starting voice handshake... (connection attempt %d)', i + 1)

            await self._voice_connect(self_deaf=self_deaf, self_mute=self_mute)

            await self._wait_for_state(ConnectionFlowState.got_both_voice_updates, ConnectionFlowState.disconnected)
            if self.state is ConnectionFlowState.disconnected:
                raise ClientException('Disconnected from voice while connecting.')

            _log.info('Voice handshake complete. Endpoint found: %s', self.endpoint)

            try:
                self.ws = await self._connect_websocket(resume)
                await self._handshake_websocket()
                break
            except (
                ConnectionClosed,
                ConnectionResetError,
            ) as exc:  # Which one depends on whether we were reading or sending
                if isinstance(exc, ConnectionResetError) and self.state is ConnectionFlowState.got_both_voice_updates:
                    raise  # The websocket hasn't even opened.
                # Give up after five attempts, or if we were disconnected from voice meanwhile.
                if not reconnect or i == 4 or self.state is ConnectionFlowState.disconnected or self._is_final(exc):
                    raise
                wait = 1 + i * 2.0
                _log.exception('Failed to connect to voice... Retrying in %ss...', wait)
                await self._wait_for_gateway()  # It has to send the leave.
                await self.disconnect(cleanup=False)
                await asyncio.sleep(wait)

    async def _connect(self, reconnect: bool, timeout: float, self_deaf: bool, self_mute: bool, resume: bool) -> None:
        _log.info('Connecting to voice...')

        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            async with time_limit(timeout):
                await self._inner_connect(reconnect=reconnect, self_deaf=self_deaf, self_mute=self_mute, resume=resume)
        except ConnectionClosed as exc:
            await self._wait_for_a_move(exc, None if timeout is None else timeout - (loop.time() - started))
            if self._connecting and self.reconnect and self._gateway_is_away():
                # This isn't Discord's last word. A new session would have taken us back.
                raise asyncio.TimeoutError() from exc
            raise
        except asyncio.TimeoutError:
            # Discord has ignored the leaves that it hasn't confirmed by now, because we weren't in voice.
            self._events.leaves.clear()
            raise
        _log.info('Voice connection complete.')

        if not self._runner:
            self._runner = self.voice_client.loop.create_task(self._poll_voice_ws(reconnect), name='Voice websocket poller')

    def _remember_flags(self) -> None:
        """Keep how we're muted and deafened. The guild only knows it until it hears that we left."""
        voice_state = self.self_voice_state
        if voice_state is not None:
            self.self_deaf = voice_state.self_deaf
            self.self_mute = voice_state.self_mute

    def session_lost(self) -> None:
        """The gateway session was replaced, and Discord took us out of voice with the old one."""
        self._out_of_voice = self._awaits_guild = True
        self._asked_to_join = False
        # What Discord still owed us in the old session won't come any more. Without a session ID, the next join counts the
        # events anew.
        self.session_id = None
        self._requested_channel_id = None
        self._expecting_disconnect = False
        if self._closed:
            self._disconnected.set()
            self._wake_waiters()
            return

        self._remember_flags()  # Our channel still belongs to the guild of the old session.

        previous = [task for task in (self._connector, self._runner) if task is not None and not task.done()]
        ws = self._let_go(ConnectionFlowState.disconnected)
        self._followed = None  # A move_to() that still waits gets another try.
        if self._deadline is MISSING:
            return  # Nobody has called connect() yet.

        loop, coro = self.voice_client.loop, self._start_over_in_new_session(previous, ws)
        if self._connecting:
            self._connector = loop.create_task(coro, name='Voice connector')
        else:
            self._runner = loop.create_task(coro, name='Voice websocket poller')

    async def new_session(self, guild: Optional[Guild]) -> None:
        """This follows session_lost() once Discord has sent the guild. It's None if the bot isn't in it any more."""
        self._awaits_guild = False
        channel = self.voice_client.channel
        if guild is None:
            channel = None
        elif not guild.unavailable or guild.member_count is not None:
            # Discord has sent it, though it may have become unavailable since then.
            channel = guild.get_channel(channel.id)
            if channel is not None:
                self._channel_is_gone = False
            elif any(guild.get_channel(channel_id) for channel_id in self._moves.values()):
                # We're about to leave it. But that move_to() can still give up, so its channel isn't ours yet.
                self._channel_is_gone = True
                channel = copy.copy(self.voice_client.channel)
                channel.guild = guild
        if channel is None:
            _log.info('The voice channel is gone, disconnecting from voice.')
            await self.disconnect()
            return

        self.voice_client.channel = channel  # type: ignore
        self._wake_waiters()

    async def _start_over_in_new_session(self, previous: List[asyncio.Task], ws: DiscordVoiceWebSocket) -> None:
        # Before Python 3.12, poll_event can lose a cancellation.
        while previous and (await asyncio.wait(previous, timeout=1.0))[1]:
            for task in previous:
                task.cancel()
        await self._close_websocket(ws)
        if not self.reconnect:
            _log.info('The gateway session was replaced, disconnecting from voice.')
            await self.disconnect()
            return

        _log.info('The gateway session was replaced, joining voice again.')
        if self._connecting:
            # Its timeout counts from the start.
            timeout = None if self._deadline is None else self._deadline - asyncio.get_running_loop().time()
            await self._wrap_connect(True, timeout, self.self_deaf, self.self_mute, False)
            return

        try:
            await self._wait_for_gateway()
            await self._connect(
                reconnect=True, timeout=self.timeout, self_deaf=self.self_deaf, self_mute=self.self_mute, resume=False
            )
        except Exception as exc:
            if self._is_final(exc):
                _log.warning(
                    'Discord refused to connect us to voice in the new gateway session. Disconnecting...', exc_info=True
                )
                await self.disconnect()
                return
            _log.warning('Could not join voice in the new gateway session. Retrying...', exc_info=True)
            await self._reconnect_until_connected(ExponentialBackoff())
        await self._poll_voice_ws(True)

    async def disconnect(self, *, force: bool = True, cleanup: bool = True, wait: bool = False) -> None:
        if cleanup:
            if self._closed:
                # Only the first call has something to do. Wait for it, so that connecting works afterwards.
                if wait and self._can_wait_for_events():
                    await self._wait_until(lambda: self._cleaned_up)
                elif wait and not self._cleaned_up and not self._inside_runner():
                    # The client closes. The first call, or what a kick has started, may still wait for its turn to send the
                    # leave or for the voice server to close. That mustn't keep the sockets and threads of this connection
                    # beyond the end of Client.close().
                    self._end_connection(cleanup=True)
                    await self._close_websocket(self.ws)
                return

            self._closed = True
            # They would bring us back.
            for task in (self._runner, self._connector):
                if task is not None and task is not asyncio.current_task():
                    task.cancel()

        try:
            try:
                await self._voice_disconnect()
            finally:
                # Sending the leave fails while the gateway is reconnecting.
                if self.ws:
                    await self.ws.close()
        except Exception:
            _log.debug('Ignoring exception disconnecting from voice', exc_info=True)
            # Discord can't confirm a leave it never got.
            wait = False
        except asyncio.CancelledError:
            wait = False
            raise
        finally:
            try:
                self._end_connection(cleanup=cleanup)

                # Skip this part if the client isn't registered anymore, because then it won't be told. Discord only
                # confirms a leave if we're in voice.
                if (
                    wait
                    and self._asked_to_join
                    and self._can_wait_for_events()
                    and self.guild.voice_client is self.voice_client
                ):
                    # Wait for the voice_state_update event confirming the bot left the voice channel.
                    # This prevents a race condition caused by disconnecting and immediately connecting again.
                    # The new VoiceConnectionState object receives the voice_state_update event containing channel=None while still
                    # connecting leaving it in a bad state.  Since there's no nice way to transfer state to the new one, we have to do this.
                    try:
                        # Without a timeout for connecting, this has the usual one. Discord may have nothing to confirm.
                        await self._wait_until(
                            self._disconnected.is_set, timeout=30.0 if self.timeout is None else self.timeout
                        )
                    except asyncio.TimeoutError:
                        _log.debug('Timed out waiting for voice disconnection confirmation')
            finally:
                if cleanup:
                    try:
                        self.voice_client.cleanup()
                    finally:
                        self._cleaned_up = True
                        self._wake_waiters()

    def _end_connection(self, *, cleanup: bool) -> None:
        """Ends everything of the connection but its websocket. It can be called twice."""
        # Before the reset: a reset state looks like an unencrypted call to the player.
        self.state = ConnectionFlowState.disconnected
        if cleanup:
            self._reset_dave_state()
        self._socket_reader.pause()

        # Stop threads before we unlock waiters so they end properly
        if cleanup:
            self._socket_reader.stop()
            self.voice_client.stop()

        # Flip the connected event to unlock any waiters
        self._connected.set()
        self._connected.clear()

        if self.socket:
            self.socket.close()

        self.ip = MISSING
        self.port = MISSING

    def _can_wait_for_events(self) -> bool:
        # The poll loop task would hold itself up. When the client closes, nobody may be reading the gateway.
        return not self._inside_runner() and not self.voice_client.client.is_closed()

    async def soft_disconnect(self, *, with_state: ConnectionFlowState = ConnectionFlowState.got_both_voice_updates) -> None:
        _log.debug('Soft disconnecting from voice')
        await self._close_websocket(self._let_go(with_state))

    def _let_go(self, with_state: ConnectionFlowState) -> DiscordVoiceWebSocket:
        # Stop the websocket reader because closing the websocket will trigger an unwanted reconnect
        if self._runner:
            self._runner.cancel()
            self._runner = None
        if self._connector and self._connector is not asyncio.current_task():
            self._connector.cancel()
            self._connector = None

        # A move sends two events, and the second can arrive while the websocket is closing. So everything
        # it relies on has to be in place first.
        ws = self.ws
        self._socket_reader.pause()
        if self.socket:
            self.socket.close()
        self.ip = MISSING
        self.port = MISSING
        self.state = with_state
        return ws

    async def _close_websocket(self, ws: DiscordVoiceWebSocket) -> None:
        try:
            if ws:
                await ws.close()
        except Exception:
            _log.debug('Ignoring exception soft disconnecting from voice', exc_info=True)

    async def move_to(self, channel: Optional[abc.Snowflake], timeout: Optional[float]) -> None:
        if channel is None:
            # This function should only be called externally so its ok to wait for the disconnect.
            await self.disconnect(wait=True)
            return

        # Otherwise, an earlier move of ours may still be on its way.
        if self.is_connected() and self._requested_channel_id in (None, self.voice_client.channel.id):
            if self._connected_to(channel):
                self._moves.clear()  # This one is the latest now, and it's done.
                return
            if channel.id != self.voice_client.channel.id:
                # Nothing of ours is on its way, so these servers came without a new channel.
                self._events.note_server_changes()

        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        move = object()
        self._moves[move] = channel.id
        try:
            # Otherwise the next join takes us there. If we went ahead of it, it would change nothing and get no server.
            if self.state is not ConnectionFlowState.disconnected:
                # Discord answers as it does when somebody else moves us, so that's how we follow. Until then we stay
                # connected. If our own join still waits for its turn to be sent, this comes after it, and would join for us.
                self._asked_to_join = True
                self._requested_channel_id = channel.id
                try:
                    # If we send too much, the request waits for up to a minute before it goes out.
                    async with time_limit(timeout):
                        await self.voice_client.channel.guild.change_voice_state(channel=channel)
                except BaseException:
                    self._requested_channel_id = 0
                    raise
            left = None if deadline is None else deadline - loop.time()
            await self._wait_until(lambda: self._closed or self._connected_to(channel), timeout=left)
            if move in self._moves:
                # We are where this call wanted to go, so the earlier ones don't count any more.
                moves = list(self._moves)
                for earlier in moves[: moves.index(move)]:
                    del self._moves[earlier]
        finally:
            self._moves.pop(move, None)
        if self._closed:
            raise ClientException('Disconnected from voice while moving.')

    def _connected_to(self, channel: abc.Snowflake) -> bool:
        # We hear of the channel and of its voice server separately, and stay connected to the old one meanwhile.
        return (
            self.is_connected()
            and self.voice_client.channel.id == channel.id
            and self._events.balance >= self._events.server_changes
        )

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._connected.wait(timeout)

    async def wait_async(self, timeout: Optional[float] = None) -> None:
        await self._wait_for_state(ConnectionFlowState.connected, timeout=timeout)

    def is_connected(self) -> bool:
        return self.state is ConnectionFlowState.connected

    def send_packet(self, packet: bytes) -> None:
        self.socket.sendall(packet)

    def add_socket_listener(self, callback: SocketReaderCallback) -> None:
        _log.debug('Registering socket listener callback %s', callback)
        self._socket_reader.register(callback)

    def remove_socket_listener(self, callback: SocketReaderCallback) -> None:
        _log.debug('Unregistering socket listener callback %s', callback)
        self._socket_reader.unregister(callback)

    def _inside_runner(self) -> bool:
        return self._runner is not None and asyncio.current_task() == self._runner

    async def _wait_for_state(
        self, state: ConnectionFlowState, *other_states: ConnectionFlowState, timeout: Optional[float] = None
    ) -> None:
        states = (state, *other_states)
        await self._wait_until(lambda: self.state in states, timeout=timeout)

    async def _wait_until(self, predicate: Callable[[], bool], *, timeout: Optional[float] = None) -> None:
        # asyncio.wait_for would do, but before Python 3.12 it can lose a cancellation.
        loop = asyncio.get_running_loop()
        expired = asyncio.Event()

        def expire() -> None:
            expired.set()
            self._wake_waiters()

        timer = None if timeout is None else loop.call_later(timeout, expire)
        try:
            while not predicate():
                if expired.is_set():
                    raise asyncio.TimeoutError()
                # Registered before anything else can run, so a change can't slip past unseen.
                waiter = loop.create_future()
                self._state_waiters.add(waiter)
                try:
                    await waiter
                finally:
                    self._state_waiters.discard(waiter)
        finally:
            if timer is not None:
                timer.cancel()

    async def _voice_connect(self, *, self_deaf: bool = False, self_mute: bool = False) -> None:
        if self.state is not ConnectionFlowState.disconnected:
            # We were moved, so we're in voice already. Joining again could undo another move that is on its way.
            return
        guild, channel = self.guild, self.voice_client.channel
        moves = list(self._moves)
        if self._channel_is_gone:
            moves = [move for move in moves if guild.get_channel(self._moves[move])]
            if not moves:
                _log.info('The voice channel is gone, disconnecting from voice.')
                await self.disconnect()
                return
        move = moves[-1] if moves else None
        # Discord may still have us in voice in the old session. A join is enough then: it brings a voice server, also in the
        # same channel. Discord ignores a leave by the new session.
        if self.session_id is None:
            # We haven't been in voice yet, so whatever came was for an earlier client.
            self._events = VoiceEvents()
        # The answer can arrive before sending the join returns.
        self._events.ask_to_join()
        self._out_of_voice = False
        self.state = ConnectionFlowState.set_guild_voice_state
        if move is not None and (move is not self._followed or self._channel_is_gone):
            # Our leave may have gone out after the request of a move_to() that still waits, and this join would undo that.
            # But only once: Discord ignores it if we can't enter the channel, and we would stay out of voice. If Discord has
            # answered, that's our own channel by now. Without a channel of our own, there's nowhere else to go.
            channel = Object(self._moves[move])

        def written() -> None:
            self._asked_to_join = True
            self._followed = move

        # If we send too much, it can take a minute until it goes out, and the timeout for connecting can come first.
        before_write.set(written)
        try:
            await guild.change_voice_state(channel=channel, self_deaf=self_deaf, self_mute=self_mute)
        except Exception:
            self._events.join_failed()
            raise
        finally:
            before_write.set(None)
        written()  # In case something else has sent it.

    def _gateway_is_open(self) -> bool:
        ws = self._gateway()
        return ws is not None and ws.open

    def _gateway_is_away(self) -> bool:
        return self.voice_client._state._is_gateway_away(self.guild.id)

    def _waits_for_gateway(self) -> bool:
        # A connect() has a timeout of its own.
        return self.reconnect and not self._connecting and self._gateway_is_away()

    async def _wait_for_gateway(self) -> None:
        """Wait until we can join, and what we send next goes out at once. A join from before new_session() would be for the
        guild of the old session."""
        while not self._closed:
            if self._awaits_guild:
                await self._wait_until(lambda: self._closed or not self._awaits_guild)
            elif self._gateway_is_away():
                await asyncio.sleep(0.5)  # Nothing tells us when it's back.
            elif self._gateway().has_reserved_send():
                return
            else:
                await self._wait_in_line()
        raise ClientException('Disconnected from voice while connecting.')

    async def _wait_in_line(self) -> None:
        """Wait for our turn among everything that the library sends, or until this gateway connection ends."""
        # If we send too much, a join has to wait. With many calls, that can be longer than the timeout for connecting, and
        # trying again sends even more. Looking now and then whether there is room isn't enough: others may always be faster.
        ws = self._gateway()
        turn = asyncio.create_task(ws.reserve_send())
        try:
            # The next connection has a limit of its own.
            while not turn.done() and ws is self._gateway() and not self._gateway_is_away():
                await asyncio.wait([turn], timeout=0.5)
            if turn.done():
                reserved_send.set(turn.result())
        finally:
            turn.cancel()

    def _gateway(self) -> DiscordWebSocket:
        return self.voice_client._state._get_websocket(self.guild.id)

    async def _voice_disconnect(self) -> None:
        _log.info(
            'The voice handshake is being terminated for Channel ID %s (Guild ID %s)',
            self.voice_client.channel.id,
            self.voice_client.guild.id,
        )
        self.state = ConnectionFlowState.disconnected
        # Discord has handled our earlier moves by the time it handles the next join.
        self._requested_channel_id = None
        if not self._asked_to_join:
            return  # Discord ignores a leave by a session that didn't join.
        # The answer can arrive before sending this returns.
        self._events.ask_to_leave()
        self._expecting_disconnect = True
        self._disconnected.clear()
        try:
            await self.voice_client.channel.guild.change_voice_state(channel=None)
        except BaseException:
            self._expecting_disconnect = False
            raise

    async def _connect_websocket(self, resume: bool) -> DiscordVoiceWebSocket:
        seq_ack = -1
        # A new session numbers its messages anew.
        if resume and self.ws is not MISSING:
            seq_ack = self.ws.seq_ack
        ws = await DiscordVoiceWebSocket.from_connection_state(
            self, resume=resume, hook=self.hook, binary_hook=self.binary_hook, seq_ack=seq_ack
        )
        self.state = ConnectionFlowState.websocket_connected
        return ws

    async def _handshake_websocket(self) -> None:
        while not self.ip:
            await self.ws.poll_event()
        self.state = ConnectionFlowState.got_ip_discovery
        while self.ws.secret_key is None:
            await self.ws.poll_event()
        if self._closed:
            raise ClientException('Disconnected from voice while connecting.')
        # Reconnecting leaves voice first. Having heard about that mustn't make the next close look like a kick.
        self._disconnected.clear()
        self._expecting_disconnect = False
        self._connected_at = time.monotonic()
        self.state = ConnectionFlowState.connected

    def _create_socket(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # The reader may be just about to read from the previous one, and takes whichever is there.
        sock.setblocking(False)
        self.socket = sock
        self._socket_reader.resume()

    async def _poll_voice_ws(self, reconnect: bool) -> None:
        backoff = ExponentialBackoff()
        while not self._closed:
            try:
                await self.ws.poll_event()
            except asyncio.CancelledError:
                return
            except (ConnectionClosed, asyncio.TimeoutError) as exc:
                if backoff._has_worked(time.monotonic() - self._connected_at):
                    backoff._reset()
                if isinstance(exc, ConnectionClosed):
                    # The following close codes are undocumented so I will document them here.
                    # 1000 - normal closure (obviously)
                    # 4014 - we were externally disconnected (voice channel deleted, we were moved, etc)
                    # 4015 - voice server has crashed, we should reconnect
                    # 4021 - rate limited, we should not reconnect
                    # 4022 - call terminated, similar to 4014
                    # When reconnecting, the last three have the same meaning: see _is_final.
                    if exc.code == 1000:
                        # Don't call disconnect a second time if the websocket closed from a disconnect call
                        if not self._expecting_disconnect:
                            _log.info('Disconnecting from voice normally, close code %d.', exc.code)
                            await self.disconnect()
                        break

                    if exc.code in DISCONNECTED:
                        # We were disconnected by discord
                        # This condition is a race between the main ws event and the voice ws closing
                        if self._disconnected.is_set():
                            _log.info('Disconnected from voice by discord, close code %d.', exc.code)
                            await self.disconnect()
                            break

                        # We may have been moved to a different channel
                        _log.info('Disconnected from voice by force... potentially reconnecting.')
                        if not await self._wait_for_new_server():
                            _log.info('Reconnect was unsuccessful, disconnecting from voice normally...')
                            # Don't bother to disconnect if already disconnected
                            if self.state is not ConnectionFlowState.disconnected:
                                await self.disconnect()
                            break
                        try:
                            await self._follow_to_new_server()
                        except Exception as refusal:
                            _log.exception('Could not connect to the new voice server')
                            if self._is_final(refusal):
                                await self.disconnect()
                                break
                        else:
                            continue

                    if exc.code == RATE_LIMITED:
                        _log.warning('We are being ratelimited while trying to connect to voice. Disconnecting...')
                        if self.state is not ConnectionFlowState.disconnected:
                            await self.disconnect()
                        break

                    _log.debug('Not handling close code %s (%s)', exc.code, exc.reason or 'no reason')

                if not reconnect:
                    await self.disconnect()
                    raise

                _log.exception('Disconnected from voice... Reconnecting.')
                await self._reconnect_until_connected(backoff)
            except Exception:
                _log.exception('Unexpected voice websocket error; continuing polling')
                await asyncio.sleep(1.0)

    async def _reconnect_until_connected(self, backoff: ExponentialBackoff) -> None:
        while not self._closed:
            retry = backoff.delay()
            _log.info('Reconnecting to voice in %.2fs.', retry)
            await asyncio.sleep(retry)
            await self._wait_for_gateway()
            self._remember_flags()
            await self.disconnect(cleanup=False)
            if not self._gateway_is_away():
                # The leave may have been the last that we may send for now. But if the gateway is gone, the leave may be
                # lost. The join fails as well then, and we try both again. A join alone would bring no voice server.
                await self._wait_for_gateway()
            try:
                await self._connect(
                    reconnect=True,
                    timeout=self.timeout,
                    self_deaf=(self.self_voice_state or self).self_deaf,
                    self_mute=(self.self_voice_state or self).self_mute,
                    resume=False,
                )
            except Exception as exc:
                if self._is_final(exc):
                    _log.warning('Discord refused to connect us to voice again. Disconnecting...', exc_info=True)
                    await self.disconnect()
                    return
                # The voice server or the gateway can be unreachable for a while. Polling the closed
                # websocket instead would look like a normal closure and end the reconnecting.
                _log.warning('Could not connect to voice... Retrying...', exc_info=True)
            else:
                return

    @staticmethod
    def _is_final(exc: Exception) -> bool:
        """Whether Discord closed a websocket with a code that forbids reconnecting."""
        return isinstance(exc, ConnectionClosed) and (exc.code == RATE_LIMITED or exc.code in DISCONNECTED)

    async def _wait_for_a_move(self, refusal: ConnectionClosed, timeout: Optional[float]) -> None:
        """If the handshake may have been refused because we were moved, wait for the events of the move.

        They start the connection over, which cancels the current task.
        """
        if refusal.code in DISCONNECTED:
            _log.info('Voice handshake refused, close code %d. Waiting for a possible move.', refusal.code)
            await self._wait_for_news(ConnectionFlowState.disconnected, timeout=timeout)

    async def _wait_for_new_server(self) -> bool:
        return (
            await self._wait_for_news(
                ConnectionFlowState.got_voice_server_update,
                ConnectionFlowState.got_both_voice_updates,
                ConnectionFlowState.disconnected,
                timeout=self.timeout,
            )
            and self.state is not ConnectionFlowState.disconnected
        )

    async def _wait_for_news(self, *states: ConnectionFlowState, timeout: Optional[float]) -> bool:
        while True:
            try:
                # Without a timeout for connecting, this has the usual one. There may be no news.
                await self._wait_for_state(*states, timeout=30.0 if timeout is None else timeout)
                return True
            except asyncio.TimeoutError:
                # While the gateway is away, none can come. A new session starts us over.
                if not self._waits_for_gateway():
                    return False
                timeout = self.timeout

    async def _follow_to_new_server(self) -> None:
        previous_ws = self.ws
        try:
            # A channel move starts a fresh connection.
            self._reset_dave_state()
            # A voice server that doesn't answer, or a lost UDP packet, would otherwise hold us up.
            async with time_limit(self.timeout):
                self.ws = await self._connect_websocket(False)
                await self._handshake_websocket()
        except ConnectionClosed as exc:
            await self._wait_for_a_move(exc, self.timeout)
            raise
        finally:
            await previous_ws.close()

    def _update_voice_channel(self, channel_id: int) -> None:
        channel = self.guild.get_channel(channel_id)
        if channel is None:
            # It isn't cached, for example because the guild was fetched. We still need its ID and its guild.
            channel = copy.copy(self.voice_client.channel)
            channel.id = channel_id
        self.voice_client.channel = channel  # type: ignore
        self._channel_is_gone = False
        self._wake_waiters()
