"""Compares what common user code does before and after a change of the library.

python patterns.py <checkout before> <checkout after>

Every pattern of user code runs in every situation, in both checkouts. The change must keep two rules:
  * an `except` clause that caught an error before still catches it, unless the call now succeeds or an earlier clause
    for InteractionResponded catches it
  * a message that was meant to be private is public only if it was public before
"""

import asyncio
import itertools
import json
import os
import pathlib
import subprocess
import sys

# ---- user code. `say(content)` sends; hidden is the visibility that the user asked for ----


def patterns(discord):
    responded, http, not_found = discord.InteractionResponded, discord.HTTPException, discord.NotFound

    def catching(*clauses):
        """try: response.send_message(...) except <clause>: followup.send(...)"""

        async def pattern(interaction, hidden):
            try:
                await interaction.response.send_message('mine', ephemeral=hidden)
                return 'sent'
            except clauses as e:
                caught = next(c.__name__ for c in clauses if isinstance(e, c))
            await interaction.followup.send('mine', ephemeral=hidden)
            return caught

        return pattern

    async def not_found_is_ignored(interaction, hidden):
        try:
            await interaction.response.send_message('mine', ephemeral=hidden)
            return 'sent'
        except not_found:
            return 'NotFound'

    async def asks_is_done(interaction, hidden):
        if interaction.response.is_done():
            await interaction.followup.send('mine', ephemeral=hidden)
            return 'is_done'
        await interaction.response.send_message('mine', ephemeral=hidden)
        return 'sent'

    def defers(clause):
        """try: response.defer(...) except <clause>: pass; then followup.send(...), which relies on the defer"""

        async def pattern(interaction, hidden):
            caught = 'deferred'
            try:
                await interaction.response.defer(ephemeral=hidden)
            except clause as e:
                caught = clause.__name__ if isinstance(e, clause) else ''
            await interaction.followup.send('mine')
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

    return {
        'is_done()': asks_is_done,
        'except InteractionResponded': catching(responded),
        'except HTTPException': catching(http),
        'except InteractionResponded, then HTTPException': catching(responded, http),
        'except HTTPException, then InteractionResponded': catching(http, responded),
        'except NotFound': not_found_is_ignored,
        'defer, except InteractionResponded: pass, followup': defers(responded),
        'defer, except HTTPException: pass, followup': defers(http),
        'defer, followup': defers(()),
        'Context.send': context,
        'Context.defer, Context.send': context_defers,
        'except InteractionResponded, private note': answers_differently,
    }


SITUATIONS = {
    'race': 'another task of the same command answers at the same time',
    'late race': 'the same, and Discord answers 10062 because more than 3 seconds passed',
    'after': 'another task answered before',
    'lost': 'the own first answer was accepted, but its reply got lost',
    'duplicate': 'the event is delivered twice, and the other delivery answers first',
    'duplicate, lost': 'the same, and the first attempt of the second delivery gets no clear answer',
}
# Context may take the other delivery's response for its own here. See "What users can still lose" in the README.
KNOWN_LIMIT = 'duplicate, lost | '
FIRST = {
    'defer': lambda r: r.defer(),
    'private defer': lambda r: r.defer(ephemeral=True),
    'message': lambda r: r.send_message('first'),
    'private message': lambda r: r.send_message('first', ephemeral=True),
}


async def cell(fake, situation, first, pattern, hidden):
    faults = {'lost': ['lost_502'], 'duplicate, lost': ['ok', 'drop_502']}
    server = fake.FakeDiscord(faults.get(situation, ()), late_code=10062)
    interaction = (await fake.make_context(server)).interaction
    if situation == 'late race':
        handle, seen = server.handle, []

        def slow(*args):
            seen.append(args)
            server.started -= 4 * (len(seen) == 2)
            return handle(*args)

        server.handle = slow

    async def other():
        """The other answer. After a defer, its owner follows up a little later, with the same visibility."""
        try:
            await FIRST[first](interaction.response)
        except fake.discord.HTTPException:
            pass  # lost
        if 'defer' in first:
            await asyncio.sleep(3)
            await interaction.followup.send('other private' if 'private' in first else 'other')

    def mine():
        return fake.outcome(pattern(target, hidden))

    target = fake.deliver_again(interaction) if 'duplicate' in situation else interaction
    if 'race' in situation:
        _, result = await asyncio.gather(fake.outcome(other()), mine_value(fake, pattern, target, hidden))
    else:
        task = asyncio.create_task(fake.outcome(other()))
        await asyncio.sleep(1.5 if situation == 'lost' else 0.5)
        result = await mine_value(fake, pattern, target, hidden)
        await task
    exposed = [m for m in server.public if m == 'other private' or (m == 'mine' and hidden)]
    return {'result': result, 'shown': server.visible, 'exposed': exposed}


async def mine_value(fake, pattern, interaction, hidden):
    """What the user code did, or the error that escaped from it."""
    try:
        return await pattern(interaction, hidden)
    except Exception as e:
        kinds = (
            [type(e).__name__]
            if not isinstance(e, fake.discord.DiscordException)
            else [c.__name__ for c in type(e).__mro__ if c.__module__ == 'discord.errors' and not c.__name__.startswith('_')]
        )
        return f'raises {kinds[0]} {getattr(e, "code", "")}'.strip()


def observe():
    import fake_discord as fake

    out = {}
    for situation, first, (name, pattern), hidden in itertools.product(
        SITUATIONS, FIRST, patterns(fake.discord).items(), (False, True)
    ):
        if name == 'except InteractionResponded, private note' and not hidden:
            continue
        out[' | '.join((situation, first, name, 'private' if hidden else 'public'))] = fake.run(
            cell(fake, situation, first, pattern, hidden)
        )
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
        subprocess.Popen([sys.executable, __file__], env=dict(env, DISCORD_PY=os.path.abspath(tree)), stdout=subprocess.PIPE)
        for tree in trees
    ]
    before, after = (json.loads(run.communicate()[0]) for run in runs)
    bad = known = 0
    for key in before:
        rules = keeps_rules(before[key], after[key])
        if rules and key.startswith(KNOWN_LIMIT) and '| Context' in key:
            known, rules = known + 1, []
        if rules or before[key] != after[key]:
            show = [f'{c["result"]}, shows {c["shown"]}, exposes {c["exposed"]}' for c in (before[key], after[key])]
            print(f'{key}\n    before: {show[0]}\n    after:  {show[1]}   {" ".join(rules)}')
        bad += bool(rules)
    changed = sum(before[k] != after[k] for k in before)
    print(f'{len(before)} cases, {changed} changed, {bad} break a rule, {known} more are a known limit')
    return bad > 0


if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    sys.exit(main(sys.argv[1:]) if len(sys.argv) == 3 else observe())
