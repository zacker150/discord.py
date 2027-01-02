"""Answering an interaction: respond once, then follow up.

A real Bot is logged in to a Discord in memory (tests/fakes), and time is virtual. The tests call the methods of an
interaction from tasks of their own. "Guard" marks behavior that the fixes must keep.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import gc
import io
import logging
import pickle
import time

import discord
from discord import app_commands
from discord.ext import commands
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
import pytest

from fakes import clock, payloads
from fakes.http import Bucket, Fault, Limits, Rest, memory
from fakes.interactions import Interactions

APP, GUILD, CHANNEL, USER = 20, 33, 22, 44
JSON = {'Content-Type': 'application/json'}
CALLBACK = ('POST', '/interactions/.*/callback')
FOLLOWUP = ('POST', f'/webhooks/{APP}/.*')
INVALID = (400, JSON, {'code': 50035, 'message': 'Invalid Form Body'})


def fake_clock(test):
    """Virtual time, also for the library's dates: an interaction expires 15 minutes after the date in its ID."""

    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        clock.run(test(*args, **kwargs), patch_datetime=True)

    return wrapper


@contextlib.contextmanager
def no_errors_logged():
    """The loop of fake_clock reports the errors of tasks. Those that the library catches only get into the log."""
    records = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = records.append
    logging.getLogger().addHandler(handler)
    try:
        yield
    finally:
        logging.getLogger().removeHandler(handler)
    assert records == [], [(record.getMessage(), record.exc_info) for record in records]


class World:
    """Discord, and a bot that is logged in to it. Interactions are handed over here instead of by the gateway.

    `faults` are for the first requests about interactions, `refused` are the codes of all errors that Discord answers with.
    """

    def __init__(self, *faults, refused=(), limits=None, late_code=40060):
        self.faults, self.refused = faults, refused
        self.api = Interactions(APP, activities=True, legacy_modal=True, late_code=late_code)
        self.rest = Rest(bots={'bot': str(APP)}, limits=limits, delay=0.1)
        self.rest.mount(self.api, CALLBACK)
        self.rest.mount(self.api, ('*', f'/webhooks/{APP}/.*'), interaction=True)
        self.rest.mount(self.api, ('*', '/channels/.*'), auth=True)
        self.bot = commands.Bot('!', intents=discord.Intents.none(), max_ratelimit_timeout=30)

    async def __aenter__(self):
        async_context.set(AsyncWebhookAdapter())  # no rate limits left from an earlier test, whose clock was another one
        self._cleanup = contextlib.ExitStack()
        self._cleanup.enter_context(no_errors_logged())
        self._cleanup.enter_context(memory(self.rest))
        try:
            await self.bot.login('bot')
        except BaseException:
            self._cleanup.close()
            raise
        self.rest.plans.extend(self.faults)
        self.rest.expect(*(404 if code in (10008, 10015, 10062) else 400 for code in self.refused))
        return self

    async def __aexit__(self, *exc):
        await self.bot.close()
        if not self._cleanup.__exit__(*exc) and exc[0] is None:
            self.api.assert_clean(*self.refused)

    def interaction(self, kind='command', name='go'):
        """A new one. `kind` is command, menu (a user menu), autocomplete or component (a button on a message)."""
        where = dict(user_id=USER, guild_id=GUILD, channel_id=CHANNEL)
        if kind == 'component':
            button = dict(type=2, style=1, label=name, custom_id=name)
            panel = dict(content='panel', components=[dict(type=1, components=[button])])
            message = self.api.store.write(panel, time.time(), str(CHANNEL), author=self.api.user)
            return self.receive(self.api.click(time.time, message['id'], name, **where))
        data = dict(id='5', name=name, type=1)
        if kind == 'menu':
            member = payloads.member(USER, permissions='0')
            user = member.pop('user')
            del member['deaf'], member['mute']
            data.update(type=2, target_id=user['id'])
            data['resolved'] = dict(users={user['id']: user}, members={user['id']: member})
        if kind == 'autocomplete':
            data['options'] = [dict(name='option', type=3, value='', focused=True)]
        return self.receive(self.api.deliver(time.time, kind=4 if kind == 'autocomplete' else 2, data=data, **where))

    def receive(self, event):
        return discord.Interaction(data=event, state=self.bot._connection)

    def again(self, interaction):
        """The same event, delivered a second time: a new object with the same id."""
        return self.receive(self.api.replay(interaction.token))

    async def context(self):
        @self.bot.hybrid_command()
        async def go(ctx):
            pass

        return await self.bot.get_context(self.interaction())

    def shown(self):
        """The messages in the channel. A deferred response is not one yet."""
        found = [message for message in self.api.messages.values() if not message['flags'] & 128]
        return ['(private) ' * bool(message['flags'] & 64) + message['content'] for message in found]

    def requests(self):
        """What Discord got to see, and the status of its answer, even if that got lost."""
        found = []
        for method, path, _, _, _, status in self.api.requests:
            if not path.startswith('/channels'):
                name = 'callback' if path.endswith('/callback') else 'followup' if method == 'POST' else method.lower()
                found.append((name, status))
        return found


def lost(kind):
    """Discord does the work, but the reply doesn't arrive."""
    if kind == 'reset':
        kind = ConnectionResetError(10054, 'Connection reset by peer')  # the library only repeats a POST for this number
    return Fault(kind, after=True)


async def outcome(coro):
    """What the caller of `coro` sees: 'returned' or the exception."""
    try:
        await coro
    except Exception as e:
        return e
    return 'returned'


async def dispatch(bot, interaction, raises=()):
    """Runs the command as the gateway would, and returns the errors that end its tasks. `raises` are their types."""
    errors = []
    before = asyncio.all_tasks()
    bot.tree._from_interaction(interaction)
    while tasks := asyncio.all_tasks() - before:
        errors += [r for r in await asyncio.gather(*tasks, return_exceptions=True) if isinstance(r, BaseException)]
    assert [type(error) for error in errors] == list(raises), errors
    return errors


def is_plain_refusal(result):
    """The HTTPException for "already acknowledged", and not an InteractionResponded."""
    return isinstance(result, discord.HTTPException) and result.code == 40060 and not is_responded(result)


def is_responded(result):
    return isinstance(result, discord.InteractionResponded)


async def cut_off(coro):
    """The caller gives up after a second."""
    assert isinstance(await outcome(asyncio.wait_for(coro, 1)), asyncio.TimeoutError)


class Modal(discord.ui.Modal, title='modal'):
    name = discord.ui.TextInput(label='name')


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
    async with World(refused=[40060]) as w:
        interaction = w.interaction('component')
        won, error = await asyncio.gather(
            outcome(RESPONSES[winner](interaction.response)), outcome(RESPONSES[loser](interaction.response))
        )
        assert won == 'returned'
        assert is_responded(error)
        assert error.interaction is interaction


@fake_clock
async def test_autocomplete_that_loses_raises_interaction_responded():
    async with World(refused=[40060]) as w:
        response = w.interaction('autocomplete').response
        won, error = await asyncio.gather(outcome(response.autocomplete([])), outcome(response.autocomplete([])))
        assert won == 'returned'
        assert is_responded(error)


async def lost_race():
    async with World(refused=[40060]) as w:
        response = w.interaction().response
        _, error = await asyncio.gather(outcome(response.send_message('hi')), outcome(response.defer()))
        return error


@pytest.mark.parametrize('clause', [discord.InteractionResponded, discord.HTTPException, discord.ClientException])
@fake_clock
async def test_exception_of_a_lost_race_is_caught_by_either_clause(clause):
    with pytest.raises(clause) as info:
        raise await lost_race()
    error = info.value
    assert (error.status, error.code, error.text) == (400, 40060, 'Already acknowledged')
    assert error.response.status == 400
    assert str(error) == str(error.__cause__)
    assert repr(error)


class Reply:
    def __init__(self, status):
        self.status = status


@pytest.mark.parametrize('duplicate', [copy.copy, copy.deepcopy, lambda error: pickle.loads(pickle.dumps(error))])
@fake_clock
async def test_exception_of_a_lost_race_can_be_copied(duplicate):
    error = await lost_race()
    error.interaction = None  # an Interaction cannot be pickled
    error.response = Reply(error.response.status)  # neither can the reply of a client
    copied = duplicate(error)
    assert type(copied) is type(error)
    assert is_responded(copied)
    assert (str(copied), copied.code, copied.response.status) == (str(error), 40060, 400)


@pytest.mark.parametrize('private', [False, True])
@pytest.mark.parametrize('winner', ['defer', 'thinking defer'])
@fake_clock
async def test_response_that_loses_to_a_defer_raises_http_exception(winner, private):
    """Guard. A follow-up in an `except InteractionResponded` could have the wrong visibility after a defer."""
    async with World(refused=[40060]) as w:
        response = w.interaction('component').response
        _, error = await asyncio.gather(
            outcome(RESPONSES[winner](response)), outcome(response.send_message('hi', ephemeral=private))
        )
        assert is_plain_refusal(error)


@fake_clock
async def test_private_defer_that_loses_raises_http_exception():
    """Guard. The follow-ups would not be private."""
    async with World(refused=[40060]) as w:
        response = w.interaction().response
        _, error = await asyncio.gather(outcome(response.send_message('hi')), outcome(response.defer(ephemeral=True)))
        assert is_plain_refusal(error)


@fake_clock
async def test_refusal_after_the_response_time_stays_not_found():
    """Guard."""
    async with World(refused=[10062], late_code=10062) as w:
        response = w.interaction().response
        await asyncio.sleep(4)
        assert isinstance(await outcome(response.send_message('hi')), discord.NotFound)


# ---- Context.send while another task answers (SendRoute) ----


@pytest.mark.parametrize('winner', [name for name in RESPONSES if name != 'edit'])
@fake_clock
async def test_send_follows_up_if_another_response_wins(winner):
    async with World(refused=[40060]) as w:
        ctx = await w.context()
        results = await asyncio.gather(outcome(RESPONSES[winner](ctx.interaction.response)), outcome(ctx.send('the answer')))
        assert results == ['returned', 'returned']
        assert w.shown()[-1] == 'the answer'


@pytest.mark.parametrize('how', ['file', 'files'])
@fake_clock
async def test_send_that_follows_up_sends_the_whole_file(how):
    async with World(refused=[40060]) as w:
        ctx = await w.context()
        file = discord.File(io.BytesIO(b'data'), 'f.txt')
        kwargs = {'file': file} if how == 'file' else {'files': [file]}
        _, result = await asyncio.gather(ctx.defer(), outcome(ctx.send('the answer', **kwargs)))
        assert result == 'returned'
        uploads = [content for request in w.rest.requests for _, content in request.files.values()]
        assert uploads == [b'data', b'data']  # the refused request and the follow-up


@pytest.mark.parametrize('winner', ['defer', 'message'])
@fake_clock
async def test_private_send_that_loses_is_not_published(winner):
    """Guard. After a public defer the follow-up would be public."""
    async with World(refused=[40060]) as w:
        ctx = await w.context()
        _, error = await asyncio.gather(
            RESPONSES[winner](ctx.interaction.response), outcome(ctx.send('secret', ephemeral=True))
        )
        assert isinstance(error, discord.HTTPException) and error.code == 40060
        assert w.shown() == (['hi'] if winner == 'message' else [])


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
    async with World(refused=[40060]) as w:
        ctx = await w.context()

        async def command():
            await ctx.defer(ephemeral=True)
            await asyncio.sleep(1)
            await ctx.send('secret')

        result, error = await asyncio.gather(outcome(command()), outcome(call(ctx)))
        assert result == 'returned'
        assert is_plain_refusal(error)
        assert w.shown() == ['(private) secret']


# ---- Context.typing while another task answers (TypingRoute) ----


@fake_clock
async def test_typing_blocks_at_the_same_time_all_run():
    async with World(refused=[40060]) as w:
        ctx = await w.context()
        ran = []

        async def work(name):
            async with ctx.typing():
                ran.append(name)

        assert await asyncio.gather(outcome(work('a')), outcome(work('b'))) == ['returned', 'returned']
        assert ran == ['a', 'b']


@fake_clock
async def test_typing_continues_if_a_message_wins():
    async with World(refused=[40060]) as w:
        ctx = await w.context()
        results = await asyncio.gather(outcome(ctx.interaction.response.send_message('hi')), outcome(ctx.typing()))
        assert results == ['returned', 'returned']


@fake_clock
async def test_private_typing_that_loses_does_not_run():
    """Guard. Its follow-ups would be public."""
    async with World(refused=[40060]) as w:
        ctx = await w.context()

        async def work():
            async with ctx.typing(ephemeral=True):
                await ctx.send('secret')

        _, error = await asyncio.gather(ctx.defer(), outcome(work()))
        assert is_plain_refusal(error)
        assert w.shown() == []


# ---- an accepted response whose reply is lost (LostAck) ----

TOO_MANY = (429, {**JSON, 'Via': '1.1 google'}, {'code': 0, 'message': 'Slow down.', 'retry_after': 0.1, 'global': False})
LOST = {
    # how the first response fails: the faults, and the call
    'timeout': (lambda: [lost('hang')], lambda defer: asyncio.wait_for(defer, 1)),
    'disconnect': (lambda: [lost('drop')], lambda defer: defer),
    'server errors': (lambda: [lost(502)] + [Fault(502) for _ in range(4)], lambda defer: defer),
    # asked again until the attempts are used up, and the last reply is not a server error
    'server error, then rate limits': (lambda: [lost(502)] + [Fault(TOO_MANY) for _ in range(4)], lambda defer: defer),
}


@pytest.mark.parametrize('how', LOST)
@fake_clock
async def test_send_after_a_lost_defer_reaches_the_user(how):
    faults, call = LOST[how]
    async with World(*faults(), refused=[40060]) as w:
        ctx = await w.context()
        assert await outcome(call(ctx.interaction.response.defer())) != 'returned'
        assert not w.rest.plans
        # The library cannot know the type of the accepted response
        assert ctx.interaction.response.type is None
        assert not ctx.interaction.response.is_done()
        assert await outcome(ctx.send('sorry')) == 'returned'
        assert await outcome(ctx.send('details')) == 'returned'
        assert w.shown() == ['sorry', 'details']
        # Discord refused only one request. The second message knew about the refusal of the first one
        assert w.requests() == [('callback', 200), ('callback', 400), ('followup', 200), ('followup', 200)]


@pytest.mark.parametrize('call', [lambda ctx: ctx.typing(), lambda ctx: ctx.defer()])
@fake_clock
async def test_public_defers_after_a_lost_defer_succeed(call):
    async with World(lost('hang'), refused=[40060]) as w:
        ctx = await w.context()
        await cut_off(ctx.interaction.response.defer())
        assert await outcome(call(ctx)) == 'returned'
        assert await outcome(call(ctx)) == 'returned'  # now without a request
        assert w.requests() == [('callback', 200), ('callback', 400)]


@fake_clock
async def test_private_answers_after_a_lost_defer_are_held_back():
    """Guard. Nobody knows what was accepted. After a public defer, the first follow-up is public."""
    async with World(lost('hang'), refused=[40060] * 4) as w:
        ctx = await w.context()
        await cut_off(ctx.interaction.response.defer())
        for _ in range(2):
            assert is_plain_refusal(await outcome(ctx.send('secret', ephemeral=True)))
        assert is_plain_refusal(await outcome(ctx.typing(ephemeral=True)))
        assert is_plain_refusal(await outcome(ctx.defer(ephemeral=True)))
        assert w.shown() == []


@pytest.mark.parametrize('kind', [502, 'reset', 'hang'])
@fake_clock
async def test_lost_private_defer_keeps_its_private_followup(kind):
    """Guard. Its owner may still follow up and rely on it."""
    # The library asks again after the first two
    async with World(lost(kind), refused=[40060] * (1 if kind == 'hang' else 2)) as w:
        ctx = await w.context()
        result = await outcome(asyncio.wait_for(ctx.defer(ephemeral=True), 5))
        assert result != 'returned'
        assert isinstance(await outcome(ctx.send('sorry')), discord.HTTPException)
        assert w.shown() == []


@fake_clock
async def test_user_code_that_asks_is_done_after_a_lost_defer_publishes_nothing():
    """Guard. is_done() does not become true: a follow-up would take the defer's place and be public."""
    async with World(lost('hang'), refused=[40060]) as w:
        response = w.interaction().response
        await cut_off(response.defer())
        assert is_plain_refusal(await outcome(response.send_message('secret', ephemeral=True)))
        assert not response.is_done()
        assert w.shown() == []


@fake_clock
async def test_refused_response_changes_nothing():
    """Guard. Discord refused the first one for its content, so nothing was accepted."""
    async with World(refused=[50035]) as w:
        response = w.interaction().response
        assert (await outcome(response.send_message('x' * 2001))).code == 50035
        assert response.type is None
        assert await outcome(response.defer()) == 'returned'
        assert response.type is discord.InteractionResponseType.deferred_channel_message


# ---- a defer that the library sends again (RetryReported) ----


@pytest.mark.parametrize('kind', [502, 'reset'])
@fake_clock
async def test_command_carries_on_if_the_reply_to_its_defer_is_lost(kind):
    async with World(lost(kind), refused=[40060]) as w:
        errors = []

        @w.bot.hybrid_command()
        async def go(ctx):
            await ctx.defer()
            await ctx.send('the answer')

        @go.error
        async def go_error(ctx, error):
            errors.append(error)

        await dispatch(w.bot, w.interaction())
        assert errors == []
        assert w.shown() == ['the answer']


@fake_clock
async def test_defer_that_loses_carries_on():
    async with World(refused=[40060]) as w:
        ctx = await w.context()
        results = await asyncio.gather(outcome(ctx.interaction.response.send_message('hi')), outcome(ctx.defer()))
        assert results == ['returned', 'returned']


@fake_clock
async def test_defer_after_a_known_response_raises():
    """Guard. This is documented."""
    async with World() as w:
        ctx = await w.context()
        await ctx.defer()
        error = await outcome(ctx.defer())
        assert is_responded(error) and not isinstance(error, discord.HTTPException)


# ---- one event that is delivered twice ----


@pytest.mark.parametrize('fault', [None, 'invalid'])
@pytest.mark.parametrize('first', ['send', 'defer', 'typing'])
@fake_clock
async def test_second_delivery_shows_nothing(first, fault):
    """Guard. 40060 means that a response was accepted, but not that it was this one's."""
    # `fault` is the answer to the second delivery's first request. The error handler can't answer either
    async with World(refused=[40060] * (1 if fault else 2)) as w:

        @w.bot.hybrid_command()
        async def go(ctx):
            if first != 'send':
                await getattr(ctx, first)()
            await ctx.send('the answer')

        @go.error
        async def go_error(ctx, error):
            await ctx.send('sorry')

        interaction = w.interaction()
        twin = w.again(interaction)
        if fault:
            await interaction.response.send_message('the answer')
            w.rest.plans.append(Fault(INVALID))
        else:
            await dispatch(w.bot, interaction)
        await dispatch(w.bot, twin, raises=[commands.CommandInvokeError])
        assert w.shown() == ['the answer']
        assert not twin.response.is_done()


@fake_clock
async def test_second_delivery_does_not_raise_interaction_responded():
    """Guard. User code answers that with a follow-up."""
    async with World(refused=[40060]) as w:
        interaction = w.interaction()
        twin = w.again(interaction)
        await interaction.response.send_message('the answer')
        assert is_plain_refusal(await outcome(twin.response.send_message('the answer')))


# ---- commands that fail ----


async def fail(interaction):
    raise ValueError


async def fail_menu(interaction, user: discord.User):
    raise ValueError


class Failing:
    """A command that fails, and a record of the errors that its handlers get."""

    def __init__(self, world, kind, handler, tree_handler=None):
        self.world, self.bot = world, world.bot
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

    async def run(self, raises=()):
        self.interaction = self.world.interaction(self.kind)
        return await dispatch(self.bot, self.interaction, raises)


async def reraise(error):
    raise error


async def ignore(error):
    pass


async def break_down(error):
    raise RuntimeError('could not answer')


class Hybrid:
    """The same for a hybrid command, which reports to on_command_error."""

    def __init__(self, world, handler):
        self.bot = world.bot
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


# ---- Interaction.command_failed (FailedFlag) ----


@fake_clock
async def test_command_failed_is_set_for_context_menus():
    async with World() as w:
        failing = Failing(w, 'menu', ignore)
        await failing.run()
        assert failing.interaction.command_failed


@pytest.mark.parametrize('handler', [ignore, break_down])
@fake_clock
async def test_command_failed_is_set_for_hybrid_commands(handler):
    async with World() as w:
        hybrid = Hybrid(w, handler)
        interaction = w.interaction()
        await dispatch(hybrid.bot, interaction, raises=[commands.CommandInvokeError] * (handler is break_down))
        assert interaction.command_failed


@pytest.mark.parametrize('where', ['command', 'cog'])
@fake_clock
async def test_command_failed_is_set_before_the_handlers_of_a_hybrid_command(where):
    seen = []

    class Cog(commands.Cog):
        @commands.hybrid_command()
        async def go(self, ctx):
            raise ValueError

        async def cog_command_error(self, ctx, error):
            seen.append(('cog', ctx.interaction.command_failed))

        if where == 'command':

            @go.error
            async def go_error(self, ctx, error):
                seen.append(('command', ctx.interaction.command_failed))

    async with World() as w:

        @w.bot.event
        async def on_command_error(ctx, error):
            seen.append(('bot', ctx.interaction.command_failed))

        await w.bot.add_cog(Cog())
        await dispatch(w.bot, w.interaction())
        assert seen == [('command', True)] * (where == 'command') + [('cog', True), ('bot', True)]


@pytest.mark.parametrize('kind', ['command', 'menu'])
@fake_clock
async def test_command_failed_is_set_before_the_handlers_of_a_command(kind):
    """Guard for slash commands."""
    seen = []

    async def look(error):
        seen.append(failing.interaction.command_failed)

    async with World() as w:
        failing = Failing(w, kind, look, look)
        await failing.run()
        assert seen == [True, True]


@pytest.mark.parametrize('where', ['command', 'after_invoke'])
@fake_clock
async def test_command_failed_is_taken_from_the_context_of_a_hybrid_command(where):
    """A command that deals with its own error can say that it failed, and so can the hook that runs after it."""
    seen = []
    async with World() as w:

        @w.bot.hybrid_command()
        async def go(ctx):
            ctx.command_failed = where == 'command'

        @go.after_invoke
        async def after(ctx):
            seen.append(ctx.interaction.command_failed)
            ctx.command_failed = True

        interaction = w.interaction()
        await dispatch(w.bot, interaction)
        assert seen == [where == 'command']
        assert interaction.command_failed


@fake_clock
async def test_command_failed_is_not_set_for_a_command_that_works():
    """Guard."""
    async with World() as w:

        @w.bot.tree.context_menu(name='menu')
        async def menu(interaction, user: discord.User):
            pass

        @w.bot.hybrid_command()
        async def go(ctx):
            pass

        for name, kind in (('menu', 'menu'), ('go', 'command')):
            interaction = w.interaction(kind, name)
            await dispatch(w.bot, interaction)
            assert not interaction.command_failed


# ---- error handlers that run twice (HandlerTwice) ----


@fake_clock
async def test_error_handler_that_raises_the_error_again_runs_once():
    async with World() as w:
        failing = Failing(w, 'command', reraise)
        await failing.run(raises=[app_commands.CommandInvokeError])
        assert [type(error) for error in failing.heard] == [app_commands.CommandInvokeError]
        assert failing.tree_heard == failing.heard


@pytest.mark.parametrize('kind', ['command', 'menu'])
@fake_clock
async def test_tree_error_handler_that_raises_the_error_again_runs_once(kind):
    async with World() as w:
        failing = Failing(w, kind, ignore, reraise)
        unhandled = await failing.run(raises=[app_commands.CommandInvokeError])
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

    async with World() as w:
        failing = Failing(w, 'menu', raise_again)
        await failing.run()
        assert len(failing.heard) == 1
        assert failing.tree_heard == raised


@fake_clock
async def test_context_menu_error_handler_does_not_hear_failed_checks():
    """Guard. Only the tree's handler answers if CommandTree.interaction_check raises."""

    async def check(interaction):
        raise app_commands.CheckFailure

    async with World() as w:
        failing = Failing(w, 'menu', ignore)
        failing.bot.tree.interaction_check = check
        await failing.run()
        assert failing.heard == []
        assert [type(error) for error in failing.tree_heard] == [app_commands.CheckFailure]


# ---- error handlers that are skipped (OnErrorSkipped) ----


@pytest.mark.parametrize('kind', ['command', 'menu'])
@fake_clock
async def test_tree_error_handler_runs_if_the_commands_own_fails(kind):
    async with World() as w:
        failing = Failing(w, kind, break_down)
        await failing.run(raises=[RuntimeError])
        assert [type(error) for error in failing.tree_heard] == [app_commands.CommandInvokeError]
        assert failing.tree_heard == failing.heard


def the_invoker():
    (invoker,) = [task for task in asyncio.all_tasks() if task.get_name() == 'CommandTree-invoker']
    return invoker


@pytest.mark.parametrize('kind', ['command', 'menu'])
@fake_clock
async def test_cancelled_error_handler_does_not_start_the_next_one(kind):
    """Guard. A handler that starts in a cancelled task would delay the bot's shutdown."""
    started = asyncio.Event()

    async def wait(error):
        started.set()
        await asyncio.sleep(1000)

    async with World() as w:
        failing = Failing(w, kind, wait)
        task = asyncio.create_task(failing.run(raises=[asyncio.CancelledError]))
        await started.wait()
        the_invoker().cancel()
        await task
        assert failing.tree_heard == []


@fake_clock
async def test_on_command_error_runs_if_the_hybrid_commands_own_handler_fails():
    async with World() as w:
        hybrid = Hybrid(w, break_down)
        await dispatch(hybrid.bot, w.interaction(), raises=[commands.CommandInvokeError])
        assert hybrid.heard == [commands.HybridCommandError]


@fake_clock
async def test_on_command_error_runs_if_the_prefix_commands_own_handler_fails():
    async with World() as w:
        hybrid = Hybrid(w, break_down)
        written = w.api.store.write({'content': '!go'}, time.time(), str(CHANNEL), author=payloads.user(USER))
        channel = w.bot.get_partial_messageable(CHANNEL)
        message = discord.Message(state=w.bot._connection, channel=channel, data=written)
        assert isinstance(await outcome(w.bot.process_commands(message)), commands.CommandInvokeError)
        await asyncio.sleep(0)
        assert hybrid.heard == [commands.CommandInvokeError]


@fake_clock
async def test_cancelled_handler_of_a_hybrid_command_ends_at_once():
    """Guard. The library takes a cancelled handler for one that returned, and on_command_error is a task of its own."""
    started = asyncio.Event()

    async def wait(error):
        started.set()
        await asyncio.sleep(1000)

    async with World() as w:
        hybrid = Hybrid(w, wait)
        hybrid.bot.tree._from_interaction(w.interaction())
        await started.wait()
        invoker = the_invoker()
        now = time.monotonic()
        invoker.cancel()
        await asyncio.wait([invoker])
        assert time.monotonic() - now < 1
        await asyncio.sleep(0)
        assert hybrid.heard == [commands.HybridCommandError]


# ---- delete_after (DeleteNoise) ----


async def send_and_delete(w):
    await w.interaction().response.send_message('bye', delete_after=5)


async def edit_and_delete(w):
    await w.interaction('component').response.edit_message(content='bye', delete_after=5)


async def context_send_and_delete(w):  # InteractionMessage.delete
    await (await w.context()).send('bye', delete_after=5)


async def follow_up_and_delete(w):  # WebhookMessage.delete
    ctx = await w.context()
    await ctx.defer()
    await ctx.send('bye', delete_after=5)


@pytest.mark.parametrize('fault, status', [('drop', 404), (asyncio.TimeoutError(), 204), ('json', 204)], ids=str)
@pytest.mark.parametrize('call', [send_and_delete, edit_and_delete, context_send_and_delete, follow_up_and_delete])
@fake_clock
async def test_failed_deletion_is_ignored(call, fault, status):
    """After a lost reply the library deletes the message again, and it is gone already."""
    async with World(refused=[10008] if status == 404 else []) as w:
        await call(w)
        assert w.shown() == ['bye']
        w.rest.plans.append(Fault(fault, after=True))
        await asyncio.sleep(10)
        assert w.requests()[-1] == ('delete', status)


@fake_clock
async def test_failed_deletion_of_a_channel_message_is_ignored():
    async with World() as w:
        await w.bot.get_partial_messageable(CHANNEL).send('bye', delete_after=5)
        # Longer than the bot's max_ratelimit_timeout, so the library raises RateLimited
        limited = {'code': 0, 'message': 'Slow down.', 'retry_after': 120, 'global': False}
        w.rest.plans.append(Fault((429, {**JSON, 'Via': '1.1 google'}, limited)))
        await asyncio.sleep(10)
        assert [request.status for request in w.rest.requests if request.method == 'DELETE'] == [429]
        assert w.shown() == ['bye']


@fake_clock
async def test_deletion_survives_garbage_collection():
    """Guard. The library keeps no reference to the task, but the event loop does."""
    async with World() as w:
        await send_and_delete(w)
        for _ in range(20):
            gc.collect()
            await asyncio.sleep(0.5)
        assert w.shown() == []


# ---- the webhook rate limit. The fixes above need that a reply is handed over at once ----


@fake_clock
async def test_accepted_defer_is_known_if_the_rate_limit_is_used_up():
    """Guard."""
    limits = Limits()
    limits.bind(Bucket('callback', 1, 1, fixed=True), CALLBACK)
    async with World(limits=limits) as w:
        ctx = await w.context()
        assert await outcome(asyncio.wait_for(ctx.defer(), 0.6)) == 'returned'
        assert ctx.interaction.response.is_done()


@pytest.mark.parametrize('timeout', [0.05, 0.5])  # before and after the reply, which says to wait 5 seconds
@fake_clock
async def test_cancelled_followup_does_not_block_the_deletion(timeout):
    """Guard."""
    limits = Limits()
    limits.bind(Bucket('followup', 1, 5, fixed=True), FOLLOWUP)
    async with World(limits=limits) as w:
        ctx = await w.context()
        await ctx.interaction.response.send_message('hi', delete_after=1)
        await outcome(asyncio.wait_for(ctx.send('more'), timeout))
        await asyncio.sleep(60)
        assert ('delete', 204) in w.requests()


@fake_clock
async def test_translator_that_answers_does_not_hang():
    """Guard. A lock in InteractionResponse would wait for itself here."""
    async with World(refused=[40060]) as w:
        interaction = w.interaction('autocomplete')

        class Translator(app_commands.Translator):
            async def translate(self, string, locale, context):
                await interaction.response.autocomplete([])
                return 'x'

        await w.bot.tree.set_translator(Translator())
        choice = app_commands.Choice(name=app_commands.locale_str('x'), value='x')
        error = await outcome(asyncio.wait_for(interaction.response.autocomplete([choice]), 60))
        assert isinstance(error, discord.HTTPException) and error.code == 40060


# ---- known limits. See specs/interaction-response/README.md ----


@pytest.mark.parametrize('kind', [502, 'reset'])
@fake_clock
async def test_message_is_shown_twice_if_the_reply_to_it_is_lost(kind):
    """Nobody can tell whether the accepted response was this message."""
    async with World(lost(kind), refused=[40060]) as w:
        await (await w.context()).send('the answer')
        assert w.shown() == ['the answer', 'the answer']


@fake_clock
async def test_message_is_lost_if_discord_no_longer_knows_the_interaction():
    async with World(lost('hang'), refused=[10062], late_code=10062) as w:
        ctx = await w.context()
        await outcome(asyncio.wait_for(ctx.defer(), 5))
        assert isinstance(await outcome(ctx.send('sorry')), discord.NotFound)


@fake_clock
async def test_second_delivery_with_a_lost_reply_can_use_up_a_private_followup():
    async with World(refused=[40060]) as w:
        ctx = await w.context()
        twin = await w.bot.get_context(w.again(ctx.interaction))
        await ctx.defer(ephemeral=True)
        w.rest.plans.append(Fault(502))
        await twin.send('sorry')
        await ctx.send('secret')
        assert w.shown() == ['(private) sorry', 'secret']
