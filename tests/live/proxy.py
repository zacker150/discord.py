"""A proxy on 127.0.0.1 between the library and Discord, for the gateway, the voice websocket and voice UDP.

The library connects here because `connect_through` wraps `HTTPClient.ws_connect` of one client. So the library still
believes that it talks to Discord's own addresses. From here to Discord the connection uses TLS with the default checks.

The proxy keeps a log of the messages that `events.Watch` picks, and it can disturb the connections: see `Link`,
`Proxy.refuse` and `Proxy.hold`.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import json
import ssl
import struct
import time
import zlib
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

import aiohttp
import yarl
from aiohttp import web

from discord import utils
from discord.gateway import DiscordWebSocket
from events import FRAMES, GATEWAY_OPS, VOICE_OPS, Watch

UP, DOWN = 'up', 'down'  # from the library to Discord, and back
GATEWAY, VOICE, UDP = 'gateway', 'voice', 'udp'


class Message:
    """Something that went by: a message, a UDP packet, or the beginning ('open') or end ('close') of a connection."""

    __slots__ = ('at', 'link', 'kind', 'way', 'what', 'info', 'binary')

    def __init__(self, link: Link, kind: str, way: str, what: str, info: Dict[str, Any], binary: bool = False) -> None:
        self.at = time.perf_counter()
        self.link = link
        self.kind = kind
        self.way = way
        self.what = what
        self.info = info
        self.binary = binary

    @property
    def bot(self) -> str:
        return self.link.bot


class Hold:
    """Keeps back messages that match, for some seconds or until another message has gone by.

    If the other message comes first, the order is right already.
    """

    def __init__(
        self, match: Callable[[Message], bool], *, seconds: float, until: Optional[Callable[[Message], bool]], count: int
    ) -> None:
        self._match = match
        self._seconds = seconds
        self._until = until
        self._count = count
        self._kept: List[Callable[[], None]] = []
        self._too_late = False  # what `until` waits for came first, so there is nothing to change
        self.done = asyncio.Event()  # all the messages were kept back, and have been sent since

    def takes(self, message: Message, send: Callable[[], None]) -> bool:
        if not self._count or not self._match(message):
            return False
        self._count -= 1
        if self._too_late:
            self.done.set()
            return False
        self._kept.append(send)
        if self._until is None:
            asyncio.get_running_loop().call_later(self._seconds, self.release)
        return True

    def saw(self, message: Message) -> None:
        if self._until is not None and self._until(message):
            self._too_late = not self._kept
            self.release()

    def release(self) -> None:
        while self._kept:
            self._kept.pop(0)()
            if not self._count:
                self.done.set()


class Refusal:
    """What happens to new connections while it is active."""

    def __init__(self, match: Callable[[Link], bool], how: Union[int, str]) -> None:
        self.match = match
        self.how = how
        self.count = 0
        self.over = asyncio.Event()


class _End:
    def __init__(self, code: Optional[int]) -> None:
        self.code = code


class _Datagrams(asyncio.DatagramProtocol):
    def __init__(self, received: Callable[[bytes, Any], None]) -> None:
        self.received = received

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.received(data, addr)

    def error_received(self, exc: Exception) -> None:
        pass  # Like the network, UDP through the proxy doesn't say what got lost


class Link:
    """One connection of the library to Discord."""

    def __init__(self, proxy: Proxy, number: int, bot: str, url: yarl.URL) -> None:
        self.proxy = proxy
        self.number = number
        self.bot = bot
        self.url = url
        self.kind = VOICE if set(url.query) == {'v'} else GATEWAY
        self.default = (
            url.host == DiscordWebSocket.DEFAULT_GATEWAY.host and url.port == DiscordWebSocket.DEFAULT_GATEWAY.port
        )
        self.default = self.default and url.path == DiscordWebSocket.DEFAULT_GATEWAY.path
        self.shard: Optional[int] = None
        self.logged_in = False  # READY or RESUMED has gone by, or the voice server has sent the key
        self.open = True
        self._queues: Dict[str, asyncio.Queue[Any]] = {UP: asyncio.Queue(), DOWN: asyncio.Queue()}
        self._flowing = {way: asyncio.Event() for way in (UP, DOWN)}
        self._udp_flowing = {UP: True, DOWN: True}
        for event in self._flowing.values():
            event.set()
        self._over = asyncio.Event()
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._library: Optional[web.WebSocketResponse] = None
        self._discord: Optional[aiohttp.ClientWebSocketResponse] = None
        self._transport: Optional[asyncio.Transport] = None
        self._decoder: Any = None
        self._frames: List[Union[str, bytes]] = []
        self._rewritten = False  # Since a message was kept back, Discord's stream of compressed data doesn't fit anymore
        self._numbers: List[int] = []
        self._udp: List[asyncio.DatagramTransport] = []
        self._library_address: Any = None

    # Faults

    def cut(self) -> None:
        """The network fails: both ends lose the connection, and nobody says goodbye."""
        self._log('close', DOWN, {'by': 'program'})
        self._cut()

    async def close(self, code: int) -> None:
        """The library gets this close code as if Discord had sent it. Discord itself only loses the connection."""
        self._log('close', DOWN, {'by': 'program', 'code': code})
        assert self._library is not None
        # Two tasks can't read at once, and closing reads the answer
        await self._stop_reading(UP)
        await self._library.close(code=code)
        self._over.set()

    def stall(self, *ways: str) -> None:
        """Nothing goes through in these directions, and nobody is told. It arrives late if `flow` is called in time."""
        for way in ways or (UP, DOWN):
            self._flowing[way].clear()

    def flow(self) -> None:
        for event in self._flowing.values():
            event.set()

    def stall_udp(self, *ways: str) -> None:
        """Voice packets get lost in these directions."""
        for way in ways or (UP, DOWN):
            self._udp_flowing[way] = False

    def flow_udp(self) -> None:
        self._udp_flowing = {UP: True, DOWN: True}

    def cut_udp(self) -> None:
        """The sockets for voice packets are gone for good."""
        # close() leaves the socket open on Windows with older versions of Python if a packet is just being sent
        for transport in self._udp:
            transport.abort()

    async def say(self, payload: Dict[str, Any]) -> None:
        """The library gets this message as if Discord had sent it."""
        assert self._library is not None
        self._log(GATEWAY_OPS.get(payload['op'], str(payload['op'])), DOWN, {'by': 'program'})
        await self._library.send_str(json.dumps(payload))

    # How it works

    def _log(self, what: str, way: str, info: Dict[str, Any], *, binary: bool = False) -> Message:
        message = Message(self, self.kind, way, what, info, binary)
        if what == 'close':
            self.open = False
        self.proxy._add(message)
        return message

    def _cut(self) -> None:
        if self._transport is not None:
            self._transport.abort()
        self._over.set()

    async def _stop_reading(self, way: str) -> None:
        task = self._tasks.get(f'read {way}')
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.wait([task])

    async def serve(self, request: web.Request) -> web.StreamResponse:
        proxy = self.proxy
        self._transport = request.transport  # type: ignore
        self._log('open', UP, {'where': 'default' if self.default else 'resume URL'} if self.kind == GATEWAY else {})
        refusal = next((refusal for refusal in proxy._refusals if refusal.match(self)), None)
        if refusal is not None:
            refusal.count += 1
            self._log('refused', DOWN, {'how': refusal.how})
            if isinstance(refusal.how, int):
                return web.Response(status=refusal.how)
            if refusal.how == 'reset':
                self._cut()
                return web.Response()
            if refusal.how == 'silent':
                self._library = web.WebSocketResponse(max_msg_size=0)
                await self._library.prepare(request)
                await self._read(UP, self._library)
                return self._library
            await refusal.over.wait()  # 'wait'

        url = self.url
        if proxy.redirect is not None and self.kind == GATEWAY:
            url = proxy.redirect(self)
        if 'compress' in url.query:
            self._decoder = utils._ActiveDecompressionContext()
        headers = {'User-Agent': request.headers.get('User-Agent', '')}
        tls: Any = {} if proxy.tls is None else {'ssl': proxy.tls}
        # A session of its own, so that closing it cuts the connection
        session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True, **tls))
        try:
            try:
                self._discord = await session.ws_connect(
                    proxy.rewrite(url), headers=headers, max_msg_size=0, compress=15 if self.kind == VOICE else 0
                )
            except aiohttp.WSServerHandshakeError as exc:
                self._log('refused', DOWN, {'how': exc.status, 'by': 'discord'})
                return web.Response(status=exc.status)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                self._log('refused', DOWN, {'how': type(exc).__name__, 'by': 'network'})
                self._cut()
                return web.Response()
            self._library = web.WebSocketResponse(max_msg_size=0, timeout=5.0)
            await self._library.prepare(request)
            for name, coro in {
                'read up': self._read(UP, self._library),
                'read down': self._read(DOWN, self._discord),
                'write up': self._write(UP, self._discord),
                'write down': self._write(DOWN, self._library),
            }.items():
                self._tasks[name] = asyncio.ensure_future(coro)
            await self._over.wait()
        finally:
            for task in self._tasks.values():
                task.cancel()
            if self._tasks:
                await asyncio.wait(list(self._tasks.values()))
            self.cut_udp()
            await session.close()
            if self._discord is not None:
                await self._discord.close()  # Nothing is sent anymore, but it has to be told that it's over
        return self._library

    async def _read(self, way: str, source: Any) -> None:
        code = None
        while True:
            try:
                message = await source.receive()
            except (ConnectionError, RuntimeError):
                break
            if message.type is aiohttp.WSMsgType.CLOSE:
                code = message.data
                break
            if message.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                break
            await self._received(way, message.data)
        self._log('close', way, {'by': 'library' if way == UP else 'discord', 'code': code})
        self._queues[way].put_nowait(_End(code))
        if way == UP and not self._flowing[UP].is_set():
            self._cut()

    async def _write(self, way: str, target: Any) -> None:
        while True:
            data = await self._queues[way].get()
            await self._flowing[way].wait()
            try:
                if isinstance(data, _End):
                    if data.code is None or data.code in (1005, 1006):
                        self._cut()
                    else:
                        await self._stop_reading(DOWN if way == UP else UP)
                        await target.close(code=data.code)
                    self._over.set()
                    return
                await (target.send_str(data) if isinstance(data, str) else target.send_bytes(data))
            except (ConnectionError, RuntimeError):
                pass  # It is gone. Its reader finds out too

    async def _received(self, way: str, data: Union[str, bytes]) -> None:
        self._frames.append(data) if way == DOWN else None
        payload: Any = None
        text: Optional[str] = None
        if self.kind == VOICE and isinstance(data, bytes):
            what, info = self._voice_frame(way, data)
        else:
            text = self._decode(data) if isinstance(data, bytes) else data
            if text is None:
                return  # The rest comes in another message
            payload = json.loads(text)
            what, info = self._describe(way, payload)
        frames = [data]
        if way == DOWN:
            frames, self._frames = self._frames, []

        if self.kind == GATEWAY and way == UP and what == 'IDENTIFY' and not self.proxy._may_log_in(self):
            self._cut()
            return
        if self.kind == VOICE and way == DOWN and what == 'READY':
            ip, port = await self._open_udp(payload['d']['ip'], payload['d']['port'])
            payload['d'].update(ip=ip, port=port)
            frames = [json.dumps(payload)]
        if what in ('READY', 'RESUMED') and self.kind == GATEWAY or what == 'session description':
            self.logged_in = True

        def send() -> None:
            if self._rewritten and way == DOWN and payload is not None:
                self._queues[way].put_nowait(self._renumber(payload))
            else:
                for frame in frames:
                    self._queues[way].put_nowait(frame)

        number = payload.get('s') if payload is not None and self.kind == GATEWAY and way == DOWN else None

        def keep() -> None:
            if self.kind == GATEWAY and way == DOWN and not self._rewritten:
                self._rewritten = True
                self._numbers = [] if number is None else [number]

        if self._rewritten and number is not None:
            # Whatever is sent next gets the lowest number, as if Discord had sent it in this order
            heapq.heappush(self._numbers, number)
        if info is None:
            return send()
        self.proxy._pass(self._log(what, way, info, binary=isinstance(data, bytes)), send, keep)

    def _renumber(self, payload: Dict[str, Any]) -> str:
        if payload.get('s') is not None and self._numbers:
            payload = {**payload, 's': heapq.heappop(self._numbers)}
        return json.dumps(payload)

    def _decode(self, data: bytes) -> Optional[str]:
        if self._decoder is not None:
            return self._decoder.decompress(data)
        return zlib.decompress(data).decode()

    def _describe(self, way: str, payload: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
        op, watch = payload.get('op'), self.proxy.watch
        if self.kind == VOICE:
            return VOICE_OPS.get(op, f'op {op}'), watch.voice(payload)  # type: ignore
        info = watch.gateway(payload, way)
        if op == 0:
            if payload.get('t') == 'READY':
                self.proxy._shards[payload['d'].get('session_id')] = self.shard
            return payload.get('t') or '', info
        if op == 2:
            self.shard = (payload['d'].get('shard') or [None])[0]
        if op == 6:
            self.shard = self.proxy._shards.get(payload['d'].get('session_id'))
        return GATEWAY_OPS.get(op, f'op {op}'), info  # type: ignore

    def _voice_frame(self, way: str, data: bytes) -> Tuple[str, Dict[str, Any]]:
        # Discord's frames begin with a sequence number, and ours don't
        op, body = (data[2], data[3:]) if way == DOWN else (data[0], data[1:])
        info: Dict[str, Any] = {'size': len(body)}
        if op in (29, 30) and len(body) >= 2:
            info['transition_id'] = struct.unpack_from('>H', body)[0]
        if op == 25:
            info['checksum'] = zlib.crc32(body)
        if op == 27 and body:
            info['revoke'] = body[0] == 1
        return VOICE_OPS[op] if op in FRAMES else f'op {op}', info

    # Voice packets

    async def _open_udp(self, ip: str, port: int) -> Tuple[str, int]:
        loop = asyncio.get_running_loop()
        self.proxy.watch.privacy.secret(ip if not ip.startswith('127.') else None, '<ip>')
        discord, _ = await loop.create_datagram_endpoint(
            lambda: _Datagrams(lambda data, _: self._packet(DOWN, data)), remote_addr=(ip, port)
        )
        try:
            library, _ = await loop.create_datagram_endpoint(
                lambda: _Datagrams(self._library_packet), local_addr=('127.0.0.1', 0)
            )
        except BaseException:
            discord.abort()
            raise
        self._udp = [library, discord]
        return library.get_extra_info('sockname')[:2]

    def _library_packet(self, data: bytes, address: Any) -> None:
        self._library_address = address
        self._packet(UP, data)

    def _packet(self, way: str, data: bytes) -> None:
        library, discord = self._udp

        def send() -> None:
            if way == UP and not discord.is_closing():
                discord.sendto(data)
            elif way == DOWN and not library.is_closing() and self._library_address is not None:
                library.sendto(data, self._library_address)

        self.proxy.packets[self.bot, way] = self.proxy.packets.get((self.bot, way), 0) + 1
        if not self._udp_flowing[way]:
            return
        if not self.proxy._holds:
            return send()  # Not logged, because there are 50 a second
        info = {'size': len(data)}
        if len(data) > 12 and data[0] >> 6 == 2:
            info['sequence'] = struct.unpack_from('>H', data, 2)[0]
        self.proxy._pass(Message(self, UDP, way, 'packet', info), send)


class Proxy:
    """Use it with `async with`."""

    def __init__(self, watch: Watch, written: Callable[[Message], None] = lambda message: None) -> None:
        self.watch = watch
        self.log: List[Message] = []
        self.links: Set[Link] = set()
        self.logins: Dict[str, List[float]] = {}  # when each bot sent IDENTIFY
        self.allowed: Dict[str, int] = {}  # how many times it may do that. The proxy cuts the connection of one too many
        self.packets: Dict[Tuple[str, str], int] = {}
        self.redirect: Optional[Callable[[Link], yarl.URL]] = None  # where a gateway connection goes instead
        self.tls: Optional[ssl.SSLContext] = None  # None checks certificates as aiohttp does by default
        self.rewrite: Callable[[yarl.URL], yarl.URL] = lambda url: url  # A fake voice server has no TLS
        self._written = written
        self._holds: List[Hold] = []
        self._refusals: List[Refusal] = []
        self._count = 0
        self._shards: Dict[Any, Optional[int]] = {}  # of each session, because a RESUME doesn't say it
        self._changed = asyncio.Event()

    async def __aenter__(self) -> Proxy:
        app = web.Application()
        app.router.add_get('/{bot}', self._serve)
        self._runner = web.AppRunner(app, shutdown_timeout=1.0, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, '127.0.0.1', 0).start()
        self._port = self._runner.addresses[0][1]
        return self

    async def __aexit__(self, *_: Any) -> None:
        for link in list(self.links):
            link._cut()
        await self._runner.cleanup()

    def address(self, bot: str, url: str) -> str:
        """Where to connect to instead of `url`."""
        return str(yarl.URL(f'ws://127.0.0.1:{self._port}/{bot}').with_query(to=url))

    def link(self, bot: str, kind: str = GATEWAY, shard: Optional[int] = None) -> Optional[Link]:
        """The newest connection of this kind that has logged in."""
        links = [link for link in self.links if (link.bot, link.kind) == (bot, kind) and link.logged_in and link.open]
        links = [link for link in links if shard is None or link.shard == shard]
        return max(links, key=lambda link: link.number, default=None)

    @contextlib.contextmanager
    def refuse(self, how: Union[int, str], match: Callable[[Link], bool]) -> Iterator[Refusal]:
        """Refuse new connections that match: with an HTTP status, or

        'reset': the connection breaks before the handshake
        'silent': the handshake succeeds and then nothing comes
        'wait': it is let through when this is over
        """
        refusal = Refusal(match, how)
        self._refusals.append(refusal)
        try:
            yield refusal
        finally:
            self._refusals.remove(refusal)
            refusal.over.set()

    @contextlib.contextmanager
    def hold(
        self,
        match: Callable[[Message], bool],
        *,
        seconds: float = 0.0,
        until: Optional[Callable[[Message], bool]] = None,
        count: int = 1,
    ) -> Iterator[Hold]:
        """Send messages that match later, while the others go on. With `until`, right after a message that matches that."""
        hold = Hold(match, seconds=seconds, until=until, count=count)
        self._holds.append(hold)
        try:
            yield hold
        finally:
            self._holds.remove(hold)
            hold.release()

    def forget(self) -> None:
        """Empty the log. The scenarios look only at their own messages."""
        self.log.clear()
        self.packets.clear()

    async def idle(self) -> None:
        """Wait until no connection is left."""
        while self.links:
            self._changed.clear()
            await self._changed.wait()

    def _add(self, message: Message) -> None:
        if message.what != 'heartbeat' and message.what != 'heartbeat ack':
            self.log.append(message)
        self._written(message)

    def _pass(self, message: Message, send: Callable[[], None], keep: Callable[[], None] = lambda: None) -> None:
        for hold in list(self._holds):
            if hold.takes(message, send):
                return keep()
        send()
        for hold in list(self._holds):
            hold.saw(message)

    def _may_log_in(self, link: Link) -> bool:
        logins = self.logins.setdefault(link.bot, [])
        if len(logins) >= self.allowed.get(link.bot, len(logins) + 1):
            return False
        logins.append(time.perf_counter())
        return True

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        self._count += 1
        link = Link(self, self._count, request.match_info['bot'], yarl.URL(request.query['to']))
        self.links.add(link)
        try:
            return await link.serve(request)
        finally:
            link.open = False
            self.links.discard(link)
            self._changed.set()


def connect_through(proxy: Proxy, http: Any, bot: str) -> None:
    """Send the websockets of this HTTPClient through the proxy."""
    ws_connect = http.ws_connect

    async def through_proxy(url: str, **options: Any) -> Any:
        return await ws_connect(proxy.address(bot, url), **options)

    http.ws_connect = through_proxy
