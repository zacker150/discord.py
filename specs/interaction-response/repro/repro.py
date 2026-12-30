"""Reproduces every bug in ../README.md against the real library.

python repro.py            this checkout: every bug must show
python repro.py --fixed    with DISCORD_PY set to a checkout that has the proposed fixes: none may show

A scenario returns what it saw. SCENARIOS holds what the code as written and the fixed code must return.
"""

import asyncio
import copy
import datetime
import gc
import io
import itertools
import logging
import pickle
import sys

from fake_discord import (
    FakeDiscord,
    code,
    deliver_again,
    discord,
    dispatch,
    make_bot,
    make_context,
    make_interaction,
    outcome,
    run,
)

from discord.webhook.async_ import AsyncDeferredLock

logging.disable(logging.CRITICAL)


def refused(result):
    """Refused because of another response, whichever exception says so."""
    return code(result) == 40060 or isinstance(result, discord.InteractionResponded)


def said(result):
    """'returned', Discord's error code, or the name of the exception. Both, if the exception has both."""
    if isinstance(result, str):
        return result
    if isinstance(result, discord.InteractionResponded):
        return f'InteractionResponded {code(result) or ""}'.strip()
    return code(result) or type(result).__name__


async def in_flight():
    """Two tasks respond at once and a message wins. The loser must get InteractionResponded."""
    response = (await make_context(FakeDiscord())).interaction.response
    results = await asyncio.gather(outcome(response.send_message('hi')), outcome(response.defer()))
    return [said(r) for r in results]


async def exception_is_both():
    """What code may do with the error of `in_flight`, whichever class it catches."""
    response = (await make_context(FakeDiscord())).interaction.response
    _, error = await asyncio.gather(outcome(response.send_message('hi')), outcome(response.defer()))
    attributes = error.status, error.code, error.text, type(error.response).__name__
    caught = []
    for first, second in itertools.permutations((discord.InteractionResponded, discord.HTTPException)):
        try:
            raise error
        except first:
            caught.append(first.__name__)
        except second:
            caught.append(second.__name__)
    survives = []
    if isinstance(error, discord.InteractionResponded):
        assert isinstance(error.interaction, discord.Interaction)
        error.interaction = None  # an Interaction cannot be pickled
        for copied in (copy.copy(error), copy.deepcopy(error), pickle.loads(pickle.dumps(error))):
            same = str(copied) == str(error) and copied.code == error.code and copied.response.status == 400
            survives.append(same and type(copied) is type(error))
        assert repr(error) and str(error) == str(error.__cause__)
    return attributes, caught, survives


async def send_route():
    """A background task defers while the command sends."""
    server = FakeDiscord()
    ctx = await make_context(server)
    results = await asyncio.gather(outcome(ctx.defer()), outcome(ctx.send('the answer')))
    return [said(r) for r in results], server.visible


async def send_route_file():
    """The same with a file: the first request has already read it, so the follow-up must rewind it."""
    server = FakeDiscord()
    ctx = await make_context(server)
    file = discord.File(io.BytesIO(b'data'), 'f.txt')
    results = await asyncio.gather(outcome(ctx.defer()), outcome(ctx.send('the answer', file=file)))
    return said(results[1]), server.uploads


async def typing_route():
    """Two `async with ctx.typing()` blocks at once. Both bodies must run."""
    ctx = await make_context(FakeDiscord())
    ran = []

    async def work(name):
        async with ctx.typing():
            ran.append(name)

    await asyncio.gather(outcome(work('a')), outcome(work('b')))
    return ran


async def lost_ack():
    """A timeout cancels defer() after Discord accepted it. The next answer must reach the user."""
    server = FakeDiscord(['lost_hang'])
    ctx = await make_context(server)
    first = said(await outcome(asyncio.wait_for(ctx.defer(), 1)))
    second = said(await outcome(ctx.send('sorry')))
    return first, second, ctx.interaction.response.is_done(), server.visible


async def retry_reported():
    """The adapter retries a defer that Discord had accepted. The command must carry on."""
    server = FakeDiscord(['lost_502'])
    bot = make_bot(server)

    @bot.hybrid_command()
    async def go(ctx):
        await ctx.defer()
        await ctx.send('the answer')

    @go.error
    async def go_error(ctx, error):
        await ctx.send('sorry')

    await dispatch(bot, make_interaction(bot))
    return server.visible


async def handler_twice():
    """An error handler answers and re-raises. The user must see the error once."""
    server = FakeDiscord()
    bot = make_bot(server)

    @bot.tree.command()
    async def go(interaction):
        raise ValueError

    @go.error
    async def go_error(interaction, error):
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send('sorry')
        raise error

    await dispatch(bot, make_interaction(bot))
    return server.visible


async def global_handler_twice():
    """The same for CommandTree.on_error, with a context menu."""
    bot = make_bot(FakeDiscord())
    runs = []

    @bot.tree.context_menu(name='menu')
    async def menu(interaction, user: discord.User):
        raise ValueError

    @bot.tree.error
    async def tree_error(interaction, error):
        runs.append(type(error).__name__)
        raise error

    await dispatch(bot, make_interaction(bot, 'menu', type=2))
    return runs


async def on_error_skipped():
    """The command's error handler fails to answer. CommandTree.on_error must still hear of the error."""
    bot = make_bot(FakeDiscord())
    heard = []

    @bot.tree.command()
    async def go(interaction):
        await interaction.response.send_message('partial result')
        raise ValueError

    @go.error
    async def go_error(interaction, error):
        await interaction.response.send_message('sorry')

    @bot.tree.error
    async def tree_error(interaction, error):
        heard.append(type(error).__name__)

    unhandled = await dispatch(bot, make_interaction(bot))
    return heard, [type(e).__name__ for e in unhandled]


async def on_command_error_skipped():
    """The same for a hybrid command and on_command_error."""
    bot = make_bot(FakeDiscord())
    heard = []

    @bot.hybrid_command()
    async def go(ctx):
        raise ValueError

    @go.error
    async def go_error(ctx, error):
        raise RuntimeError('could not answer')

    @bot.event
    async def on_command_error(ctx, error):
        heard.append(type(error).__name__)

    await dispatch(bot, make_interaction(bot))
    return heard


async def failed_flag():
    """Interaction.command_failed after a hybrid whose handler raises, and after a context menu."""
    bot = make_bot(FakeDiscord())

    @bot.hybrid_command()
    async def go(ctx):
        raise ValueError

    @go.error
    async def go_error(ctx, error):
        raise RuntimeError

    ran = []

    @bot.tree.context_menu(name='menu')
    async def menu(interaction, user: discord.User):
        ran.append('menu')
        raise ValueError

    interactions = make_interaction(bot), make_interaction(bot, 'menu', type=2)
    for interaction in interactions:
        await dispatch(bot, interaction)
    assert ran == ['menu']
    return tuple(interaction.command_failed for interaction in interactions)


async def delete_noise():
    """The connection drops while delete_after works. The failure must be ignored, as documented."""
    escaped = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: escaped.append(context['exception']))

    async def follow_up(ctx):
        await ctx.defer()
        await ctx.send('bye', delete_after=5)

    async def rate_limited(*args, **kwargs):
        raise discord.RateLimited(120)

    async def channel_message(ctx):  # Message.delete, with Client(max_ratelimit_timeout=...)
        ctx.bot.http.delete_message = rate_limited
        await discord.PartialMessage(channel=ctx.channel, id=77).delete(delay=5)

    for faults, send in (
        (['ok', 'lost_disconnect'], lambda ctx: ctx.interaction.response.send_message('bye', delete_after=5)),
        (['ok', 'lost_disconnect'], lambda ctx: ctx.send('bye', delete_after=5)),
        (['ok', 'ok', 'lost_disconnect'], follow_up),  # WebhookMessage.delete
        (['ok', 'not_json'], lambda ctx: ctx.send('bye', delete_after=5)),
        ([], channel_message),
    ):
        await send(await make_context(FakeDiscord(faults)))
        await asyncio.sleep(10)
        gc.collect()
    return [type(e).__name__ for e in escaped]


# ---- both versions behave the same here ----


async def private_send_loses():
    """A private message loses against a public defer. A follow-up would be public."""
    server = FakeDiscord()
    ctx = await make_context(server)
    results = await asyncio.gather(outcome(ctx.defer()), outcome(ctx.send('secret', ephemeral=True)))
    return refused(results[1]), server.visible


async def private_typing_loses():
    """The same for a private `ctx.typing()`: its body must not run."""
    server = FakeDiscord()
    ctx = await make_context(server)

    async def work():
        async with ctx.typing(ephemeral=True):
            await ctx.send('secret')

    results = await asyncio.gather(outcome(ctx.defer()), outcome(work()))
    return refused(results[1]), server.visible


async def private_after_lost_defer():
    """A public defer got lost. Nobody knows what was accepted, so nothing private may follow, now or later."""
    server = FakeDiscord(['lost_hang'])
    ctx = await make_context(server)
    await outcome(asyncio.wait_for(ctx.defer(), 1))
    results = [await outcome(ctx.send('secret', ephemeral=True)) for _ in range(2)]

    async def work():
        async with ctx.typing(ephemeral=True):
            await ctx.send('secret')

    results.append(await outcome(work()))
    return [refused(r) for r in results], server.visible


async def private_defer_keeps_its_followup():
    """Public calls lose against a private defer. They must not use up its one private follow-up."""
    seen = []
    for call in (lambda ctx: ctx.send('progress'), lambda ctx: typing_and_send(ctx), lambda ctx: defer_and_send(ctx)):
        server = FakeDiscord()
        ctx = await make_context(server)

        async def command():
            await ctx.defer(ephemeral=True)
            await asyncio.sleep(1)
            await ctx.send('secret')

        results = await asyncio.gather(outcome(command()), outcome(call(ctx)))
        seen.append((refused(results[1]), server.visible, server.public))
    return seen


async def typing_and_send(ctx):
    async with ctx.typing():
        await ctx.send('progress')


async def defer_and_send(ctx):
    await ctx.defer()
    await ctx.send('progress')


async def duplicate_event():
    """Discord delivers one event twice. The second run must stop at its first answer and show nothing."""
    seen = []
    for first in ('send', 'defer', 'typing'):
        server = FakeDiscord()
        bot = make_bot(server)
        ran = []

        @bot.hybrid_command()
        async def go(ctx):
            if first == 'defer':
                await ctx.defer()
            elif first == 'typing':
                await ctx.typing()
            ran.append(1)
            await ctx.send('the answer')
            ran.append(2)

        @go.error
        async def go_error(ctx, error):
            await ctx.send('sorry')

        interaction = make_interaction(bot)
        twin = deliver_again(interaction)
        await dispatch(bot, interaction)
        await dispatch(bot, twin)
        seen.append((len(ran), server.visible, twin.response.is_done(), twin.response.type))
    return seen


async def duplicate_event_user_code():
    """The same for a slash command whose handler follows up if is_done()."""
    server = FakeDiscord()
    bot = make_bot(server)

    @bot.tree.command()
    async def go(interaction):
        await interaction.response.send_message('the answer')

    @go.error
    async def go_error(interaction, error):
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send('sorry')

    interaction = make_interaction(bot)
    twin = deliver_again(interaction)
    await dispatch(bot, interaction)
    await dispatch(bot, twin)
    return server.visible


async def menu_check_failure():
    """CommandTree.interaction_check refuses a context menu. Only the tree's handler answers."""
    server = FakeDiscord()
    bot = make_bot(server)

    @bot.tree.context_menu(name='menu')
    async def menu(interaction, user: discord.User):
        pass

    @menu.error
    async def menu_error(interaction, error):
        await interaction.response.send_message('menu failed')

    @bot.tree.error
    async def tree_error(interaction, error):
        await interaction.response.send_message('denied')

    async def check(interaction):
        raise discord.app_commands.CheckFailure

    bot.tree.interaction_check = check
    unhandled = await dispatch(bot, make_interaction(bot, 'menu', type=2))
    return server.visible, len(unhandled)


async def refused_then_sent():
    """A refused request (invalid body) must not affect a later one: is the type right?"""
    server = FakeDiscord(['invalid'])
    ctx = await make_context(server)
    first = said(await outcome(ctx.interaction.response.send_message('')))
    await ctx.interaction.response.defer()
    return first, ctx.interaction.response.type.name, server.accepted


async def translator_answers():
    """A translator answers the same autocomplete interaction. Nobody may hang."""
    ctx = await make_context(FakeDiscord())
    interaction = ctx.interaction
    interaction.type = discord.InteractionType.autocomplete

    class Translator(discord.app_commands.Translator):
        async def translate(self, string, locale, context):
            await interaction.response.autocomplete([])
            return 'x'

    await interaction.client.tree.set_translator(Translator())
    choice = discord.app_commands.Choice(name=discord.app_commands.locale_str('x'), value='x')
    result = await outcome(asyncio.wait_for(interaction.response.autocomplete([choice]), 60))
    return refused(result)


async def private_defer():
    """A private defer lost the race against a public one. It must not claim that follow-ups are private."""
    ctx = await make_context(FakeDiscord())
    results = await asyncio.gather(outcome(ctx.defer()), outcome(ctx.defer(ephemeral=True)))
    return said(results[0]), results[1] != 'returned'


async def limiter_leak():
    """Bug LeakedLock of the webhook limiter: a follow-up cancelled in the limiter's sleep blocks the deletion."""

    async def deletion_ran():
        server = FakeDiscord(['ok', 'limited'])
        ctx = await make_context(server)
        await ctx.interaction.response.send_message('hi', delete_after=0.3)
        before = asyncio.all_tasks()
        await outcome(asyncio.wait_for(ctx.send('more'), 0.6))
        await asyncio.sleep(3600)
        for task in before - {asyncio.current_task()}:
            task.cancel()
        return ('delete', 204) in server.log

    return await with_both_limiters(deletion_ran)


async def limiter_forgets():
    """A timeout in the limiter's sleep, after the reply to an accepted defer was read. Is that known?"""

    async def known():
        ctx = await make_context(FakeDiscord(['limited']))
        result = await outcome(asyncio.wait_for(ctx.defer(), 0.6))
        return said(result), ctx.interaction.response.is_done()

    return await with_both_limiters(known)


async def with_both_limiters(scenario):
    """With the limiter as it is, and with one that never waits while it holds a reply."""

    async def release_later(self, *args):
        if self.delta:
            asyncio.get_running_loop().call_later(self.delta, self.lock.release)
        else:
            self.lock.release()

    as_is = await scenario()
    if not hasattr(AsyncDeferredLock(asyncio.Lock()), 'delta'):
        return as_is  # the checkout has the limiter's own fix
    original, AsyncDeferredLock.__aexit__ = AsyncDeferredLock.__aexit__, release_later
    try:
        return as_is, await scenario()
    finally:
        AsyncDeferredLock.__aexit__ = original


async def delete_task_survives_gc():
    """The delete_after task has no reference in the library, but the event loop keeps it alive."""
    server = FakeDiscord()
    ctx = await make_context(server)
    await ctx.interaction.response.send_message('bye', delete_after=5)
    del ctx
    for _ in range(20):
        gc.collect()
        await asyncio.sleep(0.5)
    return server.visible


async def defer_twice():
    """Documented: Context.defer raises when the interaction was answered before the call."""
    ctx = await make_context(FakeDiscord())
    await ctx.defer()
    return said(await outcome(ctx.defer()))


async def unanswered_for_three_seconds():
    """Discord's own limit: nothing can be sent, and the caller is told."""
    ctx = await make_context(FakeDiscord())
    await asyncio.sleep(4)
    return said(await outcome(ctx.send('late')))


# ---- limits that the fixed code still has ----


async def shown_twice():
    """The reply to an accepted message is lost and the adapter asks again. Is it ours? Nobody can tell."""
    server = FakeDiscord(['lost_502'])
    ctx = await make_context(server)
    return said(await outcome(ctx.send('the answer'))), server.visible


async def late_unknown():
    """Like lost_ack, but more than 3 seconds pass, and Discord then answers 10062 instead of 40060."""
    server = FakeDiscord(['lost_hang'], late_code=10062)
    ctx = await make_context(server)
    await outcome(asyncio.wait_for(ctx.defer(), 5))
    return said(await outcome(ctx.send('sorry'))), server.visible


async def private_after_public_defer():
    """The public defer came first and is known. Discord makes the first follow-up public."""
    server = FakeDiscord()
    ctx = await make_context(server)
    await ctx.defer()
    await ctx.send('secret', ephemeral=True)
    return server.public


async def private_followup_used_up():
    """The private defer came first and is known. Another task's message uses its private follow-up."""
    server = FakeDiscord()
    ctx = await make_context(server)
    await ctx.defer(ephemeral=True)
    await ctx.send('progress')
    await ctx.send('secret')
    return server.visible, server.public


async def private_after_expiry():
    """Context.send becomes an ordinary channel message after 15 minutes, also if it was meant to be private."""
    ctx = await make_context(FakeDiscord())
    ctx.interaction.id = discord.utils.time_snowflake(discord.utils.utcnow() - datetime.timedelta(minutes=16))
    sent = []

    async def send_message(channel_id, *, params):
        sent.append((params.payload['content'], params.payload.get('flags', 0)))
        return FakeDiscord().message(params.payload)

    ctx.bot.http.send_message = send_message
    await ctx.send('secret', ephemeral=True)
    return sent


async def user_code_after_lost_defer():
    """User code that asks is_done() itself. A follow-up would take the lost defer's place and be public."""
    server = FakeDiscord(['lost_hang'])
    interaction = (await make_context(server)).interaction
    await outcome(asyncio.wait_for(interaction.response.defer(), 1))
    result = await outcome(interaction.response.send_message('secret', ephemeral=True))
    if interaction.response.is_done():
        await interaction.followup.send('secret', ephemeral=True)
    return said(result), server.visible


async def lost_private_defer():
    """A private defer got lost. Its owner may still rely on the private follow-up, so Context leaves it alone."""
    server = FakeDiscord(['lost_502'])
    ctx = await make_context(server)
    results = [await outcome(ctx.defer(ephemeral=True)), await outcome(ctx.send('sorry'))]
    return [said(r) for r in results], server.visible


async def user_code_takes_private_followup():
    """User code that follows up on InteractionResponded. It uses the private follow-up of another task's defer."""
    server = FakeDiscord()
    ctx = await make_context(server)
    response = ctx.interaction.response

    async def user_code():
        try:
            await response.send_message('progress')
        except discord.InteractionResponded:
            await ctx.interaction.followup.send('progress')

    await asyncio.gather(ctx.defer(ephemeral=True), outcome(user_code()))
    await ctx.send('secret')
    return server.visible, server.public


async def duplicate_after_lost_reply():
    """The second delivery's own request got lost, so it may believe that the accepted response is its own."""
    server = FakeDiscord(['ok', 'drop_502'])
    ctx = await make_context(server)
    twin = await ctx.bot.get_context(deliver_again(ctx.interaction))
    await ctx.send('the answer')
    return said(await outcome(twin.send('the answer'))), server.visible


async def private_defer_taken_by_duplicate():
    """The second delivery's public message gets no clear answer. Its retry uses the first one's private follow-up."""
    server = FakeDiscord(['ok', 'drop_502'])
    ctx = await make_context(server)
    twin = await ctx.bot.get_context(deliver_again(ctx.interaction))
    await ctx.defer(ephemeral=True)
    await outcome(twin.send('sorry'))
    await ctx.send('secret')
    return server.visible, server.public


DROPPED = 'ServerDisconnectedError'
RESPONDED = 'InteractionResponded'
ACKNOWLEDGED = 'Interaction has already been acknowledged.'
SCENARIOS = [
    # scenario, as written, fixed
    (in_flight, ['returned', 40060], ['returned', f'{RESPONDED} 40060']),
    (
        exception_is_both,
        ((400, 40060, ACKNOWLEDGED, 'Reply'), ['HTTPException'] * 2, []),
        ((400, 40060, ACKNOWLEDGED, 'Reply'), [RESPONDED, 'HTTPException'], [True] * 3),
    ),
    (send_route, (['returned', 40060], []), (['returned', 'returned'], ['the answer'])),
    (send_route_file, (40060, [b'data']), ('returned', [b'data', b'data'])),
    (typing_route, ['a'], ['a', 'b']),
    (lost_ack, ('TimeoutError', 40060, False, []), ('TimeoutError', 'returned', False, ['sorry'])),
    (retry_reported, [], ['the answer']),
    (handler_twice, ['sorry', 'sorry'], ['sorry']),
    (global_handler_twice, ['CommandInvokeError'] * 2, ['CommandInvokeError']),
    (on_error_skipped, ([], [RESPONDED]), (['CommandInvokeError'], [RESPONDED])),
    (on_command_error_skipped, [], ['HybridCommandError']),
    (failed_flag, (False, False), (True, True)),
    (delete_noise, [DROPPED] * 3 + ['JSONDecodeError', 'RateLimited'], []),
    (shown_twice, (40060, ['the answer']), ('returned', ['the answer', 'the answer'])),
    (late_unknown, (10062, []), (10062, [])),
    (user_code_after_lost_defer, *[(40060, [])] * 2),
    (lost_private_defer, *[([40060] * 2, [])] * 2),
    (user_code_takes_private_followup, *[(['secret'], [])] * 2),
    (duplicate_after_lost_reply, (40060, ['the answer']), ('returned', ['the answer'] * 2)),
    (private_defer_taken_by_duplicate, (['secret'], []), (['sorry', 'secret'], ['secret'])),
    (private_send_loses, *[(True, [])] * 2),
    (private_typing_loses, *[(True, [])] * 2),
    (private_after_lost_defer, *[([True] * 3, [])] * 2),
    (private_defer_keeps_its_followup, *[[(True, ['secret'], [])] * 3] * 2),
    (duplicate_event, *[[(3, ['the answer'], False, None)] + [(2, ['the answer'], False, None)] * 2] * 2),
    (duplicate_event_user_code, *[['the answer']] * 2),
    (menu_check_failure, *[(['denied'], 0)] * 2),
    (private_after_public_defer, *[['secret']] * 2),
    (private_after_expiry, *[[('secret', 0)]] * 2),
    (private_followup_used_up, *[(['progress', 'secret'], ['secret'])] * 2),
    (refused_then_sent, *[(50035, 'deferred_channel_message', 5)] * 2),
    (translator_answers, True, True),
    (private_defer, *[('returned', True)] * 2),
    (limiter_leak, *[(False, True)] * 2),
    (limiter_forgets, *[(('TimeoutError', False), ('returned', True))] * 2),
    (delete_task_survives_gc, [], []),
    (defer_twice, RESPONDED, RESPONDED),
    (unanswered_for_three_seconds, 10062, 10062),
]

# The fixed code trades one loss for another here.
LIMITS = {shown_twice, duplicate_after_lost_reply, private_defer_taken_by_duplicate}


if __name__ == '__main__':
    fixed = '--fixed' in sys.argv
    print('testing', discord.__file__)
    wrong = 0
    for scenario, *expected in SCENARIOS:
        seen = run(scenario())
        ok = seen == expected[fixed]
        wrong += not ok
        if expected[0] == expected[1]:
            kind = 'same in both'
        elif scenario in LIMITS:
            kind = 'limit'
        else:
            kind = 'fixed' if fixed else 'reproduced'
        print(f'{kind if ok else "UNEXPECTED":13} {scenario.__name__:29} {seen}')
    sys.exit(wrong > 0)
