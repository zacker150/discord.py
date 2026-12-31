"""Compares what common user code does before and after a change of the library.

python patterns.py <checkout before> <checkout after>

Every pattern of user code runs in every situation and with every kind of interaction, in both checkouts. The change must
keep two rules:
  * an `except` clause that caught an error before still catches it, unless the call now succeeds or an earlier clause
    for InteractionResponded catches it
  * a message that was meant to be private is public only if it was public before

Discord and the clock are those of tests/fakes, in the checkout of this script.
"""

import asyncio
import concurrent.futures
import itertools
import json
import os
import pathlib
import subprocess
import sys
import time

TESTS = pathlib.Path(__file__).parents[2] / 'tests'
KINDS = ('command', 'component', 'modal_submit', 'autocomplete')

# ---- user code. hidden is the visibility that the user asked for ----


def patterns(discord, kind):
    responded, http, not_found = discord.InteractionResponded, discord.HTTPException, discord.NotFound

    class Modal(discord.ui.Modal, title='mine'):
        name = discord.ui.TextInput(label='name')

    def catching(call, *clauses):
        """try: response.<call>(...) except <clause>: followup.send(...)"""

        async def pattern(interaction, hidden):
            try:
                await call(interaction.response, hidden)
                return 'sent'
            except clauses as e:
                caught = next(c.__name__ for c in clauses if isinstance(e, c))
            await interaction.followup.send('mine', ephemeral=hidden)
            return caught

        return pattern

    def ignoring(call, clause):
        """try: response.<call>(...) except <clause>: pass"""

        async def pattern(interaction, hidden):
            try:
                await call(interaction.response, hidden)
                return 'sent'
            except clause:
                return clause.__name__

        return pattern

    def asking(call):
        """if response.is_done(): followup.send(...) else: response.<call>(...)"""

        async def pattern(interaction, hidden):
            if interaction.response.is_done():
                await interaction.followup.send('mine', ephemeral=hidden)
                return 'is_done'
            await call(interaction.response, hidden)
            return 'sent'

        return pattern

    def defers(clause, **how):
        """try: response.defer(...) except <clause>: pass; then followup.send(...)

        The follow-up relies on the defer for its visibility, if that shows "thinking". Other defers do not have one.
        """

        async def pattern(interaction, hidden):
            caught = 'deferred'
            try:
                await interaction.response.defer(ephemeral=hidden, **how)
            except clause:
                caught = clause.__name__
            thinking = how.get('thinking') or kind == 'command'
            await interaction.followup.send('mine', **({} if thinking else {'ephemeral': hidden}))
            return caught

        return pattern

    async def answers_differently(interaction, hidden):
        """Public at first, but the note after InteractionResponded is private."""
        try:
            await interaction.response.send_message('public')
            return 'sent'
        except responded:
            await interaction.followup.send('mine', ephemeral=True)
            return 'InteractionResponded'

    async def context(interaction, hidden):
        ctx = interaction._baton or await interaction.client.get_context(interaction)
        await ctx.send('mine', ephemeral=hidden)
        return 'sent'

    async def context_defers(interaction, hidden):
        ctx = interaction._baton or await interaction.client.get_context(interaction)
        await ctx.defer(ephemeral=hidden)
        await ctx.send('mine')
        return 'sent'

    async def context_types(interaction, hidden):
        ctx = interaction._baton or await interaction.client.get_context(interaction)
        async with ctx.typing(ephemeral=hidden):
            await ctx.send('mine')
        return 'sent'

    def choices(response, hidden):
        return response.autocomplete([])

    if kind == 'autocomplete':
        return {
            'autocomplete': ignoring(choices, ()),
            'autocomplete, except InteractionResponded': ignoring(choices, responded),
            'autocomplete, except HTTPException': ignoring(choices, http),
        }

    def message(response, hidden):
        return response.send_message('mine', ephemeral=hidden)

    calls = {'message': message}
    if kind != 'modal_submit':
        calls['modal'] = lambda response, hidden: response.send_modal(Modal())
    if kind != 'command':
        calls['edit_message'] = lambda response, hidden: response.edit_message(content='edited by mine')
    found = {}
    for name, call in calls.items():
        found[f'{name}, is_done()'] = asking(call)
        found[f'{name}, except InteractionResponded'] = catching(call, responded)
        found[f'{name}, except HTTPException'] = catching(call, http)
    found['message, except InteractionResponded, then HTTPException'] = catching(message, responded, http)
    found['message, except HTTPException, then InteractionResponded'] = catching(message, http, responded)
    found['message, except NotFound'] = ignoring(message, not_found)
    found['message, except InteractionResponded, private note'] = answers_differently
    for thinking in (None,) if kind == 'command' else (False, True):
        name, how = ('defer', {}) if thinking is None else (f'defer(thinking={thinking})', {'thinking': thinking})
        found[f'{name}, followup'] = defers((), **how)
        found[f'{name}, except InteractionResponded: pass, followup'] = defers(responded, **how)
        found[f'{name}, except HTTPException: pass, followup'] = defers(http, **how)
    if kind == 'command':
        found['Context.send'] = context
        found['Context.defer, Context.send'] = context_defers
        found['Context.typing, Context.send'] = context_types
    return found


# ---- the answer that comes first ----


def firsts(discord, kind):
    """Name -> the call, and what its owner follows up with 3 seconds later."""

    class Modal(discord.ui.Modal, title='other'):
        name = discord.ui.TextInput(label='name')

    if kind == 'autocomplete':
        return {'autocomplete': (lambda r: r.autocomplete([]), None)}
    found = {
        'message': (lambda r: r.send_message('first'), None),
        'private message': (lambda r: r.send_message('first', ephemeral=True), None),
    }
    if kind != 'modal_submit':
        found['modal'] = (lambda r: r.send_modal(Modal()), None)
    if kind == 'command':
        found['defer'] = (lambda r: r.defer(), {'content': 'other'})
        found['private defer'] = (lambda r: r.defer(ephemeral=True), {'content': 'other private'})
    else:
        found['edit_message'] = (lambda r: r.edit_message(content='edited'), None)
        found['update defer'] = (lambda r: r.defer(), None)
        # The flag is not sent without "thinking", so the follow-up asks for it
        found['private update defer'] = (lambda r: r.defer(ephemeral=True), {'content': 'other private', 'ephemeral': True})
        found['defer'] = (lambda r: r.defer(thinking=True), {'content': 'other'})
        found['private defer'] = (lambda r: r.defer(thinking=True, ephemeral=True), {'content': 'other private'})
    return found


SITUATIONS = {
    # name: (faults of the requests, in order; is the pattern run by a second delivery of the event?)
    # A fault is what goes wrong with the reply, and whether Discord does the work.
    'race': ([], False),  # another task of the same command answers at the same time
    'late race': ([], False),  # the same, and Discord answers 10062 because more than 3 seconds passed
    'after': ([], False),  # another task answered before
    'lost, asked again': ([(502, True)], False),  # the own first answer was accepted, but its reply got lost
    'lost, timeout': ([('hang', True)], False),
    'lost, disconnect': ([('drop', True)], False),
    'duplicate': ([], True),  # the event is delivered twice, and the other delivery answers first
    # the same, and the pattern's first request gets no clear answer
    'duplicate, lost': ([(None, True), (502, False)], True),
    'duplicate, timeout': ([(None, True), ('hang', True)], True),  # the same, and a defer before the pattern gets no answer
}


def is_known_limit(key):
    """Context may take the other delivery's response for its own. See "What users can still lose" in the README."""
    _, situation, first, pattern, _ = key.split(' | ')
    return situation in ('duplicate, lost', 'duplicate, timeout') and first == 'private defer' and 'Context' in pattern


class World:
    """A bot, and Discord with one interaction in one channel."""

    def __init__(self, kind, faults, late):
        from fakes.http import Fault, Limits, Rest
        from fakes.interactions import Interactions

        self.kind, self.late, self.seen = kind, late, 0
        self.api = Interactions(1, late_code=10062, legacy_modal=True)
        self.rest = Rest(limits=Limits(), delay=0.1)
        for route in ('/interactions/.*', '/webhooks/.*'):
            self.rest.mount(self, ('*', route), interaction=True)
        self.faults = [Fault(what, after=after) for what, after in faults]

    def handle(self, *args, **kwargs):
        self.seen += 1
        if self.late and self.seen == 2:
            self.response.started -= 4
        return self.api.handle(*args, **kwargs)

    def deliver(self):
        """The event. A component or modal belongs to a message."""
        where = dict(user_id=1, guild_id=3, channel_id=2)
        button = dict(type=2, style=1, label='go', custom_id='go')
        panel = dict(content='panel', components=[dict(type=1, components=[button])])
        self.panel = self.api.store.write(panel, time.time(), '2', author=self.api.user)['id']
        if self.kind == 'component':
            return self.api.click(time.time, self.panel, 'go', **where)
        data = dict(id='5', name='go', type=1)
        if self.kind == 'autocomplete':
            data['options'] = [dict(name='option', type=3, value='', focused=True)]
        if self.kind == 'modal_submit':
            click = self.api.click(time.time, self.panel, 'go', **where)
            trigger = self.api.responses[click['token']].metadata()
            data = dict(custom_id='go', components=[])
            return self.api.deliver(time.time, kind=5, data=data, source=self.panel, trigger=trigger, **where)
        return self.api.deliver(time.time, kind=4 if self.kind == 'autocomplete' else 2, data=data, **where)

    async def start(self, discord, commands):
        from discord.webhook.async_ import AsyncWebhookAdapter, async_context

        async_context.set(AsyncWebhookAdapter())  # no locks left from an earlier scenario
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        await self.bot.login('bot')
        self.rest.plans.extend(self.faults)

        @self.bot.hybrid_command()
        async def go(ctx):
            pass

        event = self.deliver()
        self.response = self.api.responses[event['token']]
        # The first and the second delivery
        return [discord.Interaction(data=event, state=self.bot._connection) for _ in range(2)]

    def shown(self, private=(False, True)):
        found = [m for id, m in self.api.messages.items() if id != self.panel and not m['flags'] & 128]
        return [m['content'] for m in found if bool(m['flags'] & 64) in private]


async def outcome(coro):
    """What the caller of `coro` sees: 'returned' or the exception."""
    try:
        await coro
    except Exception as e:
        return e
    return 'returned'


async def cell(discord, commands, world, situation, first, pattern, hidden):
    interaction, again = await world.start(discord, commands)
    target = again if SITUATIONS[situation][1] else interaction
    if world.kind == 'command':
        await world.bot.get_context(interaction)
    call, later = firsts(discord, world.kind)[first]

    async def other():
        response = call(interaction.response)
        await outcome(asyncio.wait_for(response, 1) if 'timeout' in situation else response)
        if later is not None:
            await asyncio.sleep(3)
            await interaction.followup.send(**later)

    async def mine():
        if situation == 'duplicate, timeout':
            early = target.response.autocomplete([]) if world.kind == 'autocomplete' else target.response.defer()
            await outcome(asyncio.wait_for(early, 1))
        return await result_of(discord, pattern, target, hidden)

    if 'race' in situation:
        _, result = await asyncio.gather(outcome(other()), mine())
    else:
        task = asyncio.create_task(outcome(other()))
        await asyncio.sleep(1.5 if situation.startswith('lost') else 0.5)
        result = await mine()
        await task
    await world.bot.close()
    exposed = [m for m in world.shown(private=[False]) if m == 'other private' or (m == 'mine' and hidden)]
    return {'result': result, 'shown': world.shown(), 'exposed': exposed}


async def result_of(discord, pattern, interaction, hidden):
    """What the user code did, or the error that escaped from it."""
    try:
        return await pattern(interaction, hidden)
    except discord.DiscordException as e:
        public = [c.__name__ for c in type(e).__mro__ if c.__module__ == 'discord.errors' and not c.__name__.startswith('_')]
        return f'raises {public[0]} {getattr(e, "code", "")}'.strip()


def observe(kind):
    sys.path.insert(0, str(TESTS))
    import discord
    from discord.ext import commands
    from fakes import clock
    from fakes.http import memory

    out = {'checkout': discord.__file__}
    for situation, first, (name, pattern), hidden in itertools.product(
        SITUATIONS, firsts(discord, kind), patterns(discord, kind).items(), (False, True)
    ):
        if 'private note' in name and not hidden:
            continue
        key = ' | '.join((kind, situation, first, name, 'private' if hidden else 'public'))
        world = World(kind, SITUATIONS[situation][0], late=situation == 'late race')
        with memory(world.rest):
            out[key] = clock.run(cell(discord, commands, world, situation, first, pattern, hidden), patch_datetime=True)
            # Refused requests are what this is about
            world.rest.violations.clear()
            world.rest.plans.clear()
    print(json.dumps(out))


def keeps_rules(before, after):
    broken = []
    if len(after['exposed']) > len(before['exposed']):
        broken.append('PUBLISHED')
    old, new = before['result'], after['result']
    if old != new and not old.startswith('raises') and new.startswith('raises'):
        broken.append('NO LONGER CAUGHT')
    if old == 'HTTPException' and new not in ('HTTPException', 'InteractionResponded', 'sent'):
        broken.append('OTHER CLAUSE')
    if set(before['shown']) - set(after['shown']):
        broken.append('LOST')
    return broken


def main(trees):
    def run(tree, kind):
        env = dict(os.environ, PYTHONWARNINGS='ignore', PYTHONPATH=os.path.abspath(tree))
        return json.loads(
            subprocess.run([sys.executable, __file__, kind], env=env, stdout=subprocess.PIPE, check=True).stdout
        )

    # One process for each checkout and kind, and four at a time
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        results = list(pool.map(run, *zip(*itertools.product(trees, KINDS))))
    before, after = (
        {k: v for part in half for k, v in part.items()} for half in (results[: len(KINDS)], results[len(KINDS) :])
    )
    print('before:', before.pop('checkout'), '\nafter: ', after.pop('checkout'))
    bad = known = 0
    changed = dict.fromkeys(KINDS, 0)
    for key in before:
        rules = keeps_rules(before[key], after[key])
        if rules and is_known_limit(key):
            known, rules = known + 1, []
        if before[key] != after[key]:
            show = [f'{c["result"]}, shows {c["shown"]}, exposes {c["exposed"]}' for c in (before[key], after[key])]
            print(f'{key}\n    before: {show[0]}\n    after:  {show[1]}   {" ".join(rules)}')
            changed[key.split(' | ')[0]] += 1
        bad += bool(rules)
    print(
        f'{len(before)} cases, {sum(changed.values())} changed: {changed}. {bad} break a rule, {known} more are a known limit'
    )
    return bad > 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]) if len(sys.argv) == 3 else observe(sys.argv[1]))
