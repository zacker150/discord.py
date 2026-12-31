"""Which fields do Discord's objects have that the docs don't list, and which listed ones are missing? Prints names only."""

import asyncio
import re

import aiohttp

from common import AGENT, Gateway, Rest, arguments, channels

DOCS = 'https://docs.discord.com/developers/'


async def table(http, page, heading):
    """The fields of one structure in the docs: name -> (optional, nullable)."""
    async with http.get(f'{DOCS}{page}.md', headers={'User-Agent': AGENT}) as reply:
        text = await reply.text()
    part = re.search(rf'^#+ {re.escape(heading)}\s*$(.*?)^#', text, re.M | re.S)
    if not part:
        raise ValueError(f'no "{heading}" in {page}')
    fields = {}
    for line in part[1].splitlines():
        cells = [c.strip() for c in line.replace('\\', '').split('|')[1:-1]]
        if len(cells) > 1 and cells[0].lower() not in ('field', '-', '---') and not set(cells[0]) <= set('-: '):
            name = re.match(r'[\w$]+', cells[0])
            if name:
                fields[name[0]] = '?' in cells[0], cells[1].startswith('?')
    return fields


async def compare(http, name, thing, page, heading, extra=None):
    known = await table(http, page, heading)
    if extra:
        known |= await table(http, 'events/gateway-events', extra)
    print(f'\n{name} ({page}, {heading}{", " + extra if extra else ""}, {len(known)} fields)')
    for title, found in (
        ('not in the docs', [k for k in thing if k not in known]),
        ('required, but missing', [k for k, (optional, _) in known.items() if not optional and k not in thing]),
        ('null, but not nullable in the docs', [k for k in thing if thing[k] is None and k in known and not known[k][1]]),
    ):
        if found:
            print(f'  {title}: {", ".join(sorted(found))}')


async def main():
    args = arguments(__doc__).parse_args()
    async with aiohttp.ClientSession() as http:
        rest, g = Rest(http, args.token), f'/guilds/{args.server}'
        bot = await Gateway(http, args.token, 1 | 1 << 9 | 1 << 10 | 1 << 11).open()
        await bot.identify()

        async def get(path):
            return (await rest('GET', path)).body

        application = await get('/applications/@me')
        async with channels(rest, args.server, 'fields') as (channel,):
            c, start = f'/channels/{channel}', bot.log[-1][0] + 0.001
            message = (await rest('POST', f'{c}/messages', {'content': 'fields'})).body
            await rest('PUT', f'{c}/messages/{message["id"]}/reactions/%F0%9F%91%8D/@me')
            await rest('POST', f'{c}/typing')
            hook = (await rest('POST', f'{c}/webhooks', {'name': 'fields'})).body
            thread = (await rest('POST', f'{c}/messages/{message["id"]}/threads', {'name': 'fields'})).body
            path = f'/applications/{application["id"]}{g}/commands'
            command = (await rest('POST', path, {'name': 'zz-fields', 'description': 'x'})).body
            await rest('DELETE', f'{path}/{command["id"]}')
            await asyncio.sleep(1)
            again = await get(f'{c}/messages/{message["id"]}')
            event = {e[2]: e[3] for e in bot.log if e[1] == 0 and (e[0] > start or e[2] in ('READY', 'GUILD_CREATE'))}
            events = 'events/gateway-events'
            member = await get(f'{g}/members/{application["id"]}')
            for row in (
                ('GET /applications/@me', application, 'resources/application', 'Application Structure'),
                ('GET /users/@me', await get('/users/@me'), 'resources/user', 'User Structure'),
                ('message, reply to POST', message, 'resources/message', 'Message Structure'),
                ('message with a reaction and a thread, GET', again, 'resources/message', 'Message Structure'),
                ('reaction', again['reactions'][0], 'resources/message', 'Reaction Structure'),
                ('text channel', await get(c), 'resources/channel', 'Channel Structure'),
                ('thread', thread, 'resources/channel', 'Channel Structure'),
                ('webhook, reply to POST', hook, 'resources/webhook', 'Webhook Structure'),
                ('server', await get(g), 'resources/guild', 'Guild Structure'),
                ('member', member, 'resources/guild', 'Guild Member Structure'),
                ('role', (await get(f'{g}/roles'))[0], 'topics/permissions', 'Role Structure'),
                ('server command', command, 'interactions/application-commands', 'Application Command Structure'),
                ('READY', event['READY'], events, 'Ready Event Fields'),
                ('TYPING_START', event['TYPING_START'], events, 'Typing Start Event Fields'),
                (
                    'MESSAGE_CREATE',
                    event['MESSAGE_CREATE'],
                    'resources/message',
                    'Message Structure',
                    'Message Create Extra Fields',
                ),
                ('GUILD_CREATE', event['GUILD_CREATE'], 'resources/guild', 'Guild Structure', 'Guild Create Extra Fields'),
                ('MESSAGE_REACTION_ADD', event['MESSAGE_REACTION_ADD'], events, 'Message Reaction Add Event Fields'),
            ):
                await compare(http, *row)
        await bot.close()


if __name__ == '__main__':
    asyncio.run(main())
