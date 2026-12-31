"""max_concurrency and cooldowns do what the TLA+ models in specs/command-concurrency do, step by step.

Set LIMITS_LONG=1 for longer random runs. specs/command-concurrency/walk.py walks the graphs of the larger configs.
"""

import os
import random

import pytest
from discord.ext import commands

from fakes import payloads
from fakes.clock import fake_clock, until
from limits_application import BOT, CATEGORY_A, GUILD, HIGH_ROLE, LOW_ROLE, Application, World
from limits_walk import ConcurrencyTour, CooldownTour, Limits, Mismatch, StockOrder, exactly, graph, small_walks

LONG = os.getenv('LIMITS_LONG') == '1'


@pytest.mark.parametrize('name', graph.SMALL)
def test_graph_belongs_to_the_model(name):
    """If this fails, a model or config was changed. Then run graph.py, which needs Java."""
    assert graph.up_to_date(name)


@pytest.mark.parametrize('walk', small_walks(), ids=str)
def test_every_step(walk):
    tour = walk.tour()
    states, steps = tour.all_steps()
    tour.run()
    # A group has no slash route. An override that acquires itself leaves nothing to the library's prepare. The cooldown decorator that is not dynamic awaits no factory
    direct = walk.options.get('direct', False)
    partial = direct or walk.options.get('kind') == 'group' or walk.options.get('fixed') and tour.world.api == 'app'
    left = steps - tour.taken
    if not partial:
        assert not left
        assert {state for state, *_ in tour.taken} | {state for *_, state in tour.taken} == states
    elif isinstance(tour, CooldownTour):
        assert {tour.model.states[state].pc[who] for state, _, who, _ in left if who is not None} >= {'factory'}
    elif direct:
        assert all('prep' in {*tour.model.states[a].pc, *tour.model.states[b].pc} for a, _, _, b in left)
    else:
        # What is left is about slash commands, or begins or ends where only those get
        slash = {'errFree', 'errHold'}
        assert all(slash & {*tour.model.states[a].pc, *tour.model.states[b].pc} for a, _, _, b in left)
    if isinstance(tour, ConcurrencyTour):
        # The changes that the model does not see were made too
        for change in ('nested invocations', 'forgotten', 'updates', 'key changed', 'key is gone', 'key stays'):
            assert tour.counts[change] > 0
        if not tour.world.one_context:
            # User code released without a slot
            when = [
                'with a slot given back',
                'with a copy of the message',
                'after failed checks',
                'after a failed global check',
            ]
            if tour.world.tasks > tour.world.limit:
                when.append('after waiting' if tour.world.wait else 'after a refusal')
            assert all(tour.counts[f'release {kind}'] > 0 for kind in when), tour.counts
            assert tour.counts['release after an update'] > 0 or not (walk.options.get('above') or tour.world.share)
        assert tour.counts['helpers'] > 0 or not tour.world.share
        # So did commands that it invoked with a Context of their own, for the same message
        endings = ['a failed global check', 'a failed check']
        if not tour.world.wait:
            endings.append('a refusal')
        if tour.world.share:
            endings.append('success')
        assert all(tour.counts[f'own context, {ending}'] > 0 for ending in endings), tour.counts
        assert all(tour.counts[f'late slot, {where}'] > 0 for where in ('by hand', 'in a limiter', 'after the checks'))


@pytest.mark.parametrize('name, part', [('concurrency-queue', 0), ('concurrency-keys', 0), ('concurrency-keys', 1)])
def test_order_of_a_stock_event_loop(name, part):
    """The walks above choose which callback runs next. Here the loop does, and events come in bursts."""
    model = graph.from_file(name)
    numbers = {state: number for number, state in enumerate(model.states)}
    start = model.states[model.initial[part]]
    world = Limits(len(start.pc), *ConcurrencyTour._sizes(model), start.limit, start.wait)
    here = model.initial[part]
    taken = set()

    def look(who):
        # One callback can be several steps of the model, but only of its own task
        nonlocal here
        state, _ = world.project()
        goal = numbers.get(state)
        paths = {here: ()}
        for _ in range(4):
            if goal in paths:
                break
            for number, path in list(paths.items()):
                for (action, mover), targets in model.steps[number].items():
                    for target in targets if mover == who else ():
                        paths.setdefault(target, (*path, (number, action, mover, target)))
        if goal not in paths:
            raise Mismatch(f'task {who} went from {model.states[here]} to {state}')
        taken.update(paths[goal])
        here = goal

    order = StockOrder(world, look)
    rng = random.Random(part)
    for _ in range(40000 if LONG else 1000):
        for _ in range(rng.randint(1, 5)):
            possible = order.possible()
            if possible:
                order.put(*rng.choice(possible), rng.randrange(1000))
        order.run()
    world.close()
    assert {action for _, action, _, _ in taken} >= {'Arrive', 'TryAcquire', 'ErrorHandled', 'OverrideFails', 'BodyEnds'}
    if start.wait and any(
        'waiting' in state.pc for state in model.states if (state.limit, state.wait) == (start.limit, True)
    ):
        assert {action for _, action, _, _ in taken} >= {'CancelWaiting', 'CancelledRuns', 'WokenRuns', 'WokenCancelled'}


# What each message has to share a limit with, written out from what Discord sent. In the walks, users are the keys of
# cooldowns and categories those of max_concurrency.
OTHER_GUILD, ELSEWHERE, DM = 11, 1011, 50
APPLICATION = 900
THREAD = int(f'{APPLICATION}100')
KEYS = {
    #           a member with two roles in a thread, one without roles in another guild, a direct message
    'default': (None, None, None),
    'user': (1, 2, 3),
    'guild': (GUILD, OTHER_GUILD, 3),
    'channel': (THREAD, ELSEWHERE, DM),
    'member': ((GUILD, 1), (OTHER_GUILD, 2), (None, 3)),
    'category': (CATEGORY_A, ELSEWHERE, DM),
    'role': (HIGH_ROLE, OTHER_GUILD, DM),
}


@pytest.mark.parametrize('per', list(commands.BucketType), ids=lambda per: per.name)
@fake_clock
async def test_key_of_each_bucket_type(per):
    contexts = []

    class Bot(commands.Bot):
        async def on_message(self, message):
            contexts.append(await self.get_context(message))

    app = Application(Bot(**BOT), APPLICATION, World(), roles={1: (LOW_ROLE, HIGH_ROLE)})
    members = [app.members[2], payloads.member(APPLICATION, user=payloads.user(APPLICATION, bot=True))]
    channels = [payloads.channel(ELSEWHERE)]
    app.gateway.guilds[str(OTHER_GUILD)] = payloads.guild(OTHER_GUILD, channels=channels, members=members, member_count=2)
    async with app.connected(memory=True):
        app.message('!work', 1, thread=True)
        for user, channel in ((2, ELSEWHERE), (3, DM)):
            app.api.store.write({'content': '!work'}, app.world.now(), str(channel), author=app.members[user]['user'])
        await until(lambda: len(contexts) == 3)
        assert [getattr(ctx.guild, 'id', None) for ctx in contexts] == [GUILD, OTHER_GUILD, None]
        for ctx, expected in zip(contexts, KEYS[per.name]):
            for asked_with in (ctx.message, ctx):
                limiter = commands.MaxConcurrency(1, per=per, wait=False)
                assert await limiter.acquire(asked_with) is None
                [key] = limiter._mapping
                assert exactly(key, expected)
                assert await limiter.release(asked_with) is None
                assert not limiter._mapping
