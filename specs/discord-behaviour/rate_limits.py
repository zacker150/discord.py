"""Which rule do Discord's rate limits follow?

Sends small groups of requests to one route at a time and compares each reply with this rule. A bucket stores one time, `full`.
A request that arrives at `now` moves it: full = max(full, now) + step. It is refused if that would be later than
now + limit * step. The headers follow from it: `Reset` is `full`, `Remaining` is how many steps still fit."""

import asyncio
import collections
import math
import time

import aiohttp

from common import Rest, arguments, channels, paced

SLACK = 0.012  # seconds by which Discord's rounded times may be off


async def group(rest, count, gap, send):
    """`count` requests that start `gap` seconds apart. With a gap of None each one waits for the reply before it."""
    first = len(rest.records)
    if gap is None:
        for i in range(count):
            await send(i)
    else:
        tasks = []
        for i in range(count):
            tasks.append(asyncio.create_task(send(i)))
            await asyncio.sleep(gap)
        await asyncio.gather(*tasks)
    return rest.records[first:]


def show(title, records):
    print(f'\n{title}')
    for r in sorted(records, key=lambda r: r['reset'] - r['after']):
        extra = f'  429: body {r["retry_body"]}, header {r["retry_header"]}, {r["scope"]}' if r['status'] == 429 else ''
        now = r['reset'] - r['after']
        print(
            f'  {now % 1000:7.3f}  {r["remaining"]:.0f}/{r["limit"]:.0f}  after {r["after"]:.3f}  reset {r["reset"] % 1000:7.3f}{extra}'
        )


def compare(name, records, step):
    """Count the replies that fit the rule."""
    limit = records[0]['limit']
    good = collections.Counter()
    full = 0.0
    for r in sorted(records, key=lambda r: (r['reset'], r['status'])):
        now = r['reset'] - r['after']
        room = limit * step - r['after']
        if r['status'] == 429:
            good['retry_after', abs(r['retry_body'] - (r['after'] - (limit - 1) * step)) <= SLACK] += 1
            continue
        good['remaining', any(math.floor((room + s) / step) == r['remaining'] for s in (-SLACK, 0, SLACK))] += 1
        good['reset', abs(r['reset'] - (max(full, now) + step)) <= 2 * SLACK] += 1
        full = r['reset']
    print(
        f'RULE {name}: step {step} s, {len(records)} replies,',
        ', '.join(f'{k} {"fits" if v else "DIFFERS"} {n}' for (k, v), n in sorted(good.items())),
    )


async def survey(rest, server, application):
    """One request per route: its limit, its step and its bucket."""
    async with channels(rest, server, 'survey') as (channel,):
        c, g = f'/channels/{channel}', f'/guilds/{server}'
        message = (await rest('POST', f'{c}/messages', {'content': 'survey'}, label='POST message')).body['id']
        more = [(await rest('POST', f'{c}/messages', {'content': 'survey'})).body['id'] for _ in range(4)]
        m, up = f'{c}/messages/{message}', '%F0%9F%91%8D'
        hook = (await rest('POST', f'{c}/webhooks', {'name': 'survey'}, label='POST webhook')).body
        rest.secrets.append(hook['token'])
        w = f'/webhooks/{hook["id"]}/{hook["token"]}'
        sent = (await rest('POST', f'{w}?wait=true', {'content': 'survey'}, auth=False, label='execute webhook')).body['id']
        commands = f'/applications/{application}{g}/commands'
        command = (
            await rest('POST', commands, {'name': 'zz-survey', 'description': 'x', 'type': 1}, label='POST server command')
        ).body['id']
        try:
            for label, method, path, body in (
                ('GET message', 'GET', m, None),
                ('GET messages', 'GET', f'{c}/messages', None),
                ('PATCH message', 'PATCH', m, {'content': 'edited'}),
                ('typing', 'POST', f'{c}/typing', None),
                ('PUT reaction', 'PUT', f'{m}/reactions/{up}/@me', None),
                ('DELETE own reaction', 'DELETE', f'{m}/reactions/{up}/@me', None),
                ('GET reactions', 'GET', f'{m}/reactions/{up}', None),
                ('DELETE all reactions', 'DELETE', f'{m}/reactions', None),
                ('pin', 'PUT', f'{c}/messages/pins/{message}', None),
                ('unpin', 'DELETE', f'{c}/messages/pins/{message}', None),
                ('GET pins', 'GET', f'{c}/messages/pins', None),
                ('POST thread from message', 'POST', f'{m}/threads', {'name': 'survey'}),
                ('PUT overwrite', 'PUT', f'{c}/permissions/{server}', {'type': 0, 'deny': str(1 << 10 | 1 << 20)}),
                ('GET channel', 'GET', c, None),
                ('PATCH channel topic', 'PATCH', c, {'topic': 'survey'}),
                ('DELETE message', 'DELETE', m, None),
                ('bulk delete', 'POST', f'{c}/messages/bulk-delete', {'messages': more}),
                ('GET webhook message', 'GET', f'{w}/messages/{sent}', None),
                ('PATCH webhook message', 'PATCH', f'{w}/messages/{sent}', {'content': 'edited'}),
                ('DELETE webhook message', 'DELETE', f'{w}/messages/{sent}', None),
                ('GET webhook with token', 'GET', w, None),
                ('PATCH webhook with token', 'PATCH', w, {'name': 'renamed'}),
                ('GET server commands', 'GET', commands, None),
                ('PATCH server command', 'PATCH', f'{commands}/{command}', {'description': 'y'}),
                ('GET server', 'GET', g, None),
                ('GET server channels', 'GET', f'{g}/channels', None),
                ('GET member', 'GET', f'{g}/members/{application}', None),
                ('GET members', 'GET', f'{g}/members?limit=1', None),
                ('GET roles', 'GET', f'{g}/roles', None),
                ('GET gateway/bot', 'GET', '/gateway/bot', None),
            ):
                if 'reaction' in label:
                    await asyncio.sleep(0.4)  # these share a limit of 1
                await rest(method, path, body, auth=not path.startswith('/webhooks/'), label=label)
        finally:
            await rest('DELETE', f'{commands}/{command}', label='DELETE server command')
    seen = {}
    print(f'\n{"route":28} status limit remaining after  bucket')
    for r in rest.records:
        if r['label'].startswith(('POST /', 'DELETE /')):
            continue
        letter = seen.setdefault(r['bucket'], f'#{len(seen) + 1}') if r['bucket'] else 'no headers'
        print(
            f'{r["label"]:28} {r["status"]} {r["limit"] or 0:6.0f} {r["remaining"] or 0:6.0f} {r["after"] or 0:8.3f}  {letter}'
        )


async def messages(rest, server, application):
    """POST message: one after the other, at once, at the pace of the steps, and one on purpose too early."""
    async with channels(rest, server, 'messages', 'burst') as (one, two):

        def say(channel):
            path = f'/channels/{channel}/messages'
            return lambda i: rest('POST', path, {'content': f'{i}'}, label='POST message')

        everything = []
        a = await group(rest, 5, None, say(one))
        show('5 messages, one after the other', a)
        # A fixed window would now be closed until its end. The rule has room for one more after every step.
        wait = a[-1]['reset'] - 4 - time.time() + 0.15
        await asyncio.sleep(max(wait, 0))
        b = await group(rest, 6, 1.03, say(one))
        show(f'after {max(wait, 0):.2f} s: 6 messages, one per second', b)
        c = await group(rest, 6, 0, say(two))
        show('6 messages at once in a fresh channel', c)
        await asyncio.sleep(max(x['retry_body'] or 0 for x in c) + 0.1)
        d = await group(rest, 1, None, say(two))
        show('one more after `retry_after`', d)
        for part, channel in ((a + b, 'sequential'), (c + d, 'burst')):
            compare(f'POST message, {channel}', part, 1.0)
        everything += a + b + c + d
        print('buckets:', len({r['bucket'] for r in everything}), 'via:', {r['via'] for r in everything})


async def edits(rest, server, application):
    """Edits and deletions of messages, and whether they share the count with sending."""
    async with channels(rest, server, 'edits') as (channel,):
        c = f'/channels/{channel}/messages'
        ids = [(await rest('POST', c, {'content': f'{i}'}, label='POST message')).body['id'] for i in range(4)]
        sent = rest.records[-4:]
        a = await group(
            rest, 5, 0, lambda i: rest('PATCH', f'{c}/{ids[i % 4]}', {'content': f'edit {i}'}, label='PATCH message')
        )
        show('5 edits at once, right after 4 messages', a)
        compare('PATCH message', a, 1.0)
        b = await group(rest, 4, 0, lambda i: rest('DELETE', f'{c}/{ids[i]}', label='DELETE message'))
        show('4 deletions at once, right after that', b)
        print('buckets of send, edit, delete:', *({r['bucket'] for r in x} for x in (sent, a, b)))


async def reactions(rest, server, application):
    """A limit of 1. The four reaction routes one after the other."""
    async with channels(rest, server, 'reactions') as (channel,):
        message = (await rest('POST', f'/channels/{channel}/messages', {'content': 'x'})).body['id']
        base, up = f'/channels/{channel}/messages/{message}/reactions', '%F0%9F%91%8D'
        routes = [('PUT', f'/{up}/@me'), ('DELETE', f'/{up}/@me'), ('DELETE', f'/{up}'), ('DELETE', '')]
        a = await group(rest, 12, 0.5, lambda i: rest(routes[i % 4][0], base + routes[i % 4][1], label='reaction'))
        show('12 requests on 4 reaction routes, one every 0.5 s', a)
        compare('reactions', a, 0.25)
        print('buckets:', len({r['bucket'] for r in a}))


async def webhooks(rest, server, application):
    """Webhook messages, edits and deletions: one after the other, then at once."""
    async with channels(rest, server, 'webhooks') as (channel,):
        hook = (await rest('POST', f'/channels/{channel}/webhooks', {'name': 'test'})).body
        rest.secrets.append(hook['token'])
        w, ids = f'/webhooks/{hook["id"]}/{hook["token"]}', []

        async def send(i):
            reply = await rest('POST', f'{w}?wait=true', {'content': f'{i}'}, auth=False, label='execute webhook')
            if reply.status == 200:
                ids.append(reply.body['id'])

        a = await group(rest, 8, None, send)
        show('8 messages, one after the other', a)
        edit = lambda i: rest('PATCH', f'{w}/messages/{ids[i]}', {'content': f'edit {i}'}, auth=False, label='edit')  # noqa: E731
        b = await group(rest, 3, None, edit)
        show('3 edits right after that', b)
        await asyncio.sleep(3)
        c = await group(rest, 5, 0, send)
        show('5 messages at once', c)
        await asyncio.sleep(0.5)
        d = await group(rest, 3, 0.5, lambda i: rest('DELETE', f'{w}/messages/{ids[i]}', auth=False, label='delete'))
        show('3 deletions half a second later, one every 0.5 s', d)
        compare('webhook messages, edits and deletions as one bucket', a + b + c + d, 0.4)
        print('buckets of send, edit, delete:', *({r['bucket'] for r in x} for x in (a + c, b, d)))


async def kinds(rest, server, application):
    """Three requests per limited route, 0.4 s apart. Does `Reset` stay (a fixed window) or move by a step (the rule)?"""
    async with channels(rest, server, 'kinds') as (channel,):
        c, g = f'/channels/{channel}', f'/guilds/{server}'
        ids = [(await rest('POST', f'{c}/messages', {'content': f'{i}'})).body['id'] for i in range(4)]
        m, up, everyone = f'{c}/messages/{ids[0]}', '%F0%9F%91%8D', {'type': 0, 'deny': str(1 << 10 | 1 << 20)}
        commands = f'/applications/{application}{g}/commands'
        made = []
        try:
            for i in range(3):
                body = {'name': f'zz-kinds-{i}', 'description': 'x', 'type': 1}
                made.append((await rest('POST', commands, body, label='POST server command')).body['id'])
                await asyncio.sleep(0.4)
            for label, method, path, body, count in (
                ('GET message', 'GET', m, None, 3),
                ('GET messages', 'GET', f'{c}/messages', None, 3),
                ('typing', 'POST', f'{c}/typing', None, 3),
                ('GET reactions', 'GET', f'{m}/reactions/{up}', None, 3),
                ('pin', 'PUT', f'{c}/messages/pins/%s', None, 3),
                ('GET pins', 'GET', f'{c}/messages/pins', None, 3),
                ('unpin', 'DELETE', f'{c}/messages/pins/%s', None, 3),
                ('POST thread from message', 'POST', f'{c}/messages/%s/threads', {'name': 'kinds'}, 3),
                ('PUT overwrite', 'PUT', f'{c}/permissions/{server}', everyone, 3),
                ('GET server channels', 'GET', f'{g}/channels', None, 3),
                ('GET member', 'GET', f'{g}/members/{application}', None, 3),
                ('GET members', 'GET', f'{g}/members?limit=1', None, 3),
                ('GET gateway/bot', 'GET', '/gateway/bot', None, 2),
            ):
                for i in range(count):
                    await rest(method, path.replace('%s', ids[i]), body, label=label)
                    await asyncio.sleep(0.4)
        finally:
            for command in made:
                await paced(rest, 'DELETE', f'{commands}/{command}', label='DELETE server command')
                await asyncio.sleep(0.4)
    by_label = collections.defaultdict(list)
    for r in rest.records:
        if not r['label'].startswith(('POST /', 'DELETE /', 'GET /')):
            by_label[r['label']].append(r)
    for label, rs in by_label.items():
        moves = [b['reset'] - a['reset'] for a, b in zip(rs, rs[1:])]
        fixed = any(abs(x) < 0.05 for x in moves)
        print(
            f'{label:26} limit {rs[0]["limit"]:3.0f}, first after {rs[0]["after"]:8.3f}, remaining {[int(r["remaining"]) for r in rs]},',
            f'Reset moves by {[round(x, 3) for x in moves]}:', 'FIXED WINDOW' if fixed else 'steps',
        )  # fmt: skip


async def window(rest, server, application):
    """A route with a fixed window, used up completely: 10 requests for members, then two more after `Reset`."""
    send = lambda i: rest('GET', f'/guilds/{server}/members?limit=1', label='members')  # noqa: E731
    a = await group(rest, 10, None, send)
    await asyncio.sleep(max(a[-1]['reset'] - time.time() + 0.15, 0))
    show('10 requests one after the other, then 2 after the reset', a + await group(rest, 2, None, send))


async def rename(rest, server, application):
    """A channel's name and topic share a limit that no header names. Causes one 429."""
    async with channels(rest, server, 'rename') as (channel,):
        for body in ({'name': 'one'}, {'name': 'two'}, {'topic': 'one'}):
            print(' ', body, await rest('PATCH', f'/channels/{channel}', body))
            await asyncio.sleep(1)


async def errors(rest, server, application):
    """Do requests that fail use up the limit?"""
    async with channels(rest, server, 'errors') as (channel,):
        c = f'/channels/{channel}/messages'
        for label, method, path, body in (
            ('sent', 'POST', c, {'content': 'x'}),
            ('empty message', 'POST', c, {'content': ''}),
            ('2001 characters', 'POST', c, {'content': 'x' * 2001}),
            ('sent', 'POST', c, {'content': 'x'}),
            ('edit of an unknown message', 'PATCH', f'{c}/{channel}', {'content': 'x'}),
        ):
            print(f'  {label}:', await rest(method, path, body))


PARTS = {f.__name__: f for f in (survey, kinds, window, rename, errors, messages, edits, reactions, webhooks)}


async def main():
    args = arguments(__doc__).parse_args()
    async with aiohttp.ClientSession() as http:
        for name in args.only or PARTS:
            print(f'\n===== {name}: {PARTS[name].__doc__}')
            rest = Rest(http, args.token, args.out, f'rate-{name}')
            application = (await rest('GET', '/users/@me')).body['id']
            await PARTS[name](rest, args.server, application)
            print('429s:', sum(r['status'] == 429 for r in rest.records), 'of', len(rest.records), 'requests')


if __name__ == '__main__':
    asyncio.run(main())
