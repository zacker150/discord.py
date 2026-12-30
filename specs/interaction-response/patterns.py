"""Compares what common user code does before and after a change of the library.

python patterns.py <checkout before> <checkout after>

Every pattern of user code runs in every situation and with every kind of interaction, in both checkouts. The change must
keep two rules:
  * an `except` clause that caught an error before still catches it, unless the call now succeeds or an earlier clause
    for InteractionResponded catches it
  * a message that was meant to be private is public only if it was public before

The network and the clock are fake, see tests/fake_interactions.py.
"""

import asyncio
import itertools
import json
import os
import pathlib
import subprocess
import sys

TESTS = pathlib.Path(__file__).parents[2] / 'tests'
KINDS = ('command', 'component', 'modal_submit', 'autocomplete')

# ---- user code. hidden is the visibility that the user asked for ----


def patterns(discord, kind):
    responded, http, not_found = discord.InteractionResponded, discord.HTTPException, discord.NotFound

    class Modal(discord.ui.Modal, title='mine'):
        pass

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
        pass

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
    'race': ([], False),  # another task of the same command answers at the same time
    'late race': ([], False),  # the same, and Discord answers 10062 because more than 3 seconds passed
    'after': ([], False),  # another task answered before
    'lost, asked again': (['lost_502'], False),  # the own first answer was accepted, but its reply got lost
    'lost, timeout': (['lost_hang'], False),
    'lost, disconnect': (['lost_disconnect'], False),
    'duplicate': ([], True),  # the event is delivered twice, and the other delivery answers first
    'duplicate, lost': (['ok', 'drop_502'], True),  # the same, and the pattern's first request gets no clear answer
    'duplicate, timeout': (['ok', 'lost_hang'], True),  # the same, and a defer before the pattern gets no answer
}


def is_known_limit(key):
    """Context may take the other delivery's response for its own. See "What users can still lose" in the README."""
    _, situation, first, pattern, _ = key.split(' | ')
    return situation in ('duplicate, lost', 'duplicate, timeout') and first == 'private defer' and 'Context' in pattern


async def cell(fake, kind, situation, first, pattern, hidden):
    faults, twin = SITUATIONS[situation]
    session = fake.FakeSession(faults, late_code=10062)
    if kind == 'command':
        interaction = (await fake.make_context(session)).interaction
    else:
        interaction = fake.make_interaction(fake.make_bot(session), kind=kind)
    target = fake.deliver_again(interaction, kind=kind) if twin else interaction
    call, later = firsts(fake.discord, kind)[first]
    if situation == 'late race':
        handle, seen = session.handle, []

        def slow(*args):
            seen.append(args)
            session.started -= 4 * (len(seen) == 2)
            return handle(*args)

        session.handle = slow

    async def other():
        await fake.outcome(
            asyncio.wait_for(call(interaction.response), 1) if 'timeout' in situation else call(interaction.response)
        )
        if later is not None:
            await asyncio.sleep(3)
            await interaction.followup.send(**later)

    async def mine():
        if situation == 'duplicate, timeout':
            early = target.response.autocomplete([]) if kind == 'autocomplete' else target.response.defer()
            await fake.outcome(asyncio.wait_for(early, 1))
        return await result_of(fake, pattern, target, hidden)

    if 'race' in situation:
        _, result = await asyncio.gather(fake.outcome(other()), mine())
    else:
        task = asyncio.create_task(fake.outcome(other()))
        await asyncio.sleep(1.5 if situation.startswith('lost') else 0.5)
        result = await mine()
        await task
    exposed = [m for m in session.public if m == 'other private' or (m == 'mine' and hidden)]
    return {'result': result, 'shown': session.visible, 'exposed': exposed}


async def result_of(fake, pattern, interaction, hidden):
    """What the user code did, or the error that escaped from it."""
    try:
        return await pattern(interaction, hidden)
    except fake.discord.DiscordException as e:
        public = [c.__name__ for c in type(e).__mro__ if c.__module__ == 'discord.errors' and not c.__name__.startswith('_')]
        return f'raises {public[0]} {getattr(e, "code", "")}'.strip()


def observe():
    sys.path.insert(0, str(TESTS))
    import fake_interactions as fake

    out = {'checkout': fake.discord.__file__}
    for kind in KINDS:
        for situation, first, (name, pattern), hidden in itertools.product(
            SITUATIONS, firsts(fake.discord, kind), patterns(fake.discord, kind).items(), (False, True)
        ):
            if 'private note' in name and not hidden:
                continue
            key = ' | '.join((kind, situation, first, name, 'private' if hidden else 'public'))
            out[key] = fake.run(cell(fake, kind, situation, first, pattern, hidden))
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
    env = dict(os.environ, PYTHONWARNINGS='ignore')
    runs = [
        subprocess.Popen([sys.executable, __file__], env=dict(env, PYTHONPATH=os.path.abspath(tree)), stdout=subprocess.PIPE)
        for tree in trees
    ]
    before, after = (json.loads(run.communicate()[0]) for run in runs)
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
    sys.exit(main(sys.argv[1:]) if len(sys.argv) == 3 else observe())
