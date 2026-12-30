"""Answering an interaction: respond once, then follow up.

Only the network and the clock are fake, see fake_interactions.py. "Guard" marks behavior that the fixes must keep.
"""

from __future__ import annotations

import asyncio
import copy
import gc
import io
import pickle

import discord
from discord import app_commands
from discord.ext import commands
import pytest

from fake_interactions import (
    FakeSession,
    deliver_again,
    dispatch,
    fake_clock,
    make_bot,
    make_context,
    make_interaction,
    outcome,
)


def is_plain_refusal(result):
    """The HTTPException for "already acknowledged", and not an InteractionResponded."""
    return isinstance(result, discord.HTTPException) and result.code == 40060 and not is_responded(result)


def is_responded(result):
    return isinstance(result, discord.InteractionResponded)


async def cut_off(coro):
    """The caller gives up after a second."""
    assert isinstance(await outcome(asyncio.wait_for(coro, 1)), asyncio.TimeoutError)


class Modal(discord.ui.Modal, title='modal'):
    pass


# ---- a response that loses to another one (InFlight) ----

RESPONSES = {
    'message': lambda response: response.send_message('hi'),
    'private message': lambda response: response.send_message('hi', ephemeral=True),
    'edit': lambda response: response.edit_message(content='hi'),
    'modal': lambda response: response.send_modal(Modal()),
    'activity': lambda response: response.launch_activity(),
    'defer': lambda response: response.defer(),
    'thinking defer': lambda response: response.defer(thinking=True),
}


@pytest.mark.parametrize('loser', RESPONSES)
@pytest.mark.parametrize('winner', ['message', 'private message', 'edit', 'modal', 'activity'])
@fake_clock
async def test_response_that_loses_to_a_message_raises_interaction_responded(winner, loser):
    interaction = make_interaction(make_bot(FakeSession()), kind='component')
    won, error = await asyncio.gather(
        outcome(RESPONSES[winner](interaction.response)), outcome(RESPONSES[loser](interaction.response))
    )
    assert won == 'returned'
    assert is_responded(error)
    assert error.interaction is interaction


@fake_clock
async def test_autocomplete_that_loses_raises_interaction_responded():
    response = make_interaction(make_bot(FakeSession()), kind='autocomplete').response
    won, error = await asyncio.gather(outcome(response.autocomplete([])), outcome(response.autocomplete([])))
    assert won == 'returned'
    assert is_responded(error)


async def lost_race():
    response = (await make_context(FakeSession())).interaction.response
    _, error = await asyncio.gather(outcome(response.send_message('hi')), outcome(response.defer()))
    return error


@pytest.mark.parametrize('clause', [discord.InteractionResponded, discord.HTTPException, discord.ClientException])
@fake_clock
async def test_exception_of_a_lost_race_is_caught_by_either_clause(clause):
    with pytest.raises(clause) as info:
        raise await lost_race()
    error = info.value
    assert (error.status, error.code, error.text) == (400, 40060, 'Interaction has already been acknowledged.')
    assert error.response.status == 400
    assert str(error) == str(error.__cause__)
    assert repr(error)


@pytest.mark.parametrize('duplicate', [copy.copy, copy.deepcopy, lambda error: pickle.loads(pickle.dumps(error))])
@fake_clock
async def test_exception_of_a_lost_race_can_be_copied(duplicate):
    error = await lost_race()
    error.interaction = None  # an Interaction cannot be pickled
    copied = duplicate(error)
    assert type(copied) is type(error)
    assert is_responded(copied)
    assert (str(copied), copied.code, copied.response.status) == (str(error), 40060, 400)


@pytest.mark.parametrize('private', [False, True])
@pytest.mark.parametrize('winner', ['defer', 'thinking defer'])
@fake_clock
async def test_response_that_loses_to_a_defer_raises_http_exception(winner, private):
    """Guard. A follow-up in an `except InteractionResponded` could have the wrong visibility after a defer."""
    response = make_interaction(make_bot(FakeSession()), kind='component').response
    _, error = await asyncio.gather(
        outcome(RESPONSES[winner](response)), outcome(response.send_message('hi', ephemeral=private))
    )
    assert is_plain_refusal(error)


@fake_clock
async def test_private_defer_that_loses_raises_http_exception():
    """Guard. The follow-ups would not be private."""
    ctx = await make_context(FakeSession())
    response = ctx.interaction.response
    _, error = await asyncio.gather(outcome(response.send_message('hi')), outcome(response.defer(ephemeral=True)))
    assert is_plain_refusal(error)


@fake_clock
async def test_refusal_after_the_response_time_stays_not_found():
    """Guard."""
    session = FakeSession(late_code=10062)
    response = (await make_context(session)).interaction.response
    await asyncio.sleep(4)
    assert isinstance(await outcome(response.send_message('hi')), discord.NotFound)


# ---- Context.send while another task answers (SendRoute) ----


@pytest.mark.parametrize('winner', [name for name in RESPONSES if name != 'edit'])
@fake_clock
async def test_send_follows_up_if_another_response_wins(winner):
    session = FakeSession()
    ctx = await make_context(session)
    results = await asyncio.gather(outcome(RESPONSES[winner](ctx.interaction.response)), outcome(ctx.send('the answer')))
    assert results == ['returned', 'returned']
    assert session.visible[-1] == 'the answer'


@pytest.mark.parametrize('how', ['file', 'files'])
@fake_clock
async def test_send_that_follows_up_sends_the_whole_file(how):
    session = FakeSession()
    ctx = await make_context(session)
    file = discord.File(io.BytesIO(b'data'), 'f.txt')
    kwargs = {'file': file} if how == 'file' else {'files': [file]}
    _, result = await asyncio.gather(ctx.defer(), outcome(ctx.send('the answer', **kwargs)))
    assert result == 'returned'
    assert session.uploads == [b'data', b'data']  # the refused request and the follow-up


@pytest.mark.parametrize('winner', ['defer', 'message'])
@fake_clock
async def test_private_send_that_loses_is_not_published(winner):
    """Guard. After a public defer the follow-up would be public."""
    session = FakeSession()
    ctx = await make_context(session)
    _, error = await asyncio.gather(RESPONSES[winner](ctx.interaction.response), outcome(ctx.send('secret', ephemeral=True)))
    assert isinstance(error, discord.HTTPException) and error.code == 40060
    assert 'secret' not in session.visible


async def typing_then_send(ctx):
    async with ctx.typing():
        await ctx.send('progress')


async def defer_then_send(ctx):
    await ctx.defer()
    await ctx.send('progress')


@pytest.mark.parametrize('call', [lambda ctx: ctx.send('progress'), typing_then_send, defer_then_send])
@fake_clock
async def test_private_defer_keeps_its_private_followup(call):
    """Guard. The first follow-up after a private defer is private. A public call must not use it up."""
    session = FakeSession()
    ctx = await make_context(session)

    async def command():
        await ctx.defer(ephemeral=True)
        await asyncio.sleep(1)
        await ctx.send('secret')

    result, error = await asyncio.gather(outcome(command()), outcome(call(ctx)))
    assert result == 'returned'
    assert is_plain_refusal(error)
    assert (session.visible, session.public) == (['secret'], [])


# ---- Context.typing while another task answers (TypingRoute) ----


@fake_clock
async def test_typing_blocks_at_the_same_time_all_run():
    ctx = await make_context(FakeSession())
    ran = []

    async def work(name):
        async with ctx.typing():
            ran.append(name)

    assert await asyncio.gather(outcome(work('a')), outcome(work('b'))) == ['returned', 'returned']
    assert ran == ['a', 'b']


@fake_clock
async def test_typing_continues_if_a_message_wins():
    ctx = await make_context(FakeSession())
    results = await asyncio.gather(outcome(ctx.interaction.response.send_message('hi')), outcome(ctx.typing()))
    assert results == ['returned', 'returned']


@fake_clock
async def test_private_typing_that_loses_does_not_run():
    """Guard. Its follow-ups would be public."""
    session = FakeSession()
    ctx = await make_context(session)

    async def work():
        async with ctx.typing(ephemeral=True):
            await ctx.send('secret')

    _, error = await asyncio.gather(ctx.defer(), outcome(work()))
    assert is_plain_refusal(error)
    assert session.visible == []


# ---- an accepted response whose reply is lost (LostAck) ----

LOST = {
    # how the first response fails: faults of the session, and the call
    'timeout': (['lost_hang'], lambda defer: asyncio.wait_for(defer, 1)),
    'disconnect': (['lost_disconnect'], lambda defer: defer),
    'server errors': (['lost_502'] + ['drop_502'] * 4, lambda defer: defer),
    # asked again until the attempts are used up, and the last reply is not a server error
    'server error, then rate limits': (['lost_502'] + ['too_many'] * 4, lambda defer: defer),
}


@pytest.mark.parametrize('how', LOST)
@fake_clock
async def test_send_after_a_lost_defer_reaches_the_user(how):
    faults, call = LOST[how]
    session = FakeSession(faults)
    ctx = await make_context(session)
    assert await outcome(call(ctx.interaction.response.defer())) != 'returned'
    assert session.faults == []
    # The library cannot know the type of the accepted response
    assert ctx.interaction.response.type is None
    assert not ctx.interaction.response.is_done()
    assert await outcome(ctx.send('sorry')) == 'returned'
    assert await outcome(ctx.send('details')) == 'returned'
    assert session.visible == ['sorry', 'details']
    # The second one knew about the refusal of the first one
    assert [entry for entry in session.log if entry == ('callback', 400)] == [('callback', 400)]


@pytest.mark.parametrize('call', [lambda ctx: ctx.typing(), lambda ctx: ctx.defer()])
@fake_clock
async def test_public_defers_after_a_lost_defer_succeed(call):
    session = FakeSession(['lost_hang'])
    ctx = await make_context(session)
    await cut_off(ctx.interaction.response.defer())
    assert await outcome(call(ctx)) == 'returned'
    assert await outcome(call(ctx)) == 'returned'  # now without a request
    assert session.log == [('callback', 200), ('callback', 400)]


@fake_clock
async def test_private_answers_after_a_lost_defer_are_held_back():
    """Guard. Nobody knows what was accepted. After a public defer, the first follow-up is public."""
    session = FakeSession(['lost_hang'])
    ctx = await make_context(session)
    await cut_off(ctx.interaction.response.defer())
    for _ in range(2):
        assert is_plain_refusal(await outcome(ctx.send('secret', ephemeral=True)))
    assert is_plain_refusal(await outcome(ctx.typing(ephemeral=True)))
    assert is_plain_refusal(await outcome(ctx.defer(ephemeral=True)))
    assert session.visible == []


@pytest.mark.parametrize('faults', [['lost_502'], ['lost_reset'], ['lost_hang']])
@fake_clock
async def test_lost_private_defer_keeps_its_private_followup(faults):
    """Guard. Its owner may still follow up and rely on it."""
    session = FakeSession(faults)
    ctx = await make_context(session)
    result = await outcome(asyncio.wait_for(ctx.defer(ephemeral=True), 5))
    assert result != 'returned'
    assert isinstance(await outcome(ctx.send('sorry')), discord.HTTPException)
    assert session.visible == []


@fake_clock
async def test_user_code_that_asks_is_done_after_a_lost_defer_publishes_nothing():
    """Guard. is_done() does not become true: a follow-up would take the defer's place and be public."""
    session = FakeSession(['lost_hang'])
    interaction = (await make_context(session)).interaction
    await cut_off(interaction.response.defer())
    assert is_plain_refusal(await outcome(interaction.response.send_message('secret', ephemeral=True)))
    assert not interaction.response.is_done()
    assert session.visible == []


@fake_clock
async def test_refused_response_changes_nothing():
    """Guard. Discord refused the first one for its content, so nothing was accepted."""
    session = FakeSession(['invalid'])
    response = (await make_context(session)).interaction.response
    assert (await outcome(response.send_message(''))).code == 50035
    assert response.type is None
    assert await outcome(response.defer()) == 'returned'
    assert response.type is discord.InteractionResponseType.deferred_channel_message


# ---- a defer that the library sends again (RetryReported) ----


@pytest.mark.parametrize('fault', ['lost_502', 'lost_reset'])
@fake_clock
async def test_command_carries_on_if_the_reply_to_its_defer_is_lost(fault):
    session = FakeSession([fault])
    bot = make_bot(session)
    errors = []

    @bot.hybrid_command()
    async def go(ctx):
        await ctx.defer()
        await ctx.send('the answer')

    @go.error
    async def go_error(ctx, error):
        errors.append(error)

    assert await dispatch(bot, make_interaction(bot)) == []
    assert errors == []
    assert session.visible == ['the answer']


@fake_clock
async def test_defer_that_loses_carries_on():
    ctx = await make_context(FakeSession())
    results = await asyncio.gather(outcome(ctx.interaction.response.send_message('hi')), outcome(ctx.defer()))
    assert results == ['returned', 'returned']


@fake_clock
async def test_defer_after_a_known_response_raises():
    """Guard. This is documented."""
    ctx = await make_context(FakeSession())
    await ctx.defer()
    error = await outcome(ctx.defer())
    assert is_responded(error) and not isinstance(error, discord.HTTPException)


# ---- one event that is delivered twice ----


@pytest.mark.parametrize('faults', [['ok'], ['ok', 'invalid']])
@pytest.mark.parametrize('first', ['send', 'defer', 'typing'])
@fake_clock
async def test_second_delivery_shows_nothing(first, faults):
    """Guard. 40060 means that a response was accepted, but not that it was this one's."""
    session = FakeSession(faults)
    bot = make_bot(session)

    @bot.hybrid_command()
    async def go(ctx):
        if first != 'send':
            await getattr(ctx, first)()
        await ctx.send('the answer')

    @go.error
    async def go_error(ctx, error):
        await ctx.send('sorry')

    interaction = make_interaction(bot)
    twin = deliver_again(interaction)
    if faults[-1] == 'invalid':
        await interaction.response.send_message('the answer')
    else:
        await dispatch(bot, interaction)
    await dispatch(bot, twin)
    assert session.visible == ['the answer']
    assert not twin.response.is_done()


@fake_clock
async def test_second_delivery_does_not_raise_interaction_responded():
    """Guard. User code answers that with a follow-up."""
    session = FakeSession()
    interaction = (await make_context(session)).interaction
    twin = deliver_again(interaction)
    await interaction.response.send_message('the answer')
    assert is_plain_refusal(await outcome(twin.response.send_message('the answer')))


# ---- error handlers that run twice (HandlerTwice) ----


async def fail(interaction):
    raise ValueError


async def fail_menu(interaction, user: discord.User):
    raise ValueError


class Failing:
    """A bot with a command that fails, and a record of the errors that its handlers get."""

    def __init__(self, kind, handler, tree_handler=None):
        self.bot = make_bot(FakeSession())
        self.heard, self.tree_heard = [], []
        self.kind = kind
        if kind == 'menu':
            command = self.bot.tree.context_menu(name='go')(fail_menu)
        else:
            command = self.bot.tree.command(name='go', description='go')(fail)

        @command.error
        async def on_error(interaction, error):
            self.heard.append(error)
            await handler(error)

        @self.bot.tree.error
        async def on_tree_error(interaction, error):
            self.tree_heard.append(error)
            if tree_handler is not None:
                await tree_handler(error)

    async def run(self):
        self.interaction = make_interaction(self.bot, kind=self.kind)
        return await dispatch(self.bot, self.interaction)


async def reraise(error):
    raise error


async def ignore(error):
    pass


async def break_down(error):
    raise RuntimeError('could not answer')


@fake_clock
async def test_error_handler_that_raises_the_error_again_runs_once():
    failing = Failing('command', reraise)
    await failing.run()
    assert [type(error) for error in failing.heard] == [app_commands.CommandInvokeError]
    assert failing.tree_heard == failing.heard


@pytest.mark.parametrize('kind', ['command', 'menu'])
@fake_clock
async def test_tree_error_handler_that_raises_the_error_again_runs_once(kind):
    failing = Failing(kind, ignore, reraise)
    unhandled = await failing.run()
    assert len(failing.heard) == 1
    assert failing.tree_heard == failing.heard
    assert unhandled == failing.heard  # guard: asyncio reports it


@pytest.mark.parametrize('other', [False, True])
@fake_clock
async def test_context_menu_error_handler_that_raises_again_ends_quietly(other):
    """Guard. The tree's handler gets what the menu's handler raised, and nothing is left for asyncio to report."""
    replacement = app_commands.AppCommandError('other')
    raised = []

    async def raise_again(error):
        raised.append(replacement if other else error)
        raise raised[0]

    failing = Failing('menu', raise_again)
    assert await failing.run() == []
    assert len(failing.heard) == 1
    assert failing.tree_heard == raised


@fake_clock
async def test_context_menu_error_handler_does_not_hear_failed_checks():
    """Guard. Only the tree's handler answers if CommandTree.interaction_check raises."""
    failing = Failing('menu', ignore)

    async def check(interaction):
        raise app_commands.CheckFailure

    failing.bot.tree.interaction_check = check
    assert await failing.run() == []
    assert failing.heard == []
    assert [type(error) for error in failing.tree_heard] == [app_commands.CheckFailure]


# ---- error handlers that are skipped (OnErrorSkipped) ----


@pytest.mark.parametrize('kind', ['command', 'menu'])
@fake_clock
async def test_tree_error_handler_runs_if_the_commands_own_fails(kind):
    failing = Failing(kind, break_down)
    unhandled = await failing.run()
    assert [type(error) for error in failing.tree_heard] == [app_commands.CommandInvokeError]
    assert failing.tree_heard == failing.heard
    assert [type(error) for error in unhandled] == [RuntimeError]


@pytest.mark.parametrize('kind', ['command', 'menu'])
@fake_clock
async def test_cancelled_error_handler_does_not_start_the_next_one(kind):
    """Guard. A handler that starts in a cancelled task would delay the bot's shutdown."""
    started = asyncio.Event()

    async def wait(error):
        started.set()
        await asyncio.sleep(1000)

    failing = Failing(kind, wait)
    task = asyncio.create_task(failing.run())
    await started.wait()
    (invoker,) = [task for task in asyncio.all_tasks() if task.get_name() == 'CommandTree-invoker']
    invoker.cancel()
    assert [type(error) for error in await task] == [asyncio.CancelledError]
    assert failing.tree_heard == []


class Hybrid:
    """The same for a hybrid command, which reports to on_command_error."""

    def __init__(self, handler):
        self.session = FakeSession()
        self.bot = make_bot(self.session)
        self.heard = []

        @self.bot.hybrid_command()
        async def go(ctx):
            raise ValueError

        @go.error
        async def go_error(ctx, error):
            await handler(error)

        @self.bot.event
        async def on_command_error(ctx, error):
            self.heard.append(type(error))

        self.command = go


@fake_clock
async def test_on_command_error_runs_if_the_hybrid_commands_own_handler_fails():
    hybrid = Hybrid(break_down)
    await dispatch(hybrid.bot, make_interaction(hybrid.bot))
    assert hybrid.heard == [commands.HybridCommandError]


@fake_clock
async def test_on_command_error_runs_if_the_prefix_commands_own_handler_fails():
    hybrid = Hybrid(break_down)
    ctx = await make_context(hybrid.session)
    ctx.interaction, ctx.bot = None, hybrid.bot
    error = commands.CommandInvokeError(ValueError())
    assert isinstance(await outcome(hybrid.command.dispatch_error(ctx, error)), commands.CommandInvokeError)
    await asyncio.sleep(0)
    assert hybrid.heard == [commands.CommandInvokeError]


@fake_clock
async def test_cancelled_handler_of_a_hybrid_command_ends_at_once():
    """Guard. The library takes a cancelled handler for one that returned, and on_command_error is a task of its own."""
    started = asyncio.Event()

    async def wait(error):
        started.set()
        await asyncio.sleep(1000)

    hybrid = Hybrid(wait)
    hybrid.bot.tree._from_interaction(make_interaction(hybrid.bot))
    await started.wait()
    (invoker,) = [task for task in asyncio.all_tasks() if task.get_name() == 'CommandTree-invoker']
    now = asyncio.get_running_loop().time()
    invoker.cancel()
    await asyncio.wait([invoker])
    assert asyncio.get_running_loop().time() - now < 1
    await asyncio.sleep(0)
    assert hybrid.heard == [commands.HybridCommandError]


# ---- Interaction.command_failed (FailedFlag) ----


@fake_clock
async def test_command_failed_is_set_for_context_menus():
    failing = Failing('menu', ignore)
    await failing.run()
    assert failing.interaction.command_failed


@pytest.mark.parametrize('handler', [ignore, break_down])
@fake_clock
async def test_command_failed_is_set_for_hybrid_commands(handler):
    hybrid = Hybrid(handler)
    interaction = make_interaction(hybrid.bot)
    await dispatch(hybrid.bot, interaction)
    assert interaction.command_failed


@fake_clock
async def test_command_failed_is_not_set_for_a_command_that_works():
    """Guard."""
    bot = make_bot(FakeSession())

    @bot.tree.context_menu(name='menu')
    async def menu(interaction, user: discord.User):
        pass

    @bot.hybrid_command()
    async def go(ctx):
        pass

    for name, kind in (('menu', 'menu'), ('go', 'command')):
        interaction = make_interaction(bot, name, kind)
        await dispatch(bot, interaction)
        assert not interaction.command_failed


# ---- delete_after (DeleteNoise) ----


async def send_and_delete(ctx):
    await ctx.interaction.response.send_message('bye', delete_after=5)


async def edit_and_delete(ctx):
    interaction = make_interaction(ctx.bot, kind='component')
    await interaction.response.edit_message(content='bye', delete_after=5)


async def context_send_and_delete(ctx):  # InteractionMessage.delete
    await ctx.send('bye', delete_after=5)


async def follow_up_and_delete(ctx):  # WebhookMessage.delete
    await ctx.interaction.response.defer()
    await ctx.send('bye', delete_after=5)


@pytest.mark.parametrize('fault', ['lost_disconnect', 'not_json'])
@pytest.mark.parametrize('call', [send_and_delete, edit_and_delete, context_send_and_delete, follow_up_and_delete])
@fake_clock
async def test_failed_deletion_is_ignored(call, fault):
    escaped = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: escaped.append(context))
    session = FakeSession()
    await call(await make_context(session))
    session.faults = [fault]
    await asyncio.sleep(10)
    gc.collect()
    assert session.log[-1][0] == 'delete'
    assert escaped == []


@fake_clock
async def test_failed_deletion_of_a_channel_message_is_ignored():
    escaped, calls = [], []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: escaped.append(context))

    async def delete_message(*args, **kwargs):
        calls.append(args)
        raise discord.RateLimited(120)  # with Client(max_ratelimit_timeout=...)

    ctx = await make_context(FakeSession())
    ctx.bot.http.delete_message = delete_message
    await discord.PartialMessage(channel=ctx.channel, id=77).delete(delay=5)
    await asyncio.sleep(10)
    gc.collect()
    assert len(calls) == 1
    assert escaped == []


@fake_clock
async def test_deletion_survives_garbage_collection():
    """Guard. The library keeps no reference to the task, but the event loop does."""
    session = FakeSession()
    await send_and_delete(await make_context(session))
    for _ in range(20):
        gc.collect()
        await asyncio.sleep(0.5)
    assert session.visible == []


# ---- the webhook rate limit. The fixes above need that a reply is handed over at once ----


@fake_clock
async def test_accepted_defer_is_known_if_the_rate_limit_is_used_up():
    """Guard."""
    ctx = await make_context(FakeSession(['limited']))
    assert await outcome(asyncio.wait_for(ctx.defer(), 0.6)) == 'returned'
    assert ctx.interaction.response.is_done()


@fake_clock
async def test_cancelled_followup_does_not_block_the_deletion():
    """Guard."""
    session = FakeSession(['ok', 'limited'])
    ctx = await make_context(session)
    await ctx.interaction.response.send_message('hi', delete_after=0.3)
    await outcome(asyncio.wait_for(ctx.send('more'), 0.05))
    await asyncio.sleep(60)
    assert ('delete', 204) in session.log


@fake_clock
async def test_translator_that_answers_does_not_hang():
    """Guard. A lock in InteractionResponse would wait for itself here."""
    interaction = make_interaction(make_bot(FakeSession()), kind='autocomplete')

    class Translator(app_commands.Translator):
        async def translate(self, string, locale, context):
            await interaction.response.autocomplete([])
            return 'x'

    await interaction.client.tree.set_translator(Translator())
    choice = app_commands.Choice(name=app_commands.locale_str('x'), value='x')
    error = await outcome(asyncio.wait_for(interaction.response.autocomplete([choice]), 60))
    assert isinstance(error, discord.HTTPException) and error.code == 40060


# ---- known limits. See specs/interaction-response/README.md ----


@fake_clock
async def test_message_is_shown_twice_if_the_reply_to_it_is_lost():
    """Nobody can tell whether the accepted response was this message."""
    session = FakeSession(['lost_502'])
    ctx = await make_context(session)
    await ctx.send('the answer')
    assert session.visible == ['the answer', 'the answer']


@fake_clock
async def test_message_is_lost_if_discord_no_longer_knows_the_interaction():
    session = FakeSession(['lost_hang'], late_code=10062)
    ctx = await make_context(session)
    await outcome(asyncio.wait_for(ctx.defer(), 5))
    assert isinstance(await outcome(ctx.send('sorry')), discord.NotFound)


@fake_clock
async def test_second_delivery_with_a_lost_reply_can_use_up_a_private_followup():
    session = FakeSession(['ok', 'drop_502'])
    ctx = await make_context(session)
    twin = await ctx.bot.get_context(deliver_again(ctx.interaction))
    await ctx.defer(ephemeral=True)
    await twin.send('sorry')
    await ctx.send('secret')
    assert session.public == ['secret']
