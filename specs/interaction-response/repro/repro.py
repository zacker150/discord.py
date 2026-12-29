"""Reproduces every bug in ../README.md against the real library. Run: python repro.py

Each function asserts the wrong behavior, so it passes while the bug exists and fails once it is fixed.
"""

import asyncio
import gc
import logging

from fake_discord import (
    FakeDiscord,
    code,
    commands,
    discord,
    dispatch,
    make_bot,
    make_context,
    make_interaction,
    outcome,
    run,
)

logging.disable(logging.CRITICAL)


async def in_flight():
    """Two tasks respond at once: both requests go out, and the loser gets a raw HTTPException."""
    server = FakeDiscord()
    response = (await make_context(server)).interaction.response
    first, second = await asyncio.gather(outcome(response.defer()), outcome(response.send_message('hi')))
    assert first == 'returned' and server.log == [('callback', 200), ('callback', 400)]
    assert code(second) == 40060 and not isinstance(second, discord.InteractionResponded)


async def send_route():
    """A background task defers while the command sends: the message is lost instead of becoming a follow-up."""
    server = FakeDiscord()
    ctx = await make_context(server)
    _, sent = await asyncio.gather(outcome(ctx.defer()), outcome(ctx.send('the answer')))
    assert code(sent) == 40060 and server.thinking and server.visible == []

    server = FakeDiscord()
    ctx = await make_context(server)
    await asyncio.gather(outcome(ctx.send('one')), outcome(ctx.send('two')))
    assert server.visible == ['one']


async def typing_route():
    """Two `async with ctx.typing()` blocks at once: the second body never runs."""
    server = FakeDiscord()
    ctx = await make_context(server)
    ran = []

    async def work(name):
        async with ctx.typing():
            ran.append(name)

    results = await asyncio.gather(outcome(work('a')), outcome(work('b')))
    assert ran == ['a'] and code(results[1]) == 40060


async def lost_ack():
    """A timeout cancels defer() after Discord accepted it. Discord then says so (40060), and nobody writes it down."""
    server = FakeDiscord(['lost_hang'])
    ctx = await make_context(server)
    assert isinstance(await outcome(asyncio.wait_for(ctx.defer(), 1)), asyncio.TimeoutError)
    for _ in range(3):
        assert code(await outcome(ctx.send('sorry, something broke'))) == 40060
        assert not ctx.interaction.response.is_done()
    assert server.thinking and server.visible == []


async def retry_reported():
    """The adapter retries a request Discord had accepted: defer() raises although it worked."""
    server = FakeDiscord(['lost_502'])
    bot = make_bot(server)
    seen = []

    @bot.hybrid_command()
    async def go(ctx):
        await ctx.defer()
        seen.append('body')

    @go.error
    async def go_error(ctx, error):
        seen.append(code(error.original.original))
        await ctx.send('sorry, something broke')

    await dispatch(bot, make_interaction(bot))
    assert seen == [40060] and server.accepted == 5 and server.thinking


async def handler_twice():
    """An error handler answers and re-raises: it runs again, and the user sees the error twice."""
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
    assert server.visible == ['sorry', 'sorry']

    # The same through the tree-wide handler, for a context menu.
    server = FakeDiscord()
    bot = make_bot(server)
    runs = []

    @bot.tree.context_menu(name='menu')
    async def menu(interaction, user: discord.User):
        raise ValueError

    @bot.tree.error
    async def tree_error(interaction, error):
        runs.append(error)
        raise error

    await dispatch(bot, make_interaction(bot, 'menu', type=2))
    assert len(runs) == 2 and runs[0] is runs[1]


async def on_error_skipped():
    """The command's error handler fails to answer: the tree-wide (or bot-wide) handler never hears of the error."""
    server = FakeDiscord()
    bot = make_bot(server)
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
        heard.append(error)

    unhandled = await dispatch(bot, make_interaction(bot))
    assert heard == [] and isinstance(unhandled[0], discord.InteractionResponded)

    # Same handlers, but the error comes from the tree's interaction check: _dispatch_error does call on_error.
    async def check(interaction):
        await interaction.response.send_message('partial result')
        raise discord.app_commands.CheckFailure

    bot.tree.interaction_check = check
    server.accepted = None
    await dispatch(bot, make_interaction(bot))
    assert len(heard) == 1


async def on_command_error_skipped():
    """The same for a hybrid command: Command.dispatch_error skips on_command_error."""
    heard = []
    server = FakeDiscord()
    bot = make_bot(server)

    @bot.hybrid_command()
    async def go(ctx):
        raise ValueError

    @go.error
    async def go_error(ctx, error):
        raise RuntimeError('could not answer')

    @bot.event
    async def on_command_error(ctx, error):
        heard.append(error)

    unhandled = await dispatch(bot, make_interaction(bot))
    assert heard == [] and isinstance(unhandled[0], commands.CommandInvokeError)


async def delete_noise():
    """delete_after promises to ignore a failed deletion, but a dropped connection escapes the background task."""
    escaped = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: escaped.append(context['exception']))
    for send in (
        lambda ctx: ctx.interaction.response.send_message('bye', delete_after=5),
        lambda ctx: ctx.send('bye', delete_after=5),
    ):
        ctx = await make_context(FakeDiscord(['ok', 'lost_disconnect']))
        await send(ctx)
        await asyncio.sleep(10)
        gc.collect()
    assert [type(e).__name__ for e in escaped] == ['ServerDisconnectedError'] * 2


BUGS = [
    in_flight,
    send_route,
    typing_route,
    lost_ack,
    retry_reported,
    handler_twice,
    on_error_skipped,
    on_command_error_skipped,
    delete_noise,
]


# ---- behavior the README lists as "looked like bugs, but aren't", and one finding outside the model ----


async def delete_task_survives_gc():
    """The delete_after task has no reference in the library, but the event loop keeps it alive."""
    server = FakeDiscord()
    ctx = await make_context(server)
    await ctx.interaction.response.send_message('bye', delete_after=5)
    del ctx
    for _ in range(20):
        gc.collect()
        await asyncio.sleep(0.5)
    assert server.visible == [] and server.log[-1] == ('delete', 204)


async def sequential_is_fine():
    server = FakeDiscord()
    ctx = await make_context(server)
    await ctx.defer()
    await ctx.send('one')
    assert server.visible == ['one']
    assert isinstance(await outcome(ctx.defer()), discord.InteractionResponded)


async def unanswered_for_three_seconds():
    """Discord's own limit: nothing can be sent, and the caller is told with NotFound."""
    server = FakeDiscord()
    ctx = await make_context(server)
    await asyncio.sleep(4)
    assert code(await outcome(ctx.send('late'))) == 10062


async def context_menu_command_failed():
    """Outside the model: Interaction.command_failed stays False when a context menu command fails."""
    server = FakeDiscord()
    bot = make_bot(server)

    @bot.tree.context_menu(name='menu')
    async def menu(interaction, user: discord.User):
        await interaction.response.send_message('ran')
        raise ValueError

    interaction = make_interaction(bot, 'menu', type=2)
    await dispatch(bot, interaction)
    assert server.visible == ['ran'] and interaction.command_failed is False


OTHER = [delete_task_survives_gc, sequential_is_fine, unanswered_for_three_seconds, context_menu_command_failed]


if __name__ == '__main__':
    for title, group in (('REPRODUCED', BUGS), ('CHECKED', OTHER)):
        for scenario in group:
            run(scenario())
            print(f'{title}  {scenario.__name__}')
