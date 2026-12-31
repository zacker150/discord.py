"""What does Discord send when bots join, move and leave voice channels, and how does the voice websocket answer odd messages?

Neither bot sends or receives sound. `token` is the bot under test, `token_b` keeps it company."""

import asyncio
import collections
import json
import time

import aiohttp

from common import Gateway, Rest, arguments, channels


class Voice:
    """A bare connection to a voice server. It logs in, sends heartbeats and notes how the connection ends."""

    def __init__(self, http, server, user, session, info):
        self.http, self.info, self.seq, self.code, self.log = http, info, -1, None, []
        self.login = {
            'server_id': server,
            'user_id': user,
            'session_id': session,
            'token': info['token'],
            'max_dave_protocol_version': 1,
        }

    async def open(self, version=8):
        self.ws = await self.http.ws_connect(f'wss://{self.info["endpoint"]}/?v={version}', autoclose=False)
        self.closed = asyncio.Event()
        self.news = asyncio.Event()
        self.tasks = [asyncio.create_task(self._read())]
        await self.wait(8)
        return self

    async def _read(self):
        while True:
            message = await self.ws.receive()
            if message.type is aiohttp.WSMsgType.CLOSE:
                self.code, self.reason = message.data, message.extra
            if message.type is aiohttp.WSMsgType.TEXT:
                x = json.loads(message.data)
                self.seq = x.get('seq', self.seq)
                self.log.append((time.monotonic(), x['op'], x['d']))
                if x['op'] == 8:
                    self.tasks.append(asyncio.create_task(self._beat(x['d']['heartbeat_interval'] / 1000)))
            elif message.type is aiohttp.WSMsgType.BINARY:
                self.seq = int.from_bytes(message.data[:2], 'big')
                self.log.append((time.monotonic(), message.data[2], None))
            else:
                break
            self.news.set()
        self.ended = time.monotonic()
        self.closed.set()
        self.news.set()

    async def _beat(self, interval):
        while not self.closed.is_set():
            await asyncio.sleep(interval * 0.9)
            if not self.closed.is_set():
                await self.send(3, {'t': int(time.time() * 1000), 'seq_ack': self.seq})

    async def send(self, op, d):
        await self.ws.send_str(json.dumps({'op': op, 'd': d}))

    async def wait(self, op, timeout=5):
        """The data of the first message with this op, or None if the connection ended or nothing came."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.news.clear()
            for _, seen, d in self.log:
                if seen == op:
                    return d if d is not None else {}
            if self.closed.is_set():
                return None
            try:
                await asyncio.wait_for(self.news.wait(), end - time.monotonic())
            except asyncio.TimeoutError:
                return None

    async def identify(self, **extra):
        await self.send(0, self.login | extra)
        return await self.wait(2)

    async def end(self, timeout=3):
        """How the connection ended, if it does so in time."""
        try:
            await asyncio.wait_for(self.closed.wait(), timeout)
        except asyncio.TimeoutError:
            return 'stays open'
        return f'closed with {self.code} {self.reason or ""}'.strip()

    async def close(self, code=1000):
        for task in self.tasks[1:]:
            task.cancel()
        await self.ws.close(code=code)
        await asyncio.wait(self.tasks, timeout=5)


class Member:
    """One bot in the test server: its gateway connection and its latest voice websocket."""

    def __init__(self, http, gateway, server):
        self.http, self.gateway, self.server, self.voice = http, gateway, server, None

    async def go(self, channel):
        """Ask for a channel (None to leave). Returns the events that came for it, with their delays."""
        start = time.monotonic()
        await self.gateway.send(4, {'guild_id': self.server, 'channel_id': channel, 'self_mute': True, 'self_deaf': True})
        return await self.events(start)

    async def events(self, start, wait=1.2):
        await asyncio.sleep(wait)
        found = []
        for t, _, name, d in self.gateway.log:
            if t < start:
                continue
            if name == 'VOICE_STATE_UPDATE' and d['user_id'] == self.gateway.me:
                self.session = d['session_id']
                found.append(('state' if d['channel_id'] else 'left', t - start))
            elif name == 'VOICE_SERVER_UPDATE':
                self.info = d
                found.append(('server' if d['endpoint'] else 'server without endpoint', t - start))
        return found

    async def connect(self):
        self.voice = await Voice(self.http, self.server, self.gateway.me, self.session, self.info).open()
        assert await self.voice.identify(), await self.voice.end()
        return self.voice


def order(events):
    return ', '.join(name for name, _ in events) or 'nothing'


async def moves(bot, other, rest, server, rounds=4):
    """Joins, moves and leaves: the order of the events, and the code with which the old voice websocket closes."""
    seen, delays = collections.defaultdict(collections.Counter), []

    def note(what, events, code=None):
        seen[what][order(events) + (f' | voice websocket: {code}' if code else '')] += 1
        times = dict(events)
        if {'state', 'server'} <= times.keys():
            delays.append(times['server'] - times['state'])

    for _ in range(rounds):
        async with channels(rest, server, 'v1', 'v2', kind=2) as (one, two):
            note('join', await other.go(one))
            await other.connect()
            note('join', await bot.go(one))
            old = await bot.connect()
            note('ask for the channel it is in', await bot.go(one), await old.end(0.1))
            note('move, others stay behind', await bot.go(two), await old.end(1))
            old = await bot.connect()
            note('move, nobody stays behind', await bot.go(one), await old.end(1))
            old, start = await bot.connect(), time.monotonic()
            await rest('PATCH', f'/guilds/{server}/members/{bot.gateway.me}', {'channel_id': two})
            note('moved by another bot, others stay behind', await bot.events(start), await old.end(1))
            old, start = await bot.connect(), time.monotonic()
            await rest('PATCH', f'/guilds/{server}/members/{bot.gateway.me}', {'channel_id': None})
            note('disconnected by another bot, nobody stays behind', await bot.events(start), await old.end(1))
            note('leave without being in voice', await bot.go(None))
            note('join', await bot.go(one))
            old = await bot.connect()
            note('leave, others stay behind', await bot.go(None), await old.end(1))
            note('join', await bot.go(two))
            old, start = await bot.connect(), time.monotonic()
            await rest('DELETE', f'/channels/{two}')
            note('its channel is deleted', await bot.events(start), await old.end(1))
            old = other.voice
            note('leave, nobody stays behind', await other.go(None), await old.end(1))
    for what, counts in seen.items():
        for text, n in counts.items():
            print(f'  {what}: {n} x {text}')
    delays.sort()
    print(
        f'  from state to server event: {delays[0]:.2f} to {delays[-1]:.2f} s, median {delays[len(delays) // 2]:.2f} s, {len(delays)} times'
    )


async def socket(bot, other, rest, server):
    """Odd messages on the voice websocket."""

    def fresh():
        return Voice(bot.http, server, bot.gateway.me, bot.session, bot.info)

    async with channels(rest, server, 'v1', 'v2', kind=2) as (one, two):
        await bot.go(one)
        for label, version, extra in (
            ('session "nonsense"', 8, {'session_id': 'nonsense'}), ('token "nonsense"', 8, {'token': 'nonsense'}),
            ('no DAVE', 8, {'max_dave_protocol_version': 0}), ('version 3', 3, {}), ('version 99', 99, {}),
        ):  # fmt: skip
            try:
                link = await fresh().open(version)
            except aiohttp.ClientError as error:
                print(f'  {label}: {type(error).__name__} {getattr(error, "status", "")}')
                continue
            ready = None if link.closed.is_set() else await link.identify(**extra)
            print(f'  {label}:', 'READY' if ready else await link.end())
            await link.close()
            await bot.go(None)
            await bot.go(one)
        link = await fresh().open()
        await link.send(5, {'speaking': 0, 'delay': 0, 'ssrc': 1})
        print('  speaking before login:', await link.end())
        await link.close()
        udp = {'protocol': 'udp', 'data': {'address': '127.0.0.1', 'port': 9, 'mode': 'aead_xchacha20_poly1305_rtpsize'}}
        for label, messages in (
            ('unknown opcode 99', [(99, None)]),
            ('second IDENTIFY', [(0, None)]),
            ('text that is not JSON', None),
            ('protocol selected twice', [(1, udp), (1, udp)]),
        ):
            link = fresh()
            await link.open()
            await link.identify()
            if messages is None:
                await link.ws.send_str('not json')
            for op, d in messages or ():
                await link.send(op, link.login if op == 0 else d)
            print(f'  {label}:', await link.end(), '| ops received:', sorted({op for _, op, _ in link.log}))
            await link.close()
            await bot.go(None)
            await bot.go(one)

        first = await fresh().open()
        await first.identify()
        second = await fresh().open()
        print(
            '  a second connection with the same login:', 'READY' if await second.identify() else await second.end(), end=''
        )
        print(', the first one:', await first.end(1))
        await second.close(4000)

        old = await bot.connect()
        login, info = old.login, old.info
        await bot.go(two)
        await old.end()
        late = Voice(bot.http, server, bot.gateway.me, login['session_id'], info)
        await late.open()
        print('  login with the credentials from before a move:', 'READY' if await late.identify() else await late.end())
        await late.close()
        link = await bot.connect()
        await bot.gateway.close(4000)
        print('  the gateway connection closes with 4000, the voice websocket after 5 s:', await link.end(5))
        await link.close()


async def resume(bot, other, rest, server):
    """Can a voice session be resumed? It depends on how its connection ended."""
    udp = {'protocol': 'udp', 'data': {'address': '127.0.0.1', 'port': 9, 'mode': 'aead_xchacha20_poly1305_rtpsize'}}
    async with channels(rest, server, 'v1', kind=2) as (one,):
        for label, selected, end, pause, ahead in (
            ('cut', True, None, 1, 0), ('cut, no protocol selected', False, None, 1, 0), ('cut, number 1000 too high', True, None, 1, 1000),
            ('closed with 4000', True, 4000, 1, 0), ('closed with 1000', True, 1000, 1, 0), ('cut, 15 s ago', True, None, 15, 0),
        ):  # fmt: skip
            await bot.go(one)
            old = await bot.connect()
            if selected:
                await old.send(1, udp)
                await old.wait(4)
                await asyncio.sleep(0.5)
            if end:
                await old.close(end)
            else:
                old.ws._response.connection.transport.abort()
            start = time.monotonic()
            await asyncio.sleep(pause)
            link = await Voice(bot.http, server, bot.gateway.me, bot.session, bot.info).open()
            d = {k: old.login[k] for k in ('server_id', 'session_id', 'token')}
            await link.send(7, d | {'seq_ack': old.seq + ahead})
            answer = 'RESUMED' if await link.wait(9, 3) is not None else await link.end()
            print(f'  {label}: {answer} | gateway events since: {order(await bot.events(start, 0))}')
            await link.close()
            await bot.go(None)


async def session(bot, other, rest, server):
    """Which of session ID, token and endpoint change when a bot moves? The same number means the same value."""
    known = collections.defaultdict(list)

    def number(kind, value):
        if value not in known[kind]:
            known[kind].append(value)
        return f'{kind} {known[kind].index(value) + 1}'

    login = next(d for _, _, name, d in bot.gateway.log if name == 'READY')['session_id']
    async with channels(rest, server, 'v1', 'v2', 'v3', kind=2) as (one, two, three):
        await rest('PATCH', f'/channels/{three}', {'rtc_region': 'rotterdam'})
        for label, by_request, change in (
            ('join', False, {'channel_id': one}),
            ('move', False, {'channel_id': two}),
            ('move to another region', False, {'channel_id': three}),
            ('moved by request', True, {'channel_id': one}),
            ('moved by request to another region', True, {'channel_id': three}),
            ('mute', False, {'channel_id': three, 'self_mute': False}),
            ('leave', False, {'channel_id': None}),
            ('join again', False, {'channel_id': one}),
            ('disconnected by request', True, {'channel_id': None}),
            ('join after that', False, {'channel_id': two}),
            ('leave', False, {'channel_id': None}),
        ):
            start = time.monotonic()
            if by_request:
                await rest('PATCH', f'/guilds/{server}/members/{bot.gateway.me}', change)
            else:
                await bot.gateway.send(4, {'guild_id': server, 'self_mute': True, 'self_deaf': True} | change)
            await asyncio.sleep(3)
            seen = []
            for t, _, name, d in bot.gateway.log:
                if t >= start and name == 'VOICE_STATE_UPDATE' and d['user_id'] == bot.gateway.me:
                    seen.append(f'state after {t - start:.2f} s, {number("session", d["session_id"])}')
                    seen[-1] += ' (the one of the gateway)' if d['session_id'] == login else ''
                elif t >= start and name == 'VOICE_SERVER_UPDATE':
                    seen.append(f'server after {t - start:.2f} s, {number("token", d["token"])}')
                    seen[-1] += f', {number("endpoint", d["endpoint"])}'
            print(f'  {label}: {"; ".join(seen) or "nothing"}')


async def ended(bot, other, rest, server):
    """A gateway session ends while its bot is in a voice channel. Who hears it: a second session of the bot, the other bot?

    After 4000 the session goes on. It is resumed later and closed with 1000. If that is heard, the bot was still there."""
    listeners = {'the other session of the bot': bot.gateway, 'the other bot': other.gateway}

    async def heard(start, wait=5):
        await asyncio.sleep(wait)
        found = [
            f'{who} after {t - start:.1f} s'
            for who, link in listeners.items()
            for t, _, name, d in link.log
            if t >= start and name == 'VOICE_STATE_UPDATE' and d['user_id'] == bot.gateway.me and not d['channel_id']
        ]
        return ', '.join(found) or 'nobody'

    async with channels(rest, server, 'v1', kind=2) as (one,):
        for code in (1000, 1000, 4000, 4000):
            link = await Gateway(bot.http, bot.gateway.file, bot.gateway.intents).open()
            await link.identify()
            await link.send(4, {'guild_id': server, 'channel_id': one, 'self_mute': True, 'self_deaf': True})
            await asyncio.sleep(2)
            start = time.monotonic()
            await link.close(code)
            print(f'  closed with {code}, the end is heard by: {await heard(start)}')
            if code == 4000:
                again = await Gateway(bot.http, bot.gateway.file).open(link.resume_url + '/?v=10&encoding=json')
                start = time.monotonic()
                await again.send(6, {'token': link.token, 'session_id': link.session, 'seq': link.seq})
                answer, start = await again.answer(start), time.monotonic()
                await again.close(1000)
                print(f'    then {answer} and closed with 1000, the end is heard by: {await heard(start)}')


PARTS = {f.__name__: f for f in (moves, socket, resume, session, ended)}


async def main():
    args = arguments(__doc__, second_bot=True).parse_args()
    async with aiohttp.ClientSession() as http:
        intents = 1 | 1 << 7
        for name in args.only or PARTS:
            print(f'\n===== {name}: {PARTS[name].__doc__}', flush=True)
            links = [await Gateway(http, file, intents).open() for file in (args.token, args.token_b)]
            await asyncio.gather(*(link.identify() for link in links))
            await PARTS[name](
                *(Member(http, link, args.server) for link in links),
                Rest(http, args.token_b, args.out, 'voice'),
                args.server,
            )
            await asyncio.gather(*(link.close() for link in links))


if __name__ == '__main__':
    asyncio.run(main())
