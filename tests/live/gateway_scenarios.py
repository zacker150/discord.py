"""The gateway: resuming, reconnecting, closing, shards and members."""

from __future__ import annotations

import asyncio
import json
import time
import zlib
from typing import Any, Callable, Dict, List, Optional

import aiohttp
import yarl

import discord
from discord.gateway import DiscordWebSocket
from proxy import GATEWAY, Link
from runner import Failed, Run, ShardedBot, Times, scenario

LOGGED_IN = ('READY', 'RESUMED')


def gateway_of(name: str) -> Callable[[Link], bool]:
    return lambda link: link.bot == name and link.kind == GATEWAY


async def hears(run: Run, client: Any, text: str) -> None:
    """A message from the other bot arrives."""
    other = 'bot-b' if client.account.name == 'bot-a' else 'bot-a'
    await run.post(other, 'text-1', text)
    await run.until(lambda: client.has_message(text), f'{client.account.name} to get the message "{text}"')


def live(run: Run, name: str, shard: Optional[int] = None) -> Link:
    link = run.proxy.link(name, shard=shard)
    if link is None:
        raise Failed(f'{name} has no gateway connection')
    return link


@scenario(
    'gateway.resume',
    'After its connection is cut, the bot resumes and gets the events that it missed.',
    logins=(1, 0),
    seconds=15,
)
async def resume(run: Run) -> None:
    async with run.bot('bot-a') as bot:
        mark = run.mark()
        with run.proxy.refuse('wait', gateway_of('bot-a')):
            live(run, 'bot-a').cut()
            await run.message('open', 'a new connection', since=mark, bot='bot-a')
            for number in (1, 2):
                await run.post('bot-b', 'text-1', f'missed {number}')
        resumed = await run.message(LOGGED_IN, 'the bot to log in again', since=mark, bot='bot-a')
        run.expect(resumed.what == 'RESUMED', 'the bot resumed its session')
        run.expect(not run.messages('IDENTIFY', since=mark), 'the bot did not start a new session')
        await run.until(lambda: bot.has_message('missed 2'), 'the missed messages')
        run.expect(bot.has_message('missed 1'), 'no missed message is lost')
        replayed = run.messages('MESSAGE_CREATE', since=mark, bot='bot-a')
        early = [message for message in replayed if message.at < resumed.at]
        run.assume('replay-before-resumed', len(early) == 2, f'{len(early)} of the 2 missed messages came before RESUMED.')
        await hears(run, bot, 'after resuming')


@scenario(
    'gateway.resume-at-default',
    'Discord accepts a RESUME at the default gateway.',
    logins=(2, 0),
    seconds=15,
)
async def resume_at_default(run: Run) -> None:
    default = DiscordWebSocket.DEFAULT_GATEWAY
    async with run.bot('bot-a') as bot:
        mark = run.mark()
        # Whatever URL the library picks, Discord sees the RESUME at the default gateway
        run.proxy.redirect = lambda link: default.with_query(link.url.query)
        try:
            live(run, 'bot-a').cut()
            answer = await run.until(
                lambda: run.messages((*LOGGED_IN, 'INVALID_SESSION'), since=mark)
                or [m for m in run.messages('close', since=mark) if m.info['by'] == 'discord'],
                "Discord's answer to the RESUME",
            )
        finally:
            run.proxy.redirect = None
        code = answer[0].info.get('code')
        observed = f'Discord answered with {answer[0].what}{f" {code}" if code else ""}.'
        run.note(f'RESUME at the default gateway: {observed}')
        run.assume('resume-at-default', answer[0].what == 'RESUMED', observed)
        await run.message(LOGGED_IN, 'the bot to log in again', since=mark, bot='bot-a')
        await hears(run, bot, 'after resuming at the default gateway')


async def _without_resume_url(run: Run, how: Any) -> None:
    async with run.bot('bot-a') as bot:
        mark = run.mark()
        with run.proxy.refuse(how, lambda link: gateway_of('bot-a')(link) and not link.default) as refusal:
            live(run, 'bot-a').cut()
            answer = await run.message(LOGGED_IN, 'the bot to log in again', since=mark, bot='bot-a')
        run.expect(refusal.count, 'the bot tried the resume URL first')
        run.expect(answer.link.default, 'then it went to the default gateway')
        run.note(f'After {refusal.count} failed attempts at the resume URL: {answer.what} at the default gateway.')
        await hears(run, bot, f'after the resume URL failed ({how})')
        if answer.what == 'RESUMED':
            mark = run.mark()
            live(run, 'bot-a').cut()
            answer = await run.message(LOGGED_IN, 'the bot to log in once more', since=mark, bot='bot-a')
            run.expect(not answer.link.default, 'the bot still knows the resume URL')


@scenario(
    'gateway.dead-resume-url',
    'If the resume URL breaks every connection, the bot gets back through the default gateway.',
    logins=(2, 0),
    seconds=20,
)
async def dead_resume_url(run: Run) -> None:
    await _without_resume_url(run, 'reset')


@scenario(
    'gateway.resume-url-503',
    'If the resume URL answers 503, the bot gets back through the default gateway.',
    logins=(2, 0),
    seconds=20,
)
async def resume_url_503(run: Run) -> None:
    await _without_resume_url(run, 503)


async def _stall(run: Run, name: str, way: str) -> None:
    async with run.bot(name) as bot:
        link, mark, started = live(run, name), run.mark(), time.perf_counter()
        link.stall(way)
        await run.message('open', f'{name} to notice the silence', since=mark, bot=name, limit=3 * Times.heartbeat)
        run.note(f'{name} heard nothing ({way}) and reconnected after {time.perf_counter() - started:.0f} s.')
        answer = await run.message(LOGGED_IN, f'{name} to log in again', since=mark, bot=name)
        run.expect(answer.link is not link, f'{name} uses a new connection')
        await hears(run, bot, f'after a stall ({way})')


@scenario(
    'gateway.stall',
    'A bot whose connection goes silent, in either direction, notices it and reconnects.',
    logins=(1, 1),
    seconds=lambda: 100,
)
async def stall(run: Run) -> None:
    # What the network does to one bot can't be told apart from what it does to the other, so both can go at once
    results = await asyncio.gather(_stall(run, 'bot-a', 'down'), _stall(run, 'bot-b', 'up'), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


@scenario(
    'gateway.close-codes',
    'The bot resumes after RECONNECT and most close codes, starts a new session after 4007 and 4009, and gives up after '
    '4004 and 4014.',
    logins=(4, 0),
    seconds=50,
)
async def close_codes(run: Run) -> None:
    async def close_with(client: Any, code: int, login: str) -> None:
        mark = run.mark()
        await live(run, 'bot-a').close(code)
        await run.message(LOGGED_IN, f'the bot to log in after {code}', since=mark, bot='bot-a')
        used = [message.what for message in run.messages(('IDENTIFY', 'RESUME'), since=mark, bot='bot-a')]
        run.expect(used == [login], f'after close code {code} the bot sends {login} (it sent {", ".join(used)})')

    async with run.bot('bot-a') as bot:
        for payload in ({'op': 7, 'd': None}, {'op': 9, 'd': True}):
            mark = run.mark()
            await live(run, 'bot-a').say(payload)
            answer = await run.message(LOGGED_IN, 'the bot to log in again', since=mark, bot='bot-a')
            run.expect(answer.what == 'RESUMED', f'the bot resumes when Discord asks for it (opcode {payload["op"]})')
        for code in (1000, 4000):
            await close_with(bot, code, 'RESUME')
        for code in (4007, 4009):
            await close_with(bot, code, 'IDENTIFY')
        await hears(run, bot, 'after all these close codes')
        await live(run, 'bot-a').close(4004)
        error = await run.end(bot)
        fatal = isinstance(error, discord.ConnectionClosed) and error.code == 4004
        run.expect(fatal, f'start() raises ConnectionClosed for 4004 (it raised {run.describe(error)})')
        run.expect(bot.is_closed(), 'the bot is closed after 4004')

    async with run.bot('bot-a') as bot:
        await live(run, 'bot-a').close(4014)
        error = await run.end(bot)
        run.expect(
            isinstance(error, discord.PrivilegedIntentsRequired),
            f'start() raises PrivilegedIntentsRequired for 4014 (it raised {run.describe(error)})',
        )
        run.expect(bot.is_closed(), 'the bot is closed after 4014')


class RawGateway:
    """A gateway connection without the library, to ask Discord things that the library never would."""

    def __init__(self, run: Run, name: str) -> None:
        self._run = run
        self._name = name
        self._token = run.accounts[name].token
        self.session_id: Optional[str] = None
        self.sequence = 0
        self.url = DiscordWebSocket.DEFAULT_GATEWAY

    async def _open(self, http: aiohttp.ClientSession, url: yarl.URL) -> None:
        address = self._run.proxy.address(self._name, str(url.with_query(v=10, encoding='json')))
        self._socket = await http.ws_connect(address, max_msg_size=0, autoclose=False)
        while (await self._next())['op'] != 10:
            pass

    async def _next(self) -> Dict[str, Any]:
        """The next message. A close code comes as opcode -1."""
        message = await asyncio.wait_for(self._socket.receive(), Times.patience)
        if message.type is aiohttp.WSMsgType.TEXT:
            payload = json.loads(message.data)
        elif message.type is aiohttp.WSMsgType.BINARY:
            payload = json.loads(zlib.decompress(message.data))
        else:
            return {'op': -1, 'd': message.data if message.type is aiohttp.WSMsgType.CLOSE else None}
        if payload.get('s') is not None:
            self.sequence = payload['s']
        if payload['op'] == 1:
            await self._send(1, self.sequence)
        return payload

    async def _send(self, op: int, data: Any) -> None:
        await self._socket.send_str(json.dumps({'op': op, 'd': data}))

    async def _answer(self) -> str:
        """What Discord says to a login: READY, RESUMED, INVALID_SESSION or 'close code ...'."""
        while True:
            payload = await self._next()
            if payload['op'] == -1:
                return f'close code {payload["d"]}'
            if payload['op'] == 9:
                return 'INVALID_SESSION'
            if payload['op'] == 0 and payload['t'] in LOGGED_IN:
                if payload['t'] == 'READY':
                    self.session_id = payload['d']['session_id']
                    self.url = yarl.URL(payload['d']['resume_gateway_url'])
                return payload['t']

    async def identify(self, http: aiohttp.ClientSession) -> str:
        await self._run.pause_before_login(self._name)
        await self._open(http, DiscordWebSocket.DEFAULT_GATEWAY)
        properties = {'os': 'test', 'browser': 'discord.py', 'device': 'discord.py'}
        await self._send(2, {'token': self._token, 'intents': 1, 'properties': properties, 'compress': True})
        answer = await self._answer()
        with_events = asyncio.get_running_loop().time() + 1.0
        while asyncio.get_running_loop().time() < with_events:  # GUILD_CREATE counts too
            try:
                await asyncio.wait_for(self._next(), 0.5)
            except asyncio.TimeoutError:
                break
        return answer

    async def resume(self, http: aiohttp.ClientSession, *, session_id: Any = '', ahead: int = 0) -> str:
        await self._open(http, self.url)
        session_id = self.session_id if session_id == '' else session_id
        sequence, before = self.sequence + ahead, self.sequence
        await self._send(6, {'token': self._token, 'session_id': session_id, 'seq': sequence})
        answer = await self._answer()
        if answer != 'RESUMED':
            self.sequence = before
        return answer

    async def close(self, code: int) -> None:
        await self._socket.close(code=code)


@scenario(
    'gateway.sessions',
    'Which sessions Discord lets a client resume, and what it says about those it does not.',
    logins=(2, 0),
    seconds=25,
)
async def sessions(run: Run) -> None:
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True)) as http:
        raw = RawGateway(run, 'bot-a')
        if await raw.identify(http) != 'READY':
            raise Failed('Discord refused the login')
        ready = run.messages('READY')[0]
        run.assume('payload-compression', ready.binary, f'READY came {"compressed" if ready.binary else "as plain text"}.')

        await raw.close(4000)
        after_4000 = await raw.resume(http)
        live(run, 'bot-a').cut()
        after_cut = await raw.resume(http)
        await raw.close(4000)
        ahead = await raw.resume(http, ahead=1_000_000)
        await raw.close(4000)
        survived = await raw.resume(http)
        observed = f'Discord answered with {ahead}, and a RESUME with the right number got {survived}.'
        run.note(f'RESUME with a number that is too high: {observed}')
        run.assume('bad-sequence', (ahead, survived) == ('INVALID_SESSION', 'RESUMED'), observed)
        if survived != 'RESUMED':
            await raw.close(1000)
            if await raw.identify(http) != 'READY':
                raise Failed('Discord refused the login')
        await raw.close(1000)
        after_1000 = await raw.resume(http)
        await raw.close(1000)

        if await raw.identify(http) != 'READY':
            raise Failed('Discord refused the login')
        await raw.close(1001)
        after_1001 = await raw.resume(http)
        await raw.close(1000)
        answers = {'4000': after_4000, 'a cut': after_cut, '1000': after_1000, '1001': after_1001}
        observed = ', '.join(f'{answer} after {what}' for what, answer in answers.items()) + '.'
        run.note(f'RESUME: {observed}')
        run.assume(
            'normal-close-ends-session',
            after_4000 == after_cut == 'RESUMED' and 'RESUMED' not in (after_1000, after_1001),
            observed,
        )
        refused: List[str] = [answer for answer in (after_1000, after_1001) if answer != 'RESUMED']
        run.assume('gone-session-invalidated', set(refused) <= {'INVALID_SESSION'}, observed)

        without = await raw.resume(http, session_id=None)
        await raw.close(1000)
        run.assume('null-session', without == 'INVALID_SESSION', f'Discord answered with {without}.')


@scenario(
    'gateway.close-during-reconnect',
    'close() ends the bot at once while it waits to reconnect, and while a new connection says nothing.',
    logins=(2, 0),
    seconds=30,
)
async def close_during_reconnect(run: Run) -> None:
    def long_pause() -> Any:
        """The library logs how long it will wait until it tries again."""
        for record in run.logged:
            if str(record.msg).startswith('Attempting a reconnect in') and record.args[0] >= 3.0:  # type: ignore
                return record

    async with run.bot('bot-a') as bot:
        with run.proxy.refuse('reset', gateway_of('bot-a')):
            live(run, 'bot-a').cut()
            record = await run.until(long_pause, 'the bot to wait for 3 s or more', 2 * Times.patience)
            await run.soon(bot.close(), 'close()')
            left = record.created + record.args[0] - time.time()
            await asyncio.wait([bot.running], timeout=max(0.0, min(left - 0.5, Times.patience)))
            run.expect(bot.running.done(), f'start() returned before the pause was over ({left:.1f} s were left)')
            await run.end(bot)

    async with run.bot('bot-a') as bot:
        with run.proxy.refuse('silent', gateway_of('bot-a')) as refusal:
            live(run, 'bot-a').cut()
            await run.until(lambda: refusal.count, 'a new connection')
            started = time.perf_counter()
            await run.soon(bot.close(), 'close()')
            await run.end(bot)
            run.note(f'close() while the new connection said nothing took {time.perf_counter() - started:.1f} s.')


@scenario(
    'gateway.reopen',
    'After close() and clear(), start() works again.',
    logins=(2, 0),
    seconds=20,
)
async def reopen(run: Run) -> None:
    async with run.bot('bot-a') as bot:
        await hears(run, bot, 'before closing')
        mark = run.mark()
        await run.soon(bot.close(), 'close()')
        await run.end(bot)
        codes = [m.info.get('code') for m in run.messages('close', since=mark, bot='bot-a') if m.info['by'] == 'library']
        run.expect(codes == [1000], f'Discord gets close code 1000 (it got {codes})')
        bot.clear()
        run.expect(not bot.is_closed() and not bot.is_ready(), 'after clear() the bot counts as open and not as ready')
        await run.pause_before_login('bot-a')
        bot.ended = False
        bot.running = run.start(bot)
        await run.ready(bot)
        await hears(run, bot, 'after reopening')


@scenario(
    'shards.drops',
    'Two shards connect one after the other. When one or both drop, they resume, and closing ends both.',
    logins=(2, 0),
    seconds=35,
)
async def shards(run: Run) -> None:
    async with run.bot('bot-a', ShardedBot, shard_count=2) as bot:
        first, second = run.proxy.logins['bot-a'][-2:]
        run.assume(
            'identify-spacing',
            second - first >= 5.0 or Times.between_logins < 5.0,
            f'Both shards logged in, {second - first:.1f} s apart.',
        )
        own = bot.server.shard_id
        run.note(f'The test server belongs to shard {own}.')
        await hears(run, bot, 'with two shards')
        for dropped in ([1 - own], [own], [0, 1]):
            mark = run.mark()
            others = [live(run, 'bot-a', shard) for shard in (0, 1) if shard not in dropped]
            for shard in dropped:
                live(run, 'bot-a', shard).cut()
            for shard in dropped:
                await run.until(
                    lambda: run.proxy.link('bot-a', shard=shard), f'shard {shard} to log in after {dropped} dropped'
                )
            answers = [message.what for message in run.messages(LOGGED_IN, since=mark, bot='bot-a')]
            run.expect(answers == ['RESUMED'] * len(dropped), f'shards {dropped} resumed (they got {", ".join(answers)})')
            run.expect(all(link.open for link in others), f'the other shard kept its connection when {dropped} dropped')
            await hears(run, bot, f'after shards {dropped} dropped')
        run.expect(bot.seen['shard_resumed'] == 4, f'on_shard_resumed came 4 times (it came {bot.seen["shard_resumed"]})')
    run.expect(not run.proxy.link('bot-a'), 'no shard is connected after close()')


def _members_intents() -> discord.Intents:
    # With presences, Discord sends all members of a small server at once, and there is nothing to ask for
    intents = discord.Intents.all()
    intents.presences = False
    return intents


def _check_members(run: Run, members: Any, count: Optional[int], how: str) -> None:
    ids = {str(member.id) for member in members}
    run.expect(set(run.bot_names) <= ids, f'both bots are among the members ({how})')
    run.expect(len(ids) == count, f'there are as many members as Discord says ({how}: {len(ids)} of {count})')


@scenario(
    'members.chunking',
    'A bot is ready with and without loading the members first, and gets all of them. A second request within 30 s works '
    'too, after a pause.',
    logins=(1, 1),
    seconds=60,
)
async def chunking(run: Run) -> None:
    async with run.bot('bot-b', intents=_members_intents(), chunk_guilds_at_startup=False) as bot:
        run.expect(not run.messages('request members', bot='bot-b'), 'without chunking, no members are asked for')
        members = await run.soon(bot.server.chunk(), 'chunk()')
        _check_members(run, members, bot.server.member_count, 'chunk()')
        found = await bot.server.query_members(user_ids=[account.id for account in run.accounts.values()])
        run.expect({str(member.id) for member in found} == set(run.bot_names), 'query_members finds both bots by ID')

    async with run.bot('bot-a', intents=_members_intents(), chunk_guilds_at_startup=True) as bot:
        await run.until(lambda: bot.server.chunked, 'the members at startup')
        _check_members(run, bot.server.members, bot.server.member_count, 'at startup')
        if not run.messages('request members', bot='bot-a'):
            run.note('Discord sent all members with GUILD_CREATE, so the bot did not ask for them at startup.')
            await run.soon(bot.server.chunk(), 'chunk()')
        chunks = [message.info for message in run.messages('GUILD_MEMBERS_CHUNK', bot='bot-a')]
        order = [info['chunk_index'] for info in chunks]
        run.assume(
            'chunk-answer',
            order == list(range(chunks[0]['chunk_count'])),
            f'{len(chunks)} chunks with {sum(info["members"] for info in chunks)} members came in the order {order}.',
        )
        mark, started = run.mark(), time.perf_counter()
        second = asyncio.ensure_future(bot.server.chunk())
        try:
            answer = await run.message(('RATE_LIMITED', 'GUILD_MEMBERS_CHUNK'), 'an answer', since=mark, bot='bot-a')
            limited = answer.what == 'RATE_LIMITED'
            observed = f'RATE_LIMITED with retry_after {answer.info["retry_after"]}.' if limited else 'It was answered.'
            run.assume('chunk-limit', limited, f'A second request at once: {observed}')
            members = await run.soon(asyncio.shield(second), 'the second chunk()')
            run.note(f'The second chunk() took {time.perf_counter() - started:.0f} s. {observed}')
            _check_members(run, members, bot.server.member_count, 'second chunk()')
        finally:
            second.cancel()


@scenario(
    'members.lost-request',
    'If the connection breaks after a request for the members, chunk() still returns them.',
    logins=(1, 0),
    seconds=45,
)
async def lost_request(run: Run) -> None:
    async with run.bot('bot-a', intents=_members_intents(), chunk_guilds_at_startup=False) as bot:
        mark = run.mark()
        # The answer must not be faster than the cut
        with run.proxy.hold(lambda message: message.what == 'GUILD_MEMBERS_CHUNK', seconds=Times.patience, count=100):
            request = asyncio.ensure_future(bot.server.chunk())
            await run.message('request members', 'the request', since=mark)
            await asyncio.sleep(0.05)
            live(run, 'bot-a').cut()
        try:
            await run.message(LOGGED_IN, 'the bot to log in again', since=mark, bot='bot-a')
            again = run.mark()
            members = await run.soon(asyncio.shield(request), 'chunk() after the cut', 2 * Times.patience)
            _check_members(run, members, bot.server.member_count, 'after the cut')
        finally:
            request.cancel()
        requests = len(run.messages('request members', since=mark))
        run.note(
            f'The bot asked {requests} times. {len(run.messages("GUILD_MEMBERS_CHUNK", since=again))} chunks came after '
            'it had logged in again.'
        )
