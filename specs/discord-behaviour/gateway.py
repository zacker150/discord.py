"""How does the gateway answer unusual RESUMEs, broken payloads, presence updates and requests for members?

`token` is the bot under test. `token_b` watches its presence and owns the foreign session."""

import asyncio
import json
import time

import aiohttp

from common import GATEWAY, Gateway, Rest, arguments, channels, logins_left

QUERY = '/?v=10&encoding=json'


async def attempt(http, bot, changes=None, url=None, wait=12):
    """RESUME the closed session of `bot` with some fields changed. The answer in words, and the link."""
    link = await Gateway(http, bot.file).open(url or bot.resume_url + QUERY)
    start, d = time.monotonic(), {'token': bot.token, 'session_id': bot.session, 'seq': bot.seq} | (changes or {})
    await link.send(6, {k: v for k, v in d.items() if v != 'LEAVE OUT'})
    answer = await link.answer(start, wait)
    events = [e for e in link.log if e[1] == 0]
    took = time.monotonic() - start
    if answer == 'RESUMED':
        answer += f', {len(events) - 1} events replayed'
        bot.seq = link.seq  # RESUMED has a number of its own
    elif answer.startswith('INVALID'):
        await asyncio.sleep(1)
        answer += f' after {took:.1f} s' if took > 1 else ''
        answer += f', closed with {link.close_code}' if link.closed.is_set() else ''
    elif events:
        answer += f', but {[e[2] for e in events]}'
    await link.close(4000)
    return answer


async def fresh(http, file, intents=0):
    """A new session whose connection is closed in a way that keeps it."""
    bot = await Gateway(http, file, intents).open()
    await bot.identify()
    await asyncio.sleep(1)
    await bot.close(4000)
    return bot


async def resume(http, args, b_file):
    """RESUMEs that are wrong in one way each. After each one the same session is resumed correctly.

    Without intents the session gets no events, so READY keeps the last sequence number, 1."""
    bot, other = await asyncio.gather(fresh(http, args.token), fresh(http, b_file))
    ended = await Gateway(http, args.token, 0).open()
    await ended.identify()
    await ended.close(1000)
    print('last sequence number:', bot.seq)
    for name, changes in (
        ('control', {}),
        ('seq 1 too high', {'seq': bot.seq + 1}),
        ('seq 1000 too high', {'seq': bot.seq + 1000}),
        ('seq 0', {'seq': 0}),
        ('seq -1', {'seq': -1}),
        ('seq 1.5', {'seq': 1.5}),
        ('seq as text', {'seq': str(bot.seq)}),
        ('seq null', {'seq': None}),
        ('seq missing', {'seq': 'LEAVE OUT'}),
        ('session null', {'session_id': None}),
        ('session missing', {'session_id': 'LEAVE OUT'}),
        ('session "not-a-session"', {'session_id': 'not-a-session'}),
        ('session ended with 1000', {'session_id': ended.session}),
        ("the other bot's session", {'session_id': other.session, 'seq': other.seq}),
        ("the other bot's token", {'token': other.token}),
        ('token "not-a-token"', {'token': 'not-a-token'}),
        ('control', {}),
    ):
        first = await attempt(http, bot, changes)
        again = await attempt(http, bot)
        print(f'{name:26} -> {first:45} then correctly: {again}')
        if not again.startswith('RESUMED'):
            bot = await fresh(http, args.token)
    print("the other bot's own session, after it was tried:", await attempt(http, other))
    print('and once more:', await attempt(http, other))

    for name, url in (('default gateway', GATEWAY), ('version 9', bot.resume_url + QUERY.replace('10', '9'))):
        print(f'{name:26} -> {await attempt(http, bot, url=url):45} then correctly:', await attempt(http, bot))
    holder = await Gateway(http, args.token).open(bot.resume_url + QUERY)
    await holder.send(6, {'token': bot.token, 'session_id': bot.session, 'seq': bot.seq})
    print('to hold the session        ->', await holder.answer(0.001))
    bot.seq = holder.seq
    print('while it is connected      ->', await attempt(http, bot), '| the older one:', end=' ')
    await asyncio.sleep(1)
    print(
        f'closed with {holder.close_code}' if holder.closed.is_set() else 'still open',
        [e[1:] for e in holder.log if e[1] in (7, 9)],
    )
    await holder.close(4000)

    link = await Gateway(http, args.token, 0).open()
    start = time.monotonic()
    await link.send(6, {'token': bot.token, 'session_id': None, 'seq': None})
    print('nothing to resume          ->', await link.answer(start), end=', ')
    start = time.monotonic()
    await link.identify()
    print('then IDENTIFY on the same connection:', await link.answer(start, 10))
    await link.close()


async def replay(http, args, b_file):
    """From which sequence numbers can a session be resumed? The events are the bot's own TYPING_START."""
    rest = Rest(http, args.token)
    async with channels(rest, args.server, 'replay') as (channel,):

        async def typings(count):
            for _ in range(count):
                await rest('POST', f'/channels/{channel}/typing')
                await asyncio.sleep(1.05)

        async def session(heartbeat=None):
            bot = await Gateway(http, args.token, 1 << 11).open()
            await bot.identify()
            await typings(5)
            if heartbeat:
                await bot.send(1, heartbeat)
                await asyncio.sleep(0.5)
            await bot.close(4000)
            print(f'READY has number 1, five typings follow, the last is {bot.seq}. Heartbeat sent with: {heartbeat}')
            return bot

        for heartbeat, numbers in ((None, (1,)), (4, (3, 4)), (None, (3, 5, 4, 7))):
            bot = await session(heartbeat)
            for number in numbers:
                print(f'  RESUME with {number}:', await attempt(http, bot, {'seq': number}), '| last number now:', bot.seq)
        link = await Gateway(http, args.token).open(bot.resume_url + QUERY)
        await link.send(6, {'token': bot.token, 'session_id': bot.session, 'seq': bot.seq})
        print('  RESUME and stay:', await link.answer(0.001), link.seq)
        await typings(3)
        await link.close(4000)
        print('  after 3 more typings the last number is', link.seq)
        for number in (link.seq - 2, link.seq + 1):
            print(f'  RESUME with {number}:', await attempt(http, bot, {'seq': number}))

        for pause in (0, 0.03):
            bot = await session()
            link = await Gateway(http, args.token).open(bot.resume_url + QUERY)
            await link.send(6, {'token': bot.token, 'session_id': bot.session, 'seq': 3})
            await asyncio.sleep(pause)
            link.ws._response.connection.transport.abort()
            await asyncio.sleep(1)
            print(
                f'  RESUME with 3, connection cut {pause} s later, then again with 3:', await attempt(http, bot, {'seq': 3})
            )


async def twice(http, args, b_file):
    """A session that is resumed while its first connection is still open. Which of the two gets the events?"""
    rest = Rest(http, args.token)
    async with channels(rest, args.server, 'twice') as (channel,):
        old = await Gateway(http, args.token, 1 << 11).open()
        await old.identify()
        new = await Gateway(http, args.token).open(old.resume_url + QUERY)
        await new.send(6, {'token': old.token, 'session_id': old.session, 'seq': old.seq})
        print('  the second connection:', await new.answer(0.001))
        for _ in range(3):
            await rest('POST', f'/channels/{channel}/typing')
            await asyncio.sleep(1.1)
        await old.send(1, old.seq)
        await asyncio.wait([asyncio.create_task(old.closed.wait())], timeout=20)
        for name, link in (('old', old), ('new', new)):
            got = [e[2] or f'op {e[1]}' for e in link.log if e[2] != 'READY' and e[1] != 10]
            print(
                f'  {name} connection: {got},',
                f'closed with {link.close_code}' if link.closed.is_set() else 'open after 20 s',
            )
        await asyncio.gather(old.close(), new.close())


async def closes(http, args, b_file):
    """Payloads that break the protocol: the close code, how long it takes, and whether the session survives it."""
    rest = Rest(http, args.token)
    cases = (
        ('unknown opcode 99', lambda ws: ws.send_str('{"op": 99, "d": null}')),
        ('text that is not JSON', lambda ws: ws.send_str('not json')),
        ('4097 bytes', lambda ws: ws.send_str(json.dumps({'op': 1, 'd': 1}).ljust(4097))),
        ('20000 bytes', lambda ws: ws.send_str(json.dumps({'op': 1, 'd': 1}).ljust(20000))),
        ('JSON without op', lambda ws: ws.send_str('{"d": null}')),
        ('presence with a number as data', lambda ws: ws.send_str('{"op": 3, "d": 5}')),
        ('voice state for a server it is not in', lambda ws: ws.send_str(json.dumps(
            {'op': 4, 'd': {'guild_id': '1', 'channel_id': None, 'self_mute': False, 'self_deaf': False}}))),
        ('heartbeat with a number too high', lambda ws: ws.send_str('{"op": 1, "d": 99999}')),
        ('second IDENTIFY', None),
    )  # fmt: skip
    for name, action in cases:
        bot = await Gateway(http, args.token, 0).open()
        await bot.identify()
        start = time.monotonic()
        if action:
            await action(bot.ws)
        else:
            await bot.send(2, {'token': bot.token, 'intents': 0, 'properties': {}})
        try:
            await asyncio.wait_for(bot.closed.wait(), 3)
            print(f'after login, {name}: closed with {bot.close_code}', end=', ')
        except asyncio.TimeoutError:
            back = [e[2] or f'op {e[1]}' for e in bot.log if e[0] >= start]
            print(f'after login, {name}: stays open, got {back}', end=', ')
            await bot.close(4000)
        print('then RESUME:', await attempt(http, bot))

    before = await logins_left(rest)
    for name, extra, url in (
        ('no IDENTIFY, a presence update', None, GATEWAY),
        ('unknown intent 1 << 40', {'intents': 1 << 40}, GATEWAY),
        ('shard [2, 2]', {'shard': [2, 2]}, GATEWAY),
        ('token not a token', {'token': 'not-a-token'}, GATEWAY),
        ('no properties', {'properties': None}, GATEWAY),
        ('version 5', {}, GATEWAY.replace('v=10', 'v=5')),
        ('version 99', {}, GATEWAY.replace('v=10', 'v=99')),
        ('no version', {}, GATEWAY.replace('v=10&', '')),
    ):
        try:
            link = await Gateway(http, args.token).open(url)
        except aiohttp.ClientError as error:
            print(f'login with {name}: {type(error).__name__}')
            continue
        start = time.monotonic()
        if extra is None:
            await link.send(3, {'since': None, 'activities': [], 'status': 'online', 'afk': False})
        elif not link.closed.is_set():
            await link.identify(**extra)
        print(
            f'login with {name}:',
            await link.answer(start, 3),
            '| version',
            next((e[3]['v'] for e in link.log if e[2] == 'READY'), None),
        )
        await link.close()
    print('logins left before and after these 7:', before, await logins_left(rest))


async def silent(http, args, b_file):
    """A client that stops sending heartbeats: when is it disconnected, with which code, and does the session survive?"""
    bot = Gateway(http, args.token)
    bot.beating = False
    await bot.open()
    start = time.monotonic()
    interval = bot.log[0][3]['heartbeat_interval'] / 1000
    await bot.identify()
    await asyncio.wait_for(bot.closed.wait(), 180)
    print(f'interval {interval} s, closed with {bot.close_code} {time.monotonic() - start:.1f} s after HELLO')
    link = await Gateway(http, args.token).open(bot.resume_url + QUERY)
    begin = time.monotonic()
    await link.send(6, {'token': bot.token, 'session_id': bot.session, 'seq': bot.seq})
    print('then RESUME:', await link.answer(begin))
    await link.close()


async def lifetime(http, args, b_file, delays=(60, 100, 107, 114, 121, 300)):
    """How long can a session be resumed after its connection closed? One session for each delay."""

    async def one(delay, bot):
        await bot.close(4000)
        await asyncio.sleep(delay)
        link = await Gateway(http, args.token).open(bot.resume_url + QUERY)
        start = time.monotonic()
        await link.send(6, {'token': bot.token, 'session_id': bot.session, 'seq': bot.seq})
        print(f'RESUME {delay} s after the close:', await link.answer(start), flush=True)
        await link.close()

    tasks = []
    for delay in delays:
        bot = await Gateway(http, args.token).open()
        await bot.identify()
        await asyncio.sleep(1)
        tasks.append(asyncio.create_task(one(delay, bot)))
    await asyncio.gather(*tasks)


def presence(name, **changes):
    d = {'since': None, 'activities': [{'name': name, 'type': 0}], 'status': 'online', 'afk': False} | changes
    return {k: v for k, v in d.items() if v != 'LEAVE OUT'}


async def watched(http, args, b_file):
    """The bot under test and a second bot that reports which of its presences arrived."""
    see = await Gateway(http, b_file, intents=1 | 1 << 8).open()
    bot = await Gateway(http, args.token).open()
    await asyncio.gather(see.identify(), bot.identify())
    await asyncio.sleep(3)

    def seen(name):
        for t, _, event, d in see.log:
            if event == 'PRESENCE_UPDATE' and d['user']['id'] == bot.me and any(a['name'] == name for a in d['activities']):
                return t, d['status']

    return bot, see, seen


async def presence_limit(http, args, b_file):
    """Which presence updates pass? The first plan shows whether there is a window, the second one how it moves.

    Five updates spread over 16 s, then four more after 20 s: a window that starts with the first update and then ends lets
    all four pass, one that rolls along lets one pass each time an old one is 20 s ago."""
    bot, see, seen = await watched(http, args, b_file)
    for plan in ([0, 0.3, 0.6, 0.9, 1.2, 1.5, 1.8, 6, 10, 14, 18, 21], [0, 4, 8, 12, 16, 20.6, 21.2, 21.8, 22.4]):
        start, sent = time.monotonic(), []
        for i, at in enumerate(plan):
            await asyncio.sleep(max(start + at - time.monotonic(), 0))
            sent.append((f'n{len(plan)}-{i}', time.monotonic()))
            await bot.send(3, presence(sent[-1][0]))
        await asyncio.sleep(2)
        print('  sent at', ', '.join(f'{at - start:.1f} {"passed" if seen(name) else "LOST"}' for name, at in sent))
        await asyncio.sleep(22)
    print('  connection:', 'closed' if bot.closed.is_set() else 'open')
    await asyncio.gather(bot.close(), see.close())


async def presence_fields(http, args, b_file):
    """Presence updates and logins with fields that the docs don't allow, 4.5 s apart."""
    bot, see, seen = await watched(http, args, b_file)
    for i, (label, changes) in enumerate((
        ('control', {}), ('since 0.0', {'since': 0.0}), ('since 1.5', {'since': 1.5}), ('since "text"', {'since': 'text'}),
        ('since missing', {'since': 'LEAVE OUT'}), ('afk missing', {'afk': 'LEAVE OUT'}), ('afk "text"', {'afk': 'text'}),
        ('status "nonsense"', {'status': 'nonsense'}), ('status missing', {'status': 'LEAVE OUT'}), ('control again', {}),
    )):  # fmt: skip
        start = time.monotonic()
        await bot.send(3, presence(f'f{i}', **changes))
        await asyncio.sleep(4.5)
        hit = seen(f'f{i}')
        end = f' | closed with {bot.close_code}' if bot.closed.is_set() else ''
        print(f'  {label}: ' + (f'seen after {hit[0] - start:.2f} s, status {hit[1]}' if hit else 'never seen') + end)
        if end:
            bot = await Gateway(http, args.token).open()
            await bot.identify()
    await bot.close()
    game = {'name': 'old game', 'type': 0}
    bot = await Gateway(http, args.token).open()
    await bot.identify(presence={'status': 'dnd', 'game': game, 'since': 0, 'afk': False})
    await asyncio.sleep(3)
    print(
        '  IDENTIFY with `game` in place of `activities`:',
        'seen, status ' + seen('old game')[1] if seen('old game') else 'never seen',
    )
    await bot.send(3, {'status': 'idle', 'game': game | {'name': 'old update'}, 'since': None, 'afk': False})
    await asyncio.sleep(4)
    print('  presence update with `game`:', 'seen, status ' + seen('old update')[1] if seen('old update') else 'never seen')
    await asyncio.gather(bot.close(), see.close())


async def members(http, args, b_file):
    """Requests for members that the docs leave open. Needs the members intent."""
    bot = await Gateway(http, args.token, intents=1 | 1 << 1 | 1 << 8).open()
    await bot.identify()
    await asyncio.sleep(2)
    me = next(e[3] for e in bot.log if e[2] == 'READY')['user']
    g = args.server
    for label, d in (
        ('all members', {'query': '', 'limit': 0}),
        ('all members, again at once', {'query': '', 'limit': 0}),
        ('own name in capitals', {'query': me['username'].upper(), 'limit': 5}),
        ('own name, limit 0', {'query': me['username'], 'limit': 0}),
        ('a prefix nobody has', {'query': 'zzzzqqqq', 'limit': 5}),
        ('own ID twice', {'user_ids': [me['id'], me['id']], 'limit': 0}),
        ('an ID that is nobody', {'user_ids': ['1'], 'limit': 0}),
        ('an empty list of IDs', {'user_ids': [], 'limit': 0}),
        ('neither query nor IDs', {'limit': 0}),
        ('nonce of 33 bytes', {'query': me['username'], 'limit': 1, 'nonce': 'n' * 33}),
        ('nonce as a number', {'query': me['username'], 'limit': 1, 'nonce': 5}),
        ('a server the bot is not in', {'guild_id': '1', 'query': 'a', 'limit': 1}),
    ):
        start = time.monotonic()
        nonce = {} if 'nonce' in d else {'nonce': 'x'}
        await bot.send(8, {'guild_id': g} | nonce | d)
        got = await bot.until(lambda e: e[2] in ('GUILD_MEMBERS_CHUNK', 'RATE_LIMITED'), start, 3)
        if not got:
            text = f'closed with {bot.close_code}' if bot.closed.is_set() else 'no answer within 3 s'
        elif got[2] == 'RATE_LIMITED':
            text = (
                'RATE_LIMITED '
                + json.dumps({k: v for k, v in got[3].items() if k != 'meta'})
                + ' meta: '
                + ', '.join(got[3].get('meta', {}))
            )
        else:
            c = got[3]
            text = f'chunk {c["chunk_index"] + 1} of {c["chunk_count"]}, {len(c["members"])} members, not_found {c.get("not_found")}, nonce {c.get("nonce")!r}'
        print(f'  {label}: {text}')
        if bot.closed.is_set():
            bot = await Gateway(http, args.token, intents=bot.intents).open()
            await bot.identify()
    await bot.close()


async def intents(http, args, b_file):
    """Does READY get followed by GUILD_CREATE without the guilds intent? The last login has the intent, as a control.

    Prints only the names of the events, because the bot can be in other servers, too."""
    for label, value in (('no intents', 0), ('only the members intent', 1 << 1), ('only the guilds intent', 1)):
        bot = await Gateway(http, args.token, value).open()
        await bot.identify()
        await asyncio.sleep(12)
        print(f'  {label}: {sorted({e[2] for e in bot.log if e[1] == 0})}')
        await bot.close()


async def refused(http, args, b_file):
    """Which refused logins use up one of the logins of the day?"""
    rest = Rest(http, args.token)
    await asyncio.sleep(5)  # asking for the number of logins is allowed twice in 5 s
    before, _ = await logins_left(rest)
    for _ in range(3):
        for label, extra in (('unknown intent 1 << 40', {'intents': 1 << 40}), ('shard [2, 2]', {'shard': [2, 2]})):
            link = await Gateway(http, args.token).open()
            await link.identify(**extra)
            await asyncio.sleep(5)
            left, _ = await logins_left(rest)
            print(f'  {label}: closed with {link.close_code}, logins used: {before - left}')
            before = left
            await link.close()


async def order(http, args, b_file, rounds=15):
    """What comes first after a message was sent: its MESSAGE_CREATE or the reply to the request?"""
    rest = Rest(http, args.token)
    bot = await Gateway(http, args.token, 1 | 1 << 9).open()
    await bot.identify()
    leads = []
    async with channels(rest, args.server, 'order') as (channel,):
        for number in range(rounds):
            start = time.monotonic()
            message = (await rest('POST', f'/channels/{channel}/messages', {'content': str(number)})).body['id']
            replied = time.monotonic()
            event = await bot.until(lambda e: e[2] == 'MESSAGE_CREATE' and e[3]['id'] == message, start)
            if event:
                leads.append((replied - event[0]) * 1000)
            await asyncio.sleep(1.05)
    print(f'  the event came first {sum(lead > 0 for lead in leads)} of {rounds} times, {rounds - len(leads)} never came')
    if leads:
        print(f'  from the event to the reply: {min(leads):.0f} to {max(leads):.0f} ms')
    await bot.close()


async def compressed(http, args, b_file):
    """Which messages are compressed if the address has no `compress=` and IDENTIFY has `compress: true`?

    Needs the presence and message content intents."""
    rest = Rest(http, args.token)
    async with channels(rest, args.server, 'compressed') as (channel,):
        for url, compress in ((GATEWAY.partition('?')[0], True), (GATEWAY, True), (GATEWAY, False)):
            bot = await Gateway(http, args.token, 1 | 1 << 8 | 1 << 9 | 1 << 15).open(url)
            await bot.identify(compress=compress)
            await bot.until(lambda e: e[2] == 'GUILD_CREATE', since=1)
            await bot.send(1, None)
            await bot.send(3, {'since': None, 'activities': [], 'status': 'online', 'afk': False})
            await bot.send(8, {'guild_id': args.server, 'query': 'zzzzqqqq', 'limit': 1})
            for length in (1, 1000, 2000):
                start = time.monotonic()
                await rest('POST', f'/channels/{channel}/messages', {'content': 'a' * length})
                await bot.until(lambda e: e[2] == 'MESSAGE_CREATE', start)
                await asyncio.sleep(1.05)
            print(f'  {url.partition("gg")[2] or url}, compress: {compress}')
            for name, size, packed in bot.sizes:
                print(f'    {name}: {size} bytes of JSON,', f'zlib, {packed} bytes' if packed else 'text')
            await bot.close()


PARTS = {
    f.__name__: f
    for f in (
        resume, replay, twice, closes, silent, presence_limit, presence_fields, members, intents, refused, order,
        compressed, lifetime
    )
}  # fmt: skip


async def main():
    args = arguments(__doc__, second_bot=True).parse_args()
    async with aiohttp.ClientSession() as http:
        print('logins left:', *[await logins_left(Rest(http, file)) for file in (args.token, args.token_b)])
        for name in args.only or PARTS:
            print(f'\n===== {name}: {PARTS[name].__doc__}', flush=True)
            await PARTS[name](http, args, args.token_b)
        print('\nlogins left:', *[await logins_left(Rest(http, file)) for file in (args.token, args.token_b)])


if __name__ == '__main__':
    asyncio.run(main())
