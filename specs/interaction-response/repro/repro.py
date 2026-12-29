"""Reproduces every bug in ../README.md against the real library.

python repro.py            this checkout: every bug must show
python repro.py --fixed    with DISCORD_PY set to a checkout that has the proposed fixes: none may show

A scenario returns what it saw. SCENARIOS holds what the code as written and the fixed code must return.
"""

import asyncio
import gc
import io
import logging
import sys

from fake_discord import (
    FakeDiscord,
    code,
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


def said(result):
    """'returned', Discord's error code, or the name of the exception."""
    if isinstance(result, str):
        return result
    return code(result) or type(result).__name__


async def in_flight():
    """Two tasks respond at once. The loser must get InteractionResponded."""
    response = (await make_context(FakeDiscord())).interaction.response
    results = await asyncio.gather(outcome(response.defer()), outcome(response.send_message('hi')))
    return [said(r) for r in results]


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

    for faults, send in (
        (['ok', 'lost_disconnect'], lambda ctx: ctx.interaction.response.send_message('bye', delete_after=5)),
        (['ok', 'lost_disconnect'], lambda ctx: ctx.send('bye', delete_after=5)),
        (['ok', 'ok', 'lost_disconnect'], follow_up),  # WebhookMessage.delete
    ):
        await send(await make_context(FakeDiscord(faults)))
        await asyncio.sleep(10)
        gc.collect()
    return [type(e).__name__ for e in escaped]


# ---- both versions behave the same here ----


async def duplicate_event():
    """Discord delivers one event twice. The second object must not claim that its message was sent."""
    server = FakeDiscord()
    bot = make_bot(server)

    @bot.hybrid_command()
    async def go(ctx):
        pass

    first = make_interaction(bot)
    second = make_interaction(bot)
    second.id = first.id
    results = [await outcome(first.response.defer()), await outcome(second.response.send_message('mine'))]
    refused = isinstance(results[1], (discord.HTTPException, discord.InteractionResponded))
    return said(results[0]), refused, server.visible, second.response.type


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
    return isinstance(result, (discord.HTTPException, discord.InteractionResponded))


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

    async def release_always(self, *args):
        try:
            if self.delta:
                await asyncio.sleep(self.delta)
        finally:
            self.lock.release()

    as_is = await deletion_ran()
    original, AsyncDeferredLock.__aexit__ = AsyncDeferredLock.__aexit__, release_always
    try:
        return as_is, await deletion_ran()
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


DROPPED = 'ServerDisconnectedError'
RESPONDED = 'InteractionResponded'
SCENARIOS = [
    # scenario, as written, fixed
    (in_flight, ['returned', 40060], ['returned', RESPONDED]),
    (send_route, (['returned', 40060], []), (['returned', 'returned'], ['the answer'])),
    (send_route_file, (40060, [b'data']), ('returned', [b'data', b'data'])),
    (typing_route, ['a'], ['a', 'b']),
    (lost_ack, ('TimeoutError', 40060, False, []), ('TimeoutError', 'returned', True, ['sorry'])),
    (retry_reported, [], ['the answer']),
    (handler_twice, ['sorry', 'sorry'], ['sorry']),
    (global_handler_twice, ['CommandInvokeError'] * 2, ['CommandInvokeError']),
    (on_error_skipped, ([], [RESPONDED]), (['CommandInvokeError'], [RESPONDED])),
    (on_command_error_skipped, [], ['HybridCommandError']),
    (failed_flag, (False, False), (True, True)),
    (delete_noise, [DROPPED] * 3, []),
    (shown_twice, (40060, ['the answer']), ('returned', ['the answer', 'the answer'])),
    (late_unknown, (10062, []), (10062, [])),
    (duplicate_event, *[('returned', True, [], None)] * 2),
    (refused_then_sent, *[(50035, 'deferred_channel_message', 5)] * 2),
    (translator_answers, True, True),
    (private_defer, *[('returned', True)] * 2),
    (limiter_leak, *[(False, True)] * 2),
    (delete_task_survives_gc, [], []),
    (defer_twice, RESPONDED, RESPONDED),
    (unanswered_for_three_seconds, 10062, 10062),
]


if __name__ == '__main__':
    fixed = '--fixed' in sys.argv
    print('testing', discord.__file__)
    wrong = 0
    for scenario, *expected in SCENARIOS:
        seen = run(scenario())
        ok = seen == expected[fixed]
        wrong += not ok
        kind = 'same in both' if expected[0] == expected[1] else 'fixed' if fixed else 'reproduced'
        print(f'{kind if ok else "UNEXPECTED":13} {scenario.__name__:29} {seen}')
    sys.exit(wrong > 0)
