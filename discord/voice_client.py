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
import struct
import sys
import threading
from typing import Any, Callable, List, Optional, TYPE_CHECKING, Tuple, Union

from . import opus
from .gateway import *
from .errors import ClientException, _VoiceNotConnected
from .player import AudioPlayer, AudioSource
from .utils import MISSING
from .voice_state import VoiceConnectionState, has_dave

if TYPE_CHECKING:
    from .gateway import DiscordVoiceWebSocket
    from .client import Client
    from .guild import Guild
    from .state import ConnectionState
    from .user import ClientUser
    from .opus import Encoder, APPLICATION_CTL, BAND_CTL, SIGNAL_CTL
    from .channel import StageChannel, VoiceChannel
    from . import abc

    from .types.voice import (
        GuildVoiceState as GuildVoiceStatePayload,
        VoiceState as VoiceStatePayload,
        VoiceServerUpdate as VoiceServerUpdatePayload,
        SupportedModes,
    )

    VocalGuildChannel = Union[VoiceChannel, StageChannel]


has_nacl: bool

try:
    import nacl.secret  # type: ignore
    import nacl.utils  # type: ignore

    has_nacl = True
except ImportError:
    has_nacl = False

__all__ = (
    'VoiceProtocol',
    'VoiceClient',
)


_log = logging.getLogger(__name__)

if not getattr(sys, '_is_gil_enabled', lambda: True)():
    _log.warning('DAVE voice is unvalidated on free-threaded Python; use a GIL-enabled build')


class VoiceProtocol:
    """A class that represents the Discord voice protocol.

    This is an abstract class. The library provides a concrete implementation
    under :class:`VoiceClient`.

    This class allows you to implement a protocol to allow for an external
    method of sending voice, such as Lavalink_ or a native library implementation.

    These classes are passed to :meth:`abc.Connectable.connect <VoiceChannel.connect>`.

    .. _Lavalink: https://github.com/freyacodes/Lavalink

    Parameters
    ------------
    client: :class:`Client`
        The client (or its subclasses) that started the connection request.
    channel: :class:`abc.Connectable`
        The voice channel that is being connected to.
    """

    def __init__(self, client: Client, channel: abc.Connectable) -> None:
        self.client: Client = client
        self.channel: abc.Connectable = channel

    async def on_voice_state_update(self, data: GuildVoiceStatePayload, /) -> None:
        """|coro|

        An abstract method that is called when the client's voice state
        has changed. This corresponds to ``VOICE_STATE_UPDATE``.

        .. warning::

            This method is not the same as the event. See: :func:`on_voice_state_update`

        Parameters
        ------------
        data: :class:`dict`
            The raw :ddocs:`voice state payload <resources/voice#voice-state-object>`.
        """
        raise NotImplementedError

    async def on_voice_server_update(self, data: VoiceServerUpdatePayload, /) -> None:
        """|coro|

        An abstract method that is called when initially connecting to voice.
        This corresponds to ``VOICE_SERVER_UPDATE``.

        Parameters
        ------------
        data: :class:`dict`
            The raw :ddocs:`voice server update payload <topics/gateway-events#voice-server-update>`.
        """
        raise NotImplementedError

    async def connect(self, *, timeout: float, reconnect: bool, self_deaf: bool = False, self_mute: bool = False) -> None:
        """|coro|

        An abstract method called when the client initiates the connection request.

        When a connection is requested initially, the library calls the constructor
        under ``__init__`` and then calls :meth:`connect`. If :meth:`connect` fails at
        some point then :meth:`disconnect` is called.

        Within this method, to start the voice connection flow it is recommended to
        use :meth:`Guild.change_voice_state` to start the flow. After which,
        :meth:`on_voice_server_update` and :meth:`on_voice_state_update` will be called.
        The order that these two are called is unspecified.

        Parameters
        ------------
        timeout: :class:`float`
            The timeout for the connection.
        reconnect: :class:`bool`
            Whether reconnection is expected.
        self_mute: :class:`bool`
            Indicates if the client should be self-muted.

            .. versionadded:: 2.0
        self_deaf: :class:`bool`
            Indicates if the client should be self-deafened.

            .. versionadded:: 2.0
        """
        raise NotImplementedError

    async def disconnect(self, *, force: bool) -> None:
        """|coro|

        An abstract method called when the client terminates the connection.

        See :meth:`cleanup`.

        Parameters
        ------------
        force: :class:`bool`
            Whether the disconnection was forced.
        """
        raise NotImplementedError

    def cleanup(self) -> None:
        """This method *must* be called to ensure proper clean-up during a disconnect.

        It is advisable to call this from within :meth:`disconnect` when you are
        completely done with the voice protocol instance.

        This method removes it from the internal state cache that keeps track of
        currently alive voice clients. Failure to clean-up will cause subsequent
        connections to report that it's still connected.
        """
        self.client._connection._forget_voice_client(self)

    def _on_own_state(self, data: GuildVoiceStatePayload, /) -> None:
        # How Discord has the bot in voice, from an event or from the guild. on_voice_state_update() runs later, in a task.
        pass

    def _on_session_lost(self) -> None:
        # The gateway session was replaced. _on_new_session follows once Discord has sent the guild.
        pass

    async def _on_new_session(self, guild_id: int, guild: Optional[Guild], /) -> None:
        # The gateway session was replaced, and the bot left voice with the old one. No event says so, so this makes
        # the one that Discord sends when the bot leaves. The guild is None if the bot isn't in it any more.
        user_id: int = self.client._connection.self_id  # type: ignore # It's known after READY
        if guild is not None and guild._voice_state_for(user_id) is not None:
            return

        old_guild: Optional[Guild] = getattr(self.channel, 'guild', None)
        old = old_guild and old_guild._voice_state_for(user_id)
        data: VoiceStatePayload = {
            'guild_id': str(guild_id),
            'channel_id': None,
            'user_id': str(user_id),
            'session_id': (old and old.session_id) or '',
            'deaf': bool(old and old.deaf),
            'mute': bool(old and old.mute),
            'self_deaf': bool(old and old.self_deaf),
            'self_mute': bool(old and old.self_mute),
            'self_video': False,
            'suppress': False,
        }
        await self.on_voice_state_update(data)  # type: ignore # It's typed as if there always were a channel


class VoiceClient(VoiceProtocol):
    """Represents a Discord voice connection.

    You do not create these, you typically get them from
    e.g. :meth:`VoiceChannel.connect`.

    Warning
    --------
    In order to use PCM based AudioSources, you must have the opus library
    installed on your system and loaded through :func:`opus.load_opus`.
    Otherwise, your AudioSources must be opus encoded (e.g. using :class:`FFmpegOpusAudio`)
    or the library will not be able to transmit audio.

    Attributes
    -----------
    session_id: :class:`str`
        The voice connection session ID.
    token: :class:`str`
        The voice connection token.
    endpoint: :class:`str`
        The endpoint we are connecting to.
    channel: Union[:class:`VoiceChannel`, :class:`StageChannel`]
        The voice channel connected to.
    """

    channel: VocalGuildChannel

    def __init__(self, client: Client, channel: abc.Connectable) -> None:
        if not has_nacl:
            raise RuntimeError('PyNaCl library needed in order to use voice')
        if not has_dave:
            raise RuntimeError('davey library needed in order to use voice')

        super().__init__(client, channel)
        state = client._connection
        self.server_id: int = MISSING
        self.socket = MISSING
        self.loop: asyncio.AbstractEventLoop = state.loop
        self._state: ConnectionState = state

        self.sequence: int = 0
        self.timestamp: int = 0
        self._player: Optional[AudioPlayer] = None
        # Guards _player and its state. Notified when the player is stopped and when the connection is up.
        self._player_lock: threading.Condition = threading.Condition()
        # Held while a player sends: a stopped one may still be sending when the next one starts.
        self._send_lock: threading.RLock = threading.RLock()
        self.encoder: Encoder = MISSING
        self._incr_nonce: int = 0
        self._dave_frames_dropped: int = 0
        self._dave_waiting_for_ready: bool = False

        self._connection: VoiceConnectionState = self.create_connection_state()

    warn_nacl: bool = not has_nacl
    warn_dave: bool = not has_dave
    supported_modes: Tuple[SupportedModes, ...] = (
        'aead_xchacha20_poly1305_rtpsize',
        'xsalsa20_poly1305_lite',
        'xsalsa20_poly1305_suffix',
        'xsalsa20_poly1305',
    )

    @property
    def guild(self) -> Guild:
        """:class:`Guild`: The guild we're connected to."""
        return self.channel.guild

    @property
    def user(self) -> ClientUser:
        """:class:`ClientUser`: The user connected to voice (i.e. ourselves)."""
        return self._state.user  # type: ignore

    @property
    def session_id(self) -> Optional[str]:
        return self._connection.session_id

    @property
    def token(self) -> Optional[str]:
        return self._connection.token

    @property
    def endpoint(self) -> Optional[str]:
        return self._connection.endpoint

    @property
    def ssrc(self) -> int:
        return self._connection.ssrc

    @property
    def mode(self) -> SupportedModes:
        return self._connection.mode

    @property
    def secret_key(self) -> List[int]:
        return self._connection.secret_key

    @property
    def ws(self) -> DiscordVoiceWebSocket:
        return self._connection.ws

    @property
    def timeout(self) -> float:
        return self._connection.timeout

    @property
    def voice_privacy_code(self) -> Optional[str]:
        """:class:`str`: Get the voice privacy code of this E2EE session's group.

        A new privacy code is created and cached each time a new transition is executed.
        This can be None if there is no active DAVE session happening.

        .. versionadded:: 2.7
        """
        with self.dave_lock:
            return self._connection.dave_session.voice_privacy_code if self._connection.dave_session else None

    @property
    def dave_protocol_version(self) -> int:
        """:class:`int`: The negotiated DAVE version, or ``0`` for plaintext.

        .. versionadded:: 2.8
        """
        with self.dave_lock:
            return self._connection.dave_protocol_version

    @property
    def dave_ready(self) -> bool:
        """:class:`bool`: Whether the negotiated DAVE session can encrypt audio.

        This is false for version 0, before the group is ready, and after cleanup.

        .. versionadded:: 2.8
        """
        return self._connection.can_encrypt

    @property
    def dave_epoch(self) -> Optional[int]:
        """Optional[:class:`int`]: The current MLS epoch, or ``None`` without a group.

        .. versionadded:: 2.8
        """
        with self.dave_lock:
            session = self._connection.dave_session
            return session.epoch if session is not None else None

    def get_dave_verification_code(self, user_id: int) -> Optional[str]:
        """Get a participant's verification code, or ``None`` when DAVE is not ready.

        .. versionadded:: 2.8

        Parameters
        ----------
        user_id: :class:`int`
            The participant's Discord user ID.

        Raises
        -------
        ValueError
            The participant is not in the current group or the native lookup fails.

        Returns
        -------
        Optional[:class:`str`]
            The verification code for the current group.
        """
        with self.dave_lock:
            session = self._connection.dave_session
            if not self._connection.can_encrypt or session is None:
                return None
            return session.get_verification_code(user_id)

    @property
    def dave_lock(self) -> threading.RLock:
        """The shared lock for accessing the DAVE session from another thread.

        Hold it while reading the session reference and calling native methods.
        Release it before awaiting, performing I/O, or invoking callbacks.

        .. versionadded:: 2.8
        """
        return self._connection.dave_lock

    # DAVE lifecycle callbacks. These are no-ops that exist to be overridden, and
    # are called synchronously on the event loop thread as the handshake proceeds.

    def _dave_state_changed(self, reason: str) -> None:
        """Called synchronously after a binary voice frame and its hook are processed.

        ``reason`` is ``binary_op_<opcode>``. Overrides should inspect the current
        session, since processing may have failed or triggered recovery.
        """

    def on_dave_transition_prepared(self, transition_id: int, protocol_version: int) -> None:
        """Called when the voice server asks us to prepare for a DAVE transition.

        .. versionadded:: 2.8
        """

    def on_dave_transition_executed(self, transition_id: int, protocol_version: int) -> None:
        """Called after a DAVE transition has been executed.

        ``protocol_version`` is the version in effect after the transition.

        .. versionadded:: 2.8
        """

    def on_dave_epoch_prepared(self, epoch: int, protocol_version: int) -> None:
        """Called when the voice server announces a new DAVE epoch.

        An epoch of ``1`` means a new MLS group is being created.

        .. versionadded:: 2.8
        """

    def checked_add(self, attr: str, value: int, limit: int) -> None:
        val = getattr(self, attr)
        if val + value > limit:
            setattr(self, attr, 0)
        else:
            setattr(self, attr, val + value)

    # connection related

    def create_connection_state(self) -> VoiceConnectionState:
        return VoiceConnectionState(self)

    async def on_voice_state_update(self, data: GuildVoiceStatePayload) -> None:
        await self._connection.voice_state_update(data)

    async def on_voice_server_update(self, data: VoiceServerUpdatePayload) -> None:
        await self._connection.voice_server_update(data)

    def _uses_our_connection(self) -> bool:
        # A subclass can bring its own connection, and skip our __init__ or keep something else there.
        return isinstance(getattr(self, '_connection', None), VoiceConnectionState)

    def _on_own_state(self, data: GuildVoiceStatePayload, /) -> None:
        if self._uses_our_connection():
            self._connection.remember_flags(data)

    def _on_session_lost(self) -> None:
        if self._uses_our_connection():
            self._connection.session_lost()

    async def _on_new_session(self, guild_id: int, guild: Optional[Guild], /) -> None:
        if not self._uses_our_connection():
            return await super()._on_new_session(guild_id, guild)
        await self._connection.new_session(guild)

    async def connect(self, *, reconnect: bool, timeout: float, self_deaf: bool = False, self_mute: bool = False) -> None:
        await self._connection.connect(
            reconnect=reconnect, timeout=timeout, self_deaf=self_deaf, self_mute=self_mute, resume=False
        )

    def wait_until_connected(self, timeout: Optional[float] = 30.0) -> bool:
        self._connection.wait(timeout)
        return self._connection.is_connected()

    @property
    def latency(self) -> float:
        """:class:`float`: Latency between a HEARTBEAT and a HEARTBEAT_ACK in seconds.

        This could be referred to as the Discord Voice WebSocket latency and is
        an analogue of user's voice latencies as seen in the Discord client.

        .. versionadded:: 1.4
        """
        ws = self._connection.ws
        return float('inf') if not ws else ws.latency

    @property
    def average_latency(self) -> float:
        """:class:`float`: Average of most recent 20 HEARTBEAT latencies in seconds.

        .. versionadded:: 1.4
        """
        ws = self._connection.ws
        return float('inf') if not ws else ws.average_latency

    async def disconnect(self, *, force: bool = False) -> None:
        """|coro|

        Disconnects this voice client from voice, also while it's still connecting or reconnecting.
        Afterwards, connecting to the channel again needs a new voice client.

        Parameters
        -----------
        force: :class:`bool`
            This has no effect.
        """
        self.stop()
        await self._connection.disconnect(force=force, wait=True)
        self.cleanup()

    async def move_to(self, channel: Optional[abc.Snowflake], *, timeout: Optional[float] = 30.0) -> None:
        """|coro|

        Moves you to a different voice channel. This keeps your self-mute and self-deafen settings, but it
        can undo a change of them from right before that Discord hasn't confirmed yet.

        If this times out or is cancelled, the move can still happen if Discord already has
        the request. Otherwise it is withdrawn, and this call doesn't move you later. There is
        one exception: if the old channel is missing after a new login, the client may already
        have taken this channel as its own, because it has no other to come back to.

        If you aren't allowed to connect to the channel, you stay in the old one, and this waits
        until the timeout. If the channel is full and you can't exceed its user limit, Discord
        disconnects you from voice. If you aren't in voice at that moment, for example because
        the client is reconnecting, it's as if you weren't allowed to connect.

        Parameters
        -----------
        channel: Optional[:class:`abc.Snowflake`]
            The channel to move to. Must be a voice channel.
        timeout: Optional[:class:`float`]
            How long to wait for the move to complete.

            .. versionadded:: 2.4

        Raises
        -------
        asyncio.TimeoutError
            The move did not complete in time. It may still happen if Discord already has the request.
        ~discord.ClientException
            The client isn't connected to voice anymore, for example because the channel is full.
        """
        await self._connection.move_to(channel, timeout)

    def is_connected(self) -> bool:
        """Indicates if the voice client is connected to voice."""
        return self._connection.is_connected()

    # audio related

    def _get_voice_packet(self, data: bytes) -> Optional[bytes]:
        with self.dave_lock:
            state = self._connection
            if not state.is_connected():
                # We may have been moved since the caller looked. A reset state looks like an unencrypted call.
                return None
            if state.dave_protocol_version > 0:
                session = state.dave_session
                if session is None or not state.can_encrypt:
                    return None
                packet = session.encrypt_opus(data)
            else:
                packet = data
        header = bytearray(12)

        # Formulate rtp header
        header[0] = 0x80
        header[1] = 0x78
        struct.pack_into('>H', header, 2, self.sequence)
        struct.pack_into('>I', header, 4, self.timestamp)
        struct.pack_into('>I', header, 8, self.ssrc)

        encrypt_packet = getattr(self, '_encrypt_' + self.mode)
        return encrypt_packet(header, packet)

    def _encrypt_aead_xchacha20_poly1305_rtpsize(self, header: bytes, data) -> bytes:
        # Esentially the same as _lite
        # Uses an incrementing 32-bit integer which is appended to the payload
        # The only other difference is we require AEAD with Additional Authenticated Data (the header)
        box = nacl.secret.Aead(bytes(self.secret_key))
        nonce = bytearray(24)

        nonce[:4] = struct.pack('>I', self._incr_nonce)
        self.checked_add('_incr_nonce', 1, 4294967295)

        return header + box.encrypt(bytes(data), bytes(header), bytes(nonce)).ciphertext + nonce[:4]

    def _encrypt_xsalsa20_poly1305(self, header: bytes, data) -> bytes:
        # Deprecated. Removal: 18th Nov 2024. See:
        # https://discord.com/developers/docs/topics/voice-connections#transport-encryption-modes
        box = nacl.secret.SecretBox(bytes(self.secret_key))
        nonce = bytearray(24)
        nonce[:12] = header

        return header + box.encrypt(bytes(data), bytes(nonce)).ciphertext

    def _encrypt_xsalsa20_poly1305_suffix(self, header: bytes, data) -> bytes:
        # Deprecated. Removal: 18th Nov 2024. See:
        # https://discord.com/developers/docs/topics/voice-connections#transport-encryption-modes
        box = nacl.secret.SecretBox(bytes(self.secret_key))
        nonce = nacl.utils.random(nacl.secret.SecretBox.NONCE_SIZE)

        return header + box.encrypt(bytes(data), nonce).ciphertext + nonce

    def _encrypt_xsalsa20_poly1305_lite(self, header: bytes, data) -> bytes:
        # Deprecated. Removal: 18th Nov 2024. See:
        # https://discord.com/developers/docs/topics/voice-connections#transport-encryption-modes
        box = nacl.secret.SecretBox(bytes(self.secret_key))
        nonce = bytearray(24)

        nonce[:4] = struct.pack('>I', self._incr_nonce)
        self.checked_add('_incr_nonce', 1, 4294967295)

        return header + box.encrypt(bytes(data), bytes(nonce)).ciphertext + nonce[:4]

    def play(
        self,
        source: AudioSource,
        *,
        after: Optional[Callable[[Optional[Exception]], Any]] = None,
        application: APPLICATION_CTL = 'audio',
        bitrate: int = 128,
        fec: bool = True,
        expected_packet_loss: float = 0.15,
        bandwidth: BAND_CTL = 'full',
        signal_type: SIGNAL_CTL = 'auto',
    ) -> None:
        """Plays an :class:`AudioSource`.

        The finalizer, ``after`` is called after the source has been exhausted
        or an error occurred.

        If an error happens while the audio player is running, the exception is
        caught and the audio player is then stopped.  If no after callback is
        passed, any caught exception will be logged using the library logger.

        Extra parameters may be passed to the internal opus encoder if a PCM based
        source is used.  Otherwise, they are ignored.

        .. versionchanged:: 2.0
            Instead of writing to ``sys.stderr``, the library's logger is used.

        .. versionchanged:: 2.4
            Added encoder parameters as keyword arguments.

        .. versionchanged:: 2.8
            This now raises :exc:`ClientException` while audio is paused. Call :meth:`stop` first.

        Parameters
        -----------
        source: :class:`AudioSource`
            The audio source we're reading from.
        after: Callable[[Optional[:class:`Exception`]], Any]
            The finalizer that is called after the stream is exhausted.
            This function must have a single parameter, ``error``, that
            denotes an optional exception that was raised during playing.
        application: :class:`str`
            Configures the encoder's intended application.  Can be one of:
            ``'audio'``, ``'voip'``, ``'lowdelay'``.
            Defaults to ``'audio'``.
        bitrate: :class:`int`
            Configures the bitrate in the encoder.  Can be between ``16`` and ``512``.
            Defaults to ``128``.
        fec: :class:`bool`
            Configures the encoder's use of inband forward error correction.
            Defaults to ``True``.
        expected_packet_loss: :class:`float`
            Configures the encoder's expected packet loss percentage.  Requires FEC.
            Defaults to ``0.15``.
        bandwidth: :class:`str`
            Configures the encoder's bandpass.  Can be one of:
            ``'narrow'``, ``'medium'``, ``'wide'``, ``'superwide'``, ``'full'``.
            Defaults to ``'full'``.
        signal_type: :class:`str`
            Configures the type of signal being encoded.  Can be one of:
            ``'auto'``, ``'voice'``, ``'music'``.
            Defaults to ``'auto'``.

        Raises
        -------
        ClientException
            Already playing audio, which may be paused, or not connected.
        TypeError
            Source is not a :class:`AudioSource` or after is not a callable.
        OpusNotLoaded
            Source is not opus encoded and opus is not loaded.
        ValueError
            An improper value was passed as an encoder parameter.
        """

        if not isinstance(source, AudioSource):
            raise TypeError(f'source must be an AudioSource not {source.__class__.__name__}')

        is_opus = source.is_opus()
        with self._player_lock:
            if not self.is_connected():
                raise ClientException('Not connected to voice.')

            if self.is_playing() or self.is_paused():
                raise ClientException('Already playing audio.')

            if not is_opus:
                self.encoder = opus.Encoder(
                    application=application,
                    bitrate=bitrate,
                    fec=fec,
                    expected_packet_loss=expected_packet_loss,
                    bandwidth=bandwidth,
                    signal_type=signal_type,
                )

            player = AudioPlayer(source, self, after=after)
            player.start()
            # dropping the old player may clean up its source, so keep it until the lock is free
            _old, self._player = self._player, player

    def is_playing(self) -> bool:
        """Indicates if we're currently playing audio."""
        player = self._player
        return player is not None and player.is_playing()

    def is_paused(self) -> bool:
        """Indicates if we're playing audio, but if we're paused."""
        player = self._player
        return player is not None and player.is_paused()

    def stop(self) -> None:
        """Stops playing audio."""
        with self._player_lock:
            player = self._player
        if player:
            player.stop()
            with self._player_lock:
                # Its after callback may have started the next one already.
                if self._player is player:
                    self._player = None

    def pause(self) -> None:
        """Pauses the audio playing."""
        player = self._player
        if player:
            player.pause()

    def resume(self) -> None:
        """Resumes the audio playing."""
        player = self._player
        if player:
            player.resume()

    @property
    def source(self) -> Optional[AudioSource]:
        """Optional[:class:`AudioSource`]: The audio source being played, if playing.

        This property can also be used to change the audio source currently being played.

        .. versionchanged:: 2.8
            Changing the source no longer resumes paused audio, and raises :exc:`ValueError`
            once the audio has ended.
        """
        player = self._player
        return player.source if player else None

    @source.setter
    def source(self, value: AudioSource) -> None:
        if not isinstance(value, AudioSource):
            raise TypeError(f'expected AudioSource not {value.__class__.__name__}.')

        is_opus = value.is_opus()
        # Without the lock, another thread's play() could make its encoder just before this one is stored.
        with self._player_lock:
            player = self._player
            if player is None or player._end.is_set():
                raise ValueError('Not playing anything.')

            if not is_opus and self.encoder is MISSING:
                self.encoder = opus.Encoder()
            # dropping the old source may clean it up, so keep it until the lock is free
            _old = player.source
            player.set_source(value)

    def _connection_ready(self) -> None:
        """Wakes a player that is waiting for the connection."""
        with self._player_lock:
            self._player_lock.notify_all()

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> bool:
        """Sends an audio packet composed of the data.

        You must be connected to play audio.

        When DAVE is negotiated but its group is not ready, the frame is dropped
        instead of being sent unencrypted. Dropped frames are not buffered.

        :meth:`play` calls this method for audio frames and for the Opus silence
        frames sent when playback pauses or ends. Skip those silence frames when
        counting audio in an override.

        .. versionchanged:: 2.8
            Returns whether the frame was sent. It used to return ``None``.

        Parameters
        ----------
        data: :class:`bytes`
            The :term:`py:bytes-like object` denoting PCM or Opus voice data.
        encode: :class:`bool`
            Indicates if ``data`` should be encoded into Opus.

        Raises
        -------
        ClientException
            You are not connected.
        opus.OpusError
            Encoding the data failed.

        Returns
        -------
        :class:`bool`
            ``True`` if the packet was handed to the network. Voice servers do
            not acknowledge receipt. ``False`` if the DAVE group is not ready,
            the connection was lost while building the packet, or the socket
            raised :exc:`OSError`.
        """

        if not self.is_connected():
            raise _VoiceNotConnected('Not connected to voice.')

        self.checked_add('sequence', 1, 65535)
        if encode:
            encoded_data = self.encoder.encode(data, self.encoder.SAMPLES_PER_FRAME)
        else:
            encoded_data = data
        packet = self._get_voice_packet(encoded_data)
        if packet is None:
            if not self.is_connected():
                _log.debug('Dropping a voice frame while not connected (seq: %s)', self.sequence)
            else:
                self._dave_frames_dropped += 1
                if not self._dave_waiting_for_ready:
                    _log.warning('Dropping voice frames while waiting for the DAVE group to become ready')
                    self._dave_waiting_for_ready = True
            self.checked_add('timestamp', opus.Encoder.SAMPLES_PER_FRAME, 4294967295)
            return False
        self._dave_waiting_for_ready = False
        try:
            self._connection.send_packet(packet)
            sent = True
        except OSError:
            _log.debug('A packet has been dropped (seq: %s, timestamp: %s)', self.sequence, self.timestamp)
            sent = False

        self.checked_add('timestamp', opus.Encoder.SAMPLES_PER_FRAME, 4294967295)
        return sent
