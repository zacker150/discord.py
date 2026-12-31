"""Which unusual REST requests does Discord accept, and with which error does it refuse the others?"""

import asyncio
import time

import aiohttp

from common import Rest, arguments, channels, paced

V2, TEXT = 1 << 15, [{'type': 10, 'content': 'temporary test'}]


async def components(rest, server, application):
    """Messages with the flag IS_COMPONENTS_V2 and fields that the docs forbid next to it."""
    async with channels(rest, server, 'components') as (channel,):
        c = f'/channels/{channel}/messages'
        hook = (await rest('POST', f'/channels/{channel}/webhooks', {'name': 'test'})).body
        rest.secrets.append(hook['token'])
        w = f'/webhooks/{hook["id"]}/{hook["token"]}?wait=true&with_components=true'
        empty = (
            {'content': ''},
            {'content': None},
            {'embeds': []},
            {'embeds': None},
            {'sticker_ids': []},
            {'sticker_ids': None},
        )
        full = ({'content': 'x'}, {'embeds': [{'title': 'x'}]})
        for extra in ({}, *empty, {'poll': None}, {'shared_client_theme': None}, *full):
            print('  POST message', extra, await paced(rest, 'POST', c, {'flags': V2, 'components': TEXT} | extra))
        for extra in ({}, *empty[:4], *full):
            body = {'flags': V2, 'components': TEXT} | extra
            print('  webhook     ', extra, await paced(rest, 'POST', w, body, auth=False, label='webhook'))
        for extra in ({}, {'content': ''}, {'content': None}):
            old = (await paced(rest, 'POST', c, {'content': 'old text'})).body['id']
            body = {'flags': V2, 'components': TEXT} | extra
            print('  PATCH a message with content', extra, await paced(rest, 'PATCH', f'{c}/{old}', body, label='PATCH'))


async def agents(rest, server, application):
    """User-Agent headers."""
    for agent in (
        'DiscordBot (https://github.com/Rapptz/discord.py, 2.8)',
        'DiscordBot (https://github.com/Rapptz/discord.py 2.8) Python/3.14 aiohttp/3.14',
        'Python/3.14 aiohttp/3.14',
        'something',
        '',
    ):
        print(f'  {agent!r}:', await rest('GET', '/users/@me', agent=agent))


async def versions(rest, server, application):
    """API versions in the path. A message without content shows which error format a version has."""
    async with channels(rest, server, 'versions') as (channel,):
        for version in ('/v3', '/v5', '/v6', '/v7', '/v8', '/v9', '/v10', '/v11', ''):
            base = 'https://discord.com/api' + version
            reply = await rest('GET', '/users/@me', base=base)
            print(f'  /api{version}:', reply, end='')
            if reply.status == 200:
                print(
                    ' | error format:',
                    (await paced(rest, 'POST', f'/channels/{channel}/messages', {'embeds': 5}, base=base)).body,
                    end='',
                )
            print()


async def webhooks(rest, server, application):
    """Spellings of `wait`, wrong tokens, a deleted webhook, messages in threads."""
    async with channels(rest, server, 'webhooks') as (channel,):
        hook = (await rest('POST', f'/channels/{channel}/webhooks', {'name': 'test'})).body
        rest.secrets.append(hook['token'])
        w = f'/webhooks/{hook["id"]}/{hook["token"]}'
        for wait in ('True', 'true', '1', 'TRUE', 'yes', 'False', '0', ''):
            print(
                f'  wait={wait}:',
                await paced(rest, 'POST', f'{w}?wait={wait}', {'content': 'x'}, auth=False, label='webhook'),
            )
        for label, method, path, body in (
            ('empty message', 'POST', w, {'content': ''}),
            ('token not-a-token', 'POST', f'/webhooks/{hook["id"]}/not-a-token', {'content': 'x'}),
            ('unknown message', 'PATCH', f'{w}/messages/{channel}', {'content': 'x'}),
        ):
            print(f'  {label}:', await paced(rest, method, path, body, auth=False, label='webhook'))
        thread = (await rest('POST', f'/channels/{channel}/threads', {'name': 'test', 'type': 11})).body['id']
        sent = (
            await paced(rest, 'POST', f'{w}?wait=true&thread_id={thread}', {'content': 'x'}, auth=False, label='webhook')
        ).body['id']
        for query in ('', f'?thread_id={thread}'):
            print(
                f'  GET a message in a thread, {query[:10] or "no thread_id"}:',
                await rest('GET', f'{w}/messages/{sent}{query}', auth=False),
            )
        await rest('DELETE', w, auth=False)
        print('  deleted webhook:', await paced(rest, 'POST', w, {'content': 'x'}, auth=False, label='webhook'))


async def files(rest, server, application):
    """Edits that add a file without naming the attachments that are already there."""
    async with channels(rest, server, 'files') as (channel,):
        c = f'/channels/{channel}/messages'

        def form(name):
            data = aiohttp.FormData()
            data.add_field('files[0]', b'test', filename=name)
            return data

        first = await rest('POST', c, data=form('one.txt'))
        print('  sent:', [a['filename'] for a in first.body['attachments']])
        second = await rest('PATCH', f'{c}/{first.body["id"]}', data=form('two.txt'))
        print('  edit with a second file and no attachments field:', [a['filename'] for a in second.body['attachments']])
        third = await rest('PATCH', f'{c}/{first.body["id"]}', {'content': 'y'})
        print('  edit of the text only:', [a['filename'] for a in third.body['attachments']])
        fourth = await rest('PATCH', f'{c}/{first.body["id"]}', {'content': 'z', 'attachments': None})
        print('  edit with attachments null:', [a['filename'] for a in fourth.body['attachments']])


async def nonces(rest, server, application, delays=(1, 60, 120, 180, 240, 300, 420, 600)):
    """How long does `enforce_nonce` remember a nonce? One nonce for each delay, sent twice."""
    async with channels(rest, server, 'nonces') as (channel,):
        c = f'/channels/{channel}/messages'

        async def send(i):
            body = {'content': 'x', 'nonce': f'nonce-{i}', 'enforce_nonce': True}
            return time.time(), (await paced(rest, 'POST', c, body)).body['id']

        first = []
        for i in range(len(delays)):
            first.append(await send(i))
            await asyncio.sleep(1.1)
        for i, delay in enumerate(delays):
            await asyncio.sleep(max(first[i][0] + delay - time.time(), 0))
            again = await send(i)
            same = 'the first message again' if again[1] == first[i][1] else 'a new message'
            print(f'  after {again[0] - first[i][0]:.0f} s: {same}', flush=True)
        for label, nonce in (('26 characters', 'n' * 26), ('an integer', 5), ('a fraction', 1.5)):
            reply = await paced(rest, 'POST', c, {'content': 'x', 'nonce': nonce})
            print(f'  nonce of {label}:', reply, repr(reply.body.get('nonce')))


async def commands(rest, server, application):
    """Commands of the test server: null fields, fields that are only for global commands, and what PUT and POST keep."""
    path = f'/applications/{application}/guilds/{server}/commands'
    before = (await rest('GET', path)).body
    if before:
        return print('  skipped: the bot has commands in this server')
    base = {'name': 'zz-test', 'description': 'temporary test', 'type': 1}
    try:
        for extra in (
            {}, {'description': 'again'}, {'integration_types': None}, {'contexts': None}, {'default_member_permissions': None},
            {'contexts': [0]}, {'contexts': [0, 1, 2]}, {'integration_types': [0]}, {'integration_types': 'text'},
            {'dm_permission': None}, {'nsfw': None}, {'options': None}, {'name': 'ZZ-Test'},
        ):  # fmt: skip
            reply = await paced(rest, 'POST', path, base | extra, label='POST command')
            shown = {k: reply.body.get(k, 'absent') for k in ('contexts', 'integration_types')} if reply.status < 300 else ''
            print('  POST', extra, reply, shown, 'id', reply.body.get('id', '')[-4:])
        for label, body in (
            ('same name, no id', [base]),
            ('same name, other type', [{'name': 'zz-test', 'type': 3}]),
            ('two equal ones', [base, base]),
            ('empty', []),
        ):
            reply = await paced(rest, 'PUT', path, body, label='PUT commands')
            print(f'  PUT {label}:', reply, [c['id'][-4:] for c in reply.body] if reply.status == 200 else '')
        print('  DELETE an unknown command:', await rest('DELETE', f'{path}/{application}'))
    finally:
        for command in (await rest('GET', path)).body:
            if command['name'] in ('zz-test', 'ZZ-Test'):
                await paced(rest, 'DELETE', f'{path}/{command["id"]}', label='DELETE command')


PARTS = {f.__name__: f for f in (components, agents, versions, webhooks, files, commands, nonces)}


async def main():
    args = arguments(__doc__).parse_args()
    async with aiohttp.ClientSession() as http:
        for name in args.only or PARTS:
            print(f'\n===== {name}: {PARTS[name].__doc__}', flush=True)
            rest = Rest(http, args.token, args.out, f'accepts-{name}')
            application = (await rest('GET', '/users/@me')).body['id']
            await PARTS[name](rest, args.server, application)


if __name__ == '__main__':
    asyncio.run(main())
