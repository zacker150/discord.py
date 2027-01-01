"""Requests that wait while the client is closed, and maybe started again.

They belong to the opening of the client in which they were made, see specs/http-ratelimit/HttpReopen.tla. Discord and the
clock are the fakes in tests/fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import io
import logging
import sys
import time
from contextlib import asynccontextmanager
from typing import Any, Iterable
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest

import discord
from discord.ext import commands, tasks
from discord.http import _Opening, _openings
from discord.webhook.async_ import AsyncWebhookAdapter, async_context
from cached_edits_world import World as EditedWorld
from fakes import clock
from fakes.http import Fault, Rest

from fake_views import APP, CHANNEL, COMMAND, GUILD, Clicks, Form, World, on_fake_clock, settle
from test_http_ratelimit import (
    EPOCH,
    Server,
    Session,
    Trip,
    answer,
    change_trips,
    client,
    fake_clock,
    learn,
    now,
    outcome,
    refusal,
    route,
    send,
    start,
)

CLOSED = 'Session is closed. The client was closed'


async def connected(server: Server, trips: Iterable[Trip] = ()) -> Any:
    """A client that has logged in. `trips` are for its first requests after that."""
    http = client(server)
    await log_in(http, server, trips)
    return http


async def log_in(http: Any, server: Server, trips: Iterable[Trip] = ()) -> None:
    """A start, maybe after Client.close and Client.clear."""
    http.clear()
    http.connector = Mock(closed=False)
    session = Session(server, [Trip(reply=(200, {}, {})), *trips], Trip())
    with patch('aiohttp.ClientSession', lambda **kwargs: session):
        await http.static_login('bot')


def outgoing(http: Any) -> int:
    return sum(bucket.outgoing for bucket in http._buckets.values())


async def ends_at_once(task: Any) -> None:
    """The caller gets the same kind of error as for a request on a closed client."""
    before = now()
    with pytest.raises(RuntimeError, match=CLOSED) as error:
        await task
    assert isinstance(error.value, discord.ClientException)
    assert now() == before


# What the first reply is, so that the request waits for a long time before its next try
WAITS = {
    'the next step': refusal(20, 0, 100),
    'the end of the window': refusal(100, 0, 100),
    'another limit': refusal(20),
    'a limit that lasts longer than the window': refusal(50, 0, 10),
    'the global limit': refusal(20, is_global=True),
    'Discord is down': answer(502, 3, 100),
    'Discord is down and the bucket is empty': answer(502, 0, 100),
}


@pytest.mark.parametrize('reply', WAITS.values(), ids=WAITS)
@pytest.mark.parametrize('reopened', [False, True])
@fake_clock
async def test_wait_before_the_next_try(reply, reopened):
    server = Server()
    http = await connected(server, [Trip(reply=reply)])
    waiting = start(send(http))
    await asyncio.sleep(0.5)
    assert not waiting.done()
    await http.close()
    if reopened:
        await log_in(http, server)
    await ends_at_once(waiting)
    assert outgoing(http) == 0
    await asyncio.sleep(1000)
    assert server.count(200) == (2 if reopened else 1)  # only the logins
    assert not any(bucket._is_retrying for bucket in http._buckets.values())


@fake_clock
async def test_wait_after_a_connection_reset():
    server = Server()
    http = await connected(server, [Trip(reply=ConnectionResetError(54, 'Connection reset by peer'))])
    waiting = start(send(http))
    await asyncio.sleep(0.5)
    await http.close()
    await ends_at_once(waiting)
    assert outgoing(http) == 0


@fake_clock
async def test_queue_of_a_closed_client():
    """The requests in the queue end at once. The next start isn't held up by them, and still knows the limit."""
    server = Server(2, 60)
    http = await connected(server)
    await send(http, 2)
    waiting = [start(send(http, name='o')) for _ in range(6)]
    await asyncio.sleep(1)
    await http.close()
    await log_in(http, server)
    for task in waiting:
        await ends_at_once(task)
    await send(http, 2, name='n')
    assert server.names()[-2:] == [(60.0, 'n')] * 2
    assert server.count(429) == 0 and outgoing(http) == 0
    await asyncio.sleep(1000)
    assert [name for _, name in server.names()].count('o') == 0
    assert http._buckets['H:1'].is_inactive()


@fake_clock
async def test_closed_client_that_waited_for_the_global_limit():
    """The next start still waits for it."""
    server = Server()
    server.limits.global_until = EPOCH + 50
    http = await connected(server)
    told = start(send(http))
    await asyncio.sleep(1)
    knows = start(send(http, channel=2))  # it waits before its first try
    await asyncio.sleep(1)
    await http.close()
    await ends_at_once(told)
    await ends_at_once(knows)
    await log_in(http, server)
    assert now() == pytest.approx(50, abs=0.1)
    await send(http)
    assert server.count(429) == 1


@pytest.mark.parametrize('first', ['the wait ends', 'the client is closed'])
@fake_clock
async def test_wait_ends_when_the_client_is_closed(first):
    """Both happen before the request runs again. It isn't sent, and somebody else can have its token."""
    server = Server(1, 10)
    http = await connected(server)
    await send(http)
    waiting = start(send(http))
    await asyncio.sleep(1)
    bucket = http._buckets['H:1']
    if first == 'the wait ends':
        bucket.reset()
        http._opening.close()
    else:
        http._opening.close()
        bucket.reset()
    await ends_at_once(waiting)
    assert (bucket.outgoing, bucket.available) == (0, 1)
    assert len(server.requests) == 2  # with the login


@pytest.mark.parametrize('reopened', [False, True])
@pytest.mark.parametrize(
    'reply, body',
    # The window of the 429 is over when its body arrives, so the next try needs no wait
    [(answer(502, 3, 100), 0), (refusal(0.1, 0, 0.1, limit=1), 0.5)],
    ids=['that leads to a wait', 'that leads to no wait'],
)
@fake_clock
async def test_late_reply_after_the_client_was_closed(reply, body, reopened):
    """aiohttp can still have data of a closed connection."""
    server = Server()
    http = await connected(server, [Trip(back=1, body=body, reply=reply)])
    waiting = start(send(http))
    await asyncio.sleep(1 + body - 0.1)
    http._opening.close()
    if reopened:
        await log_in(http, server)
    await asyncio.sleep(0.101)
    assert waiting.done()
    await ends_at_once(waiting)
    assert outgoing(http) == 0
    await asyncio.sleep(1000)
    assert [request.path for request in server.requests].count('/channels/1/messages/x') == 1


@pytest.mark.parametrize('number', [1, 2, 3])
@fake_clock
async def test_refusal_that_arrives_after_the_client_was_closed(number):
    """The refused requests go back to the queue, but they must not stay there. Each would use up a token."""
    server = Server()
    http = await connected(server)
    await learn(http)
    change_trips(http, server, [Trip(back=1, reply=refusal(10, 0, 10)) for _ in range(number)])
    refused = [start(send(http)) for _ in range(number)]
    await asyncio.sleep(0.5)
    sent = now() - 0.5
    http._opening.close()
    await asyncio.sleep(0.501)
    for task in refused:
        assert task.done()
        await ends_at_once(task)
    await log_in(http, server)
    bucket = http._buckets['H:1']
    assert bucket.available == 0 and all(future.done() for _, future in bucket._pending_requests)
    await asyncio.wait_for(send(http, 1, name='new'), 20)
    assert server.times()[-1] == pytest.approx(sent + 11, abs=0.1)
    assert outgoing(http) == 0 and not bucket._pending_requests


@pytest.mark.parametrize('number', [9, 13])
@fake_clock
async def test_refusal_that_arrives_after_the_next_start(number):
    """It leaves the queue of the next start in order."""
    server = Server(1, 10)
    http = await connected(server)
    await learn(http)
    change_trips(http, server, [Trip(back=1, reply=refusal(10, 0, 10, limit=1))])
    refused = start(send(http))
    await asyncio.sleep(0.5)
    http._opening.close()
    await log_in(http, server)
    waiting = [start(send(http, name=chr(97 + n))) for n in range(number)]
    await asyncio.sleep(0.501)
    await ends_at_once(refused)
    await asyncio.gather(*waiting)
    assert [name for _, name in server.names()][-number:] == [chr(97 + n) for n in range(number)]


@fake_clock
async def test_refused_request_that_follows_another_bucket():
    """Its limiter would let it go, but it still waits until its own `retry_after` is over."""
    server = Server()
    http = await connected(server)
    await learn(http)
    trips = [Trip(back=0.1, reply=refusal(4, 0, 4)), Trip(back=0.2, reply=answer(200, 4, 1, bucket='OTHER'))]
    change_trips(http, server, trips)
    sending = [start(send(http)) for _ in range(2)]
    await asyncio.sleep(2)
    assert [task.done() for task in sending] == [False, True]
    await http.close()
    await ends_at_once(sending[0])
    assert outgoing(http) == 0


@fake_clock
async def test_request_on_a_closed_client():
    """It doesn't wait for a limit first. The error is the same after clear()."""
    server = Server(1, 100)
    http = await connected(server)
    await send(http)
    await http.close()
    await ends_at_once(start(send(http)))
    http.clear()
    await ends_at_once(start(send(http)))
    await log_in(http, server)
    await send(http)
    assert server.times()[-1] == pytest.approx(100, abs=0.1)


@fake_clock
async def test_request_on_a_closed_client_with_a_maximum_timeout():
    """The limit is too long for it, but that is not what the caller has to know."""
    server = Server(1, 100)
    http = client(server, maximum=30)
    await log_in(http, server)
    await send(http)
    assert await outcome(send(http)) == 'RateLimited'
    await http.close()
    await ends_at_once(start(send(http)))


@fake_clock
async def test_second_login_without_a_close():
    """It doesn't start a new opening, so the next close still ends the waits from before it."""
    server = Server(1, 100)
    http = await connected(server)
    await send(http)
    waiting = start(send(http))
    await settle()
    await log_in(http, server)
    later = start(send(http))
    await settle()
    await http.close()
    await ends_at_once(waiting)
    await ends_at_once(later)
    assert outgoing(http) == 0


@pytest.mark.parametrize('turns', range(8))
@pytest.mark.parametrize('status', [200, 404])
@fake_clock
async def test_next_request_of_a_call_whose_reply_arrives_at_the_close(status, turns):
    """Many methods make one request after another. All of them belong to the opening in which the method was called."""
    server = Server()
    http = await connected(server, [Trip(back=1, reply=answer(status, 3, 5))])

    async def call():
        with contextlib.suppress(discord.NotFound):  # Message.add_files and purge go on after such an error
            await http.request(route(name='first'))
        await http.request(route(name='second'))

    calling = start(call())
    await asyncio.sleep(1)
    for _ in range(turns):
        await asyncio.sleep(0)
    sent = len(server.requests)
    await http.close()
    await log_in(http, server)
    await outcome(calling)
    await asyncio.sleep(100)
    assert [request.path for request in server.requests[sent:]] == ['/users/@me']


@fake_clock
async def test_cancelled_while_the_client_is_closed():
    server = Server(1, 10)
    http = await connected(server)
    await send(http)
    waiting = start(send(http))
    await asyncio.sleep(1)
    http._opening.close()
    waiting.cancel()
    assert await outcome(waiting) == 'CancelledError'
    assert not http._opening._waiters and outgoing(http) == 0


@fake_clock
async def test_nothing_is_left_of_a_wait():
    """Neither of one that ends, nor of a cancelled one."""
    http = await connected(Server(1, 10))
    waiting = start(send(http, 5))
    await asyncio.sleep(1)
    assert len(http._opening._waiters) == 4
    waiting.cancel()
    await outcome(waiting)
    await send(http, 2)
    assert not http._opening._waiters


def test_closing_in_the_next_event_loop():
    """The last loop ended with a request that waits, and without closing the client."""
    server = Server(1, 1000)
    kept = []

    async def first():
        kept.append(client(server))
        await send(kept[0])
        kept.append(start(send(kept[0])))
        await settle()

    loop = clock.FakeClockLoop()
    loop.run_until_complete(first())
    with patch.object(loop, 'call_exception_handler'):
        loop.close()
        asyncio.run(kept[0].close())
        assert kept[0]._opening.is_closed and not kept[1].done()
        kept.clear()
        gc.collect()


# -- the whole client


def tell_to_wait(rest: Rest, seconds: float, *only: str) -> None:
    rest.plans.append(Fault((429, {'Via': 'fake'}, {'retry_after': seconds}), only=only))


MESSAGES = ('POST', '/channels/.*/messages')


@on_fake_clock
async def test_message_of_the_last_start_is_not_sent(d):
    """Its button would also have been stored in the view store of the reopened client."""
    tell_to_wait(d.rest, 15, *MESSAGES)
    view = Clicks('ok')
    sending = asyncio.create_task(d.send(view))
    await settle()
    await d.restart()
    with pytest.raises(RuntimeError, match=CLOSED):
        await sending
    await asyncio.sleep(100)
    assert not d.messages and not d.anything_stored()
    assert (await d.channel.send('new')).content == 'new'


async def start_again(d: Any) -> None:
    """Closes the client and logs in at once, and not after the 5 seconds of World.restart."""
    await d.client.close()
    d.client.clear()
    await d.client._async_setup_hook()
    await d.client.login(d.gateway.token)


@pytest.mark.parametrize('number', [3, 8, 20])
@on_fake_clock
async def test_edits_that_wait_for_their_turn(d, number):
    """They wait before they make a request, and get their turn one after another while the client logs in again."""
    message = await d.channel.send('x', file=discord.File(io.BytesIO(b'a'), 'a.txt'))
    tell_to_wait(d.rest, 15, 'GET', '/channels/.*/messages/.*')
    edits = [message.add_files(discord.File(io.BytesIO(b'b'), 'b.txt')) for _ in range(number)]
    edits = [asyncio.create_task(edit) for edit in edits]
    await settle()
    sent = len(d.rest.requests)
    await start_again(d)
    for edit in edits:
        await ends_at_once(edit)
    await asyncio.sleep(100)
    assert not [request for request in d.rest.requests[sent:] if 'messages' in request.path]
    assert len((await message.fetch()).attachments) == 1


NEW_FILE = lambda: discord.File(io.BytesIO(b'b'), 'b.txt')
LIST_EDITS = {
    'Message.add_files': lambda w: w.message.add_files(NEW_FILE()),
    'Message.remove_attachments': lambda w: w.message.remove_attachments(),
    'Thread.add_tags': lambda w: w.post.add_tags(discord.Object(1)),
    'Thread.remove_tags': lambda w: w.post.remove_tags(discord.Object(1)),
    'Thread.edit': lambda w: w.post.edit(applied_tags=[discord.Object(1)]),
    'ForumChannel.create_tag': lambda w: w.forum.create_tag(name='new'),
    'ForumChannel.edit': lambda w: w.forum.edit(available_tags=[discord.ForumTag(name='new')]),
    'Guild.edit': lambda w: w.guild.edit(invites_disabled=True),
}


@pytest.mark.parametrize('edit', LIST_EDITS.values(), ids=LIST_EDITS)
@fake_clock
async def test_every_edit_that_waits_for_its_turn(edit):
    w = EditedWorld(steps=True)
    first, request = await w.start(edit(w))
    second = asyncio.create_task(edit(w))
    await settle()
    w.discord._opening.close()
    w.discord._opening = _Opening()
    await request.refuse()
    with pytest.raises(discord.HTTPException):
        await first
    await ends_at_once(second)
    assert w.discord.requests == [request]


@pytest.mark.parametrize('how', ['send', 'edit', 'delete'])
@on_fake_clock
async def test_deletion_after_a_delay(d, how):
    """The task that waits for it ends without an error in the log, and the next start doesn't delete the message."""
    before = asyncio.all_tasks()
    message = await d.channel.send('x', delete_after=30 if how == 'send' else None)
    if how == 'edit':
        await message.edit(content='y', delete_after=30)
    elif how == 'delete':
        await message.delete(delay=30)
    # Before Python 3.12, the wait_for of the gateway's fake also makes tasks
    (waiting,) = (task for task in asyncio.all_tasks() - before if 'PartialMessage.delete' in task.get_coro().__qualname__)
    await settle()
    await start_again(d)
    assert waiting.done() and waiting.exception() is None
    await asyncio.sleep(100)
    assert str(message.id) in d.messages


@on_fake_clock
async def test_deletion_after_a_delay_belongs_to_the_opening_of_its_call(d):
    """Its task may begin only after the next start."""
    message = await d.channel.send('x')
    await message.delete(delay=5)
    d.client.http._opening.close()
    d.client.http._opening = _Opening()
    await asyncio.sleep(100)
    assert str(message.id) in d.messages


@on_fake_clock
async def test_deletion_after_a_delay_without_a_close(d):
    message = await d.channel.send('x', delete_after=30)
    await asyncio.sleep(29)
    assert str(message.id) in d.messages
    await asyncio.sleep(2)
    assert str(message.id) not in d.messages


class History:
    """The messages of the channel in pages, which the fake of the whole channel doesn't have."""

    def __init__(self, messages: Any) -> None:
        self.messages = messages

    def handle(self, method, path, query, body, now, *, files):
        ids = sorted((int(id) for id in self.messages if int(id) < int(query.get('before', 1 << 63))), reverse=True)
        return 200, {}, [self.messages[str(id)] for id in ids[: int(query['limit'])]]


@on_fake_clock
async def test_purge(d):
    """It waits for a second after each 100 messages."""
    d.rest.mount(History(d.messages), ('GET', f'/channels/{CHANNEL}/messages'), auth=True)
    d.rest.mounts.insert(0, d.rest.mounts.pop())
    for n in range(150):
        d.api.store.write({'content': str(n)}, time.time(), str(CHANNEL), author=d.api.user)
    purging = asyncio.create_task(d.channel.purge(limit=None, bulk=False))
    while len(d.messages) > 50:
        await asyncio.sleep(0.1)
    assert len(d.messages) == 50 and not purging.done()
    await start_again(d)
    await ends_at_once(purging)
    await asyncio.sleep(100)
    assert len(d.messages) == 50


class SlowTranslator(discord.app_commands.Translator):
    async def translate(self, string, locale, context):
        await asyncio.sleep(1)


@on_fake_clock
async def test_sync_that_waits_for_the_translator(d):
    """Closing the client removes the translator, and that ends the call."""
    tree = discord.app_commands.CommandTree(d.client)
    await tree.set_translator(SlowTranslator())
    tree.command(name='x', description='x')(slash_command)
    syncing = asyncio.create_task(tree.sync())
    await settle()
    await start_again(d)
    with pytest.raises(discord.app_commands.TranslationError):
        await syncing
    assert not [request for request in d.rest.requests if request.method == 'PUT']


async def slash_command(interaction: discord.Interaction) -> None: ...


@on_fake_clock
async def test_file_of_discord_after_the_client_was_closed(d):
    asset = discord.Asset._from_avatar(d.state, 1, 'abc')
    await d.client.close()
    await ends_at_once(asyncio.create_task(asset.read()))
    d.client.clear()
    await ends_at_once(asyncio.create_task(asset.read()))


@fake_clock
async def test_client_that_was_closed_before_its_first_login():
    bot = discord.Client(intents=discord.Intents.none())
    await bot.close()
    await ends_at_once(asyncio.create_task(bot.get_partial_messageable(1).send('x')))


class Goodbye(commands.Cog):
    """Sends a message when the bot closes, as bots do to say that they go offline."""

    def __init__(self, channel: Any) -> None:
        self.channel = channel

    async def cog_unload(self) -> None:
        await self.channel.send('cog')


class Bot(commands.Bot):
    async def close(self) -> None:
        if not self.is_closed():
            await self.get_channel(CHANNEL).send('before')  # type: ignore
        await super().close()


class LeavingTranslator(discord.app_commands.Translator):
    """Client.close unloads it while `is_closed()` is already true."""

    def __init__(self, channel: Any) -> None:
        self.channel = channel

    async def unload(self) -> None:
        await self.channel.send('translator')

    async def translate(self, string, locale, context):
        return None


@pytest.mark.parametrize('wait', [0, 30])
def test_cleanup_can_send_messages(wait):
    """Each of them may even have to wait for a rate limit, and so may one that was under way when close() began."""

    async def main():
        intents = discord.Intents(guilds=True, guild_messages=True)
        bot = Bot('!', intents=intents, help_command=None, guild_ready_timeout=0)
        async with World(bot).running() as d:
            await bot.add_cog(Goodbye(d.channel))
            await bot.tree.set_translator(LeavingTranslator(d.channel))
            for _ in range(4 if wait else 0):
                tell_to_wait(d.rest, wait, *MESSAGES)
            under_way = asyncio.create_task(d.channel.send('under way'))
            await settle()
            began = time.monotonic()
            await bot.close()
            assert (await under_way).content == 'under way'
            assert sorted(m['content'] for m in d.messages.values()) == ['before', 'cog', 'translator', 'under way']
            assert (time.monotonic() - began >= 30) == bool(wait)
            with pytest.raises(RuntimeError, match=CLOSED):
                await d.channel.send('too late')

    clock.run(main(), patch_datetime=True)


@on_fake_clock
async def test_request_that_is_on_its_way_when_the_client_is_closed(d):
    """Discord may have got it, so the error of the connection says more than that the client was closed."""
    d.rest.plans.append(Fault('hang', only=MESSAGES))
    sending = asyncio.create_task(d.channel.send('x'))
    await settle()
    await d.client.close()
    with pytest.raises(Exception) as error:
        await asyncio.wait_for(sending, 1)
    assert not isinstance(error.value, asyncio.TimeoutError)


# -- what the log says about the bot's own handlers, which the bot doesn't handle itself


class HandlersBot(commands.Bot):
    """Each of its handlers calls `work`."""

    def __init__(self) -> None:
        super().__init__('!', intents=discord.Intents(guilds=True, guild_messages=True), guild_ready_timeout=0)
        self.work: Any = None

        @self.event
        async def on_something():
            await self.work()

        @self.command()
        async def text(ctx):
            await self.work()

        @self.command()
        async def convert(ctx, x: WorkConverter): ...

        @self.hybrid_command(name='x', description='x')
        async def hybrid(ctx):
            await self.work()


class WorkConverter(commands.Converter):
    async def convert(self, ctx, argument):
        await ctx.bot.work()


class WorkView(discord.ui.View):
    @discord.ui.button(custom_id='ok')
    async def ok(self, interaction, button):
        await interaction.client.work()


class WorkModal(Form):
    async def on_submit(self, interaction):
        await interaction.client.work()


class WorkItem(discord.ui.DynamicItem[discord.ui.Button], template='work'):
    def __init__(self, item):
        super().__init__(item)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item)

    async def callback(self, interaction):
        await interaction.client.work()


class SlowWorkItem(WorkItem, template='slow'):
    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        await interaction.client.work()


async def event(d):
    d.client.dispatch('something')


def text_command(name):
    async def begin(d):
        message = await d.channel.send(name)
        message.author = discord.Object(1)  # a bot ignores its own commands
        context = await d.client.get_context(message)
        d.invoking = asyncio.create_task(d.client.invoke(context))

    return begin


async def hybrid_command(d):
    await d.command()


async def slash_command_alone(d):
    d.client.tree.clear_commands(guild=None)

    @d.client.tree.command(name='x', description='x')
    async def slash(interaction):
        await d.client.work()

    await d.command()


async def autocomplete(d):
    d.client.tree.clear_commands(guild=None)

    @d.client.tree.command(name='x', description='x')
    async def slash(interaction, text: str): ...

    @slash.autocomplete('text')
    async def complete(interaction, current):
        await d.client.work()

    data = {**COMMAND, 'options': [{'name': 'text', 'type': 3, 'value': 'a', 'focused': True}]}
    await d.interact(d.api.deliver(time.time, kind=4, data=data, guild_id=GUILD, channel_id=CHANNEL))


async def cog_unload(d):
    class Leaving(commands.Cog):
        async def cog_unload(self):
            await d.client.work()

    await d.client.add_cog(Leaving())
    d.removing = asyncio.create_task(d.client.remove_cog('Leaving'))


async def error_handler_of_the_tree(d):
    async def on_error(interaction, error):
        await d.client.work()

    d.client.tree.clear_commands(guild=None)
    d.client.tree.error(on_error)
    await d.command()


async def check_of_the_tree(d):
    async def check(interaction):
        try:
            await d.client.work()
        except (RuntimeError, ValueError) as error:
            raise discord.app_commands.AppCommandError from error

    d.client.tree.clear_commands(guild=None)
    d.client.tree.interaction_check = check
    await d.command()


async def button(d):
    message = await d.send(WorkView())
    await d.click(message.id)


async def modal(d):
    d.client.tree.clear_commands(guild=None)
    d.client.tree.command(name='x', description='x')(slash_command)  # the test answers it with the modal
    await d.send_modal(WorkModal())
    await d.submit()


async def error_handler_of_a_view(d):
    async def on_error(interaction, error, item):
        await d.client.work()

    view = WorkView()
    view.ok.callback = None
    view.on_error = on_error
    message = await d.send(view)
    await d.click(message.id)


async def error_handler_of_a_modal(d):
    async def on_error(interaction, error):
        await d.client.work()

    d.client.tree.clear_commands(guild=None)
    d.client.tree.command(name='x', description='x')(slash_command)
    modal = WorkModal()
    modal.on_submit = None
    modal.on_error = on_error
    await d.send_modal(modal)
    await d.submit()


def dynamic_item(cls, custom_id):
    async def begin(d):
        d.client.add_dynamic_items(cls)
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label='x', custom_id=custom_id))
        message = await d.send(view)
        view.stop()
        await d.click(message.id, custom_id)

    return begin


async def view_timeout(d):
    view = Clicks('ok', timeout=1)
    view.on_timeout = d.client.work
    await d.send(view)
    await asyncio.sleep(1.1)


async def loop(d):
    @tasks.loop(seconds=1)
    async def looping():
        await d.client.work()

    looping.start()


async def loop_that_retries(d):
    @tasks.loop(seconds=1)
    async def looping():
        await d.client.work()

    looping.add_exception_type(RuntimeError, ValueError)
    looping.start()


HANDLERS = {
    'event': event,
    'text command': text_command('!text'),
    'converter': text_command('!convert x'),
    'hybrid command': hybrid_command,
    'slash command': slash_command_alone,
    'error handler of the tree': error_handler_of_the_tree,
    'check of the tree': check_of_the_tree,
    'autocomplete': autocomplete,
    'cog_unload': cog_unload,
    'button': button,
    'error handler of a view': error_handler_of_a_view,
    'modal': modal,
    'error handler of a modal': error_handler_of_a_modal,
    'dynamic item': dynamic_item(WorkItem, 'work'),
    'dynamic item that is not ready': dynamic_item(SlowWorkItem, 'slow'),
    'timeout of a view': view_timeout,
    'tasks.loop': loop,
    'tasks.loop that tries again': loop_that_retries,
}


@contextlib.contextmanager
def log():
    """What the library and asyncio log about errors: the levels."""
    levels = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = lambda record: levels.append(record.levelname) if record.exc_info else None
    loggers = logging.getLogger('discord'), logging.getLogger('asyncio')
    before = [logger.level for logger in loggers]
    gc.collect()
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
    try:
        yield levels
        gc.collect()  # asyncio logs the error of a task when it is freed
    finally:
        for logger, level in zip(loggers, before):
            logger.removeHandler(handler)
            logger.setLevel(level)


LEVELS = {'the client is closed': 'DEBUG', 'the client was started again': 'ERROR', 'the error is another one': 'ERROR'}


@pytest.mark.parametrize('case, level', LEVELS.items(), ids=LEVELS)
@pytest.mark.parametrize('begin', HANDLERS.values(), ids=HANDLERS)
def test_log_about_a_handler(begin, case, level):
    """Every handler that waits for a request while the client is closed gets an error, which is not worth a line."""

    async def main():
        bot = HandlersBot()
        async with World(bot).running() as d:
            waits, restarted = asyncio.Event(), asyncio.Event()

            async def work():
                waits.set()
                if case == 'the error is another one':
                    raise ValueError
                tell_to_wait(d.rest, 50, *MESSAGES)
                try:
                    await d.channel.send('x')
                finally:
                    if case == 'the client was started again':
                        await restarted.wait()

            bot.work = work
            before = asyncio.all_tasks()
            await begin(d)
            await asyncio.wait_for(waits.wait(), 1000)
            await settle()
            if case == 'the client is closed':
                await bot.close()
            elif case == 'the client was started again':
                await start_again(d)
                restarted.set()
            await settle()
            for task in asyncio.all_tasks() - before:
                if task.get_coro().__qualname__ == 'Loop._loop':
                    task.cancel()  # the one that tries again
            await settle()

    with log() as levels:
        try:
            clock.run(main(), patch_datetime=True)
        except AssertionError as error:
            # The loop of the fakes raises what asyncio would log
            assert 'never retrieved' in str(error)
            levels.append('ERROR')
    assert set(levels) == {level}


@pytest.mark.parametrize('begin', [event, text_command('!text'), slash_command_alone], ids=['event', 'text', 'slash'])
def test_own_error_handler_of_a_bot_that_is_closed(begin):
    """It gets the error as always."""
    got = []

    class OwnBot(HandlersBot):
        async def on_error(self, event_method, *args, **kwargs):
            got.append(sys.exc_info()[1])

        async def on_command_error(self, context, exception):
            got.append(exception.__cause__)

    async def main():
        bot = OwnBot()

        async def on_error(interaction, error):
            got.append(error.__cause__)

        bot.tree.error(on_error)
        async with World(bot).running() as d:

            async def work():
                tell_to_wait(d.rest, 50, *MESSAGES)
                await d.channel.send('x')

            bot.work = work
            await begin(d)
            await settle()
            await bot.close()
            await settle()

    with log() as levels:
        clock.run(main(), patch_datetime=True)
    assert [str(error)[: len(CLOSED)] for error in got] == [CLOSED] and not levels


# -- webhooks and interactions, which use the HTTP session of the client


PAUSES = {
    'a rate limit': (429, {'Via': 'fake'}, {'retry_after': 15}),
    'an error of Discord': (502, {}, {}),
    'a connection reset': ConnectionResetError(54, 'Connection reset by peer'),
}


@pytest.mark.parametrize('reopened', [False, True])
@pytest.mark.parametrize('kind', ['response', 'follow-up', 'webhook'])
@pytest.mark.parametrize('pause', PAUSES.values(), ids=PAUSES)
@on_fake_clock
async def test_webhook_call_of_a_closed_client(d, pause, kind, reopened):
    forget_limits()
    interaction = await d.command()
    if kind == 'response':
        request, path = interaction.response.send_message('x'), '/interactions/.*/callback'
    elif kind == 'follow-up':
        await interaction.response.defer()
        request, path = interaction.followup.send('x'), f'/webhooks/{APP}/.*'
    else:
        request, path = (await own_webhook(d)).send('x'), '/webhooks/1/.*'
    d.rest.plans.append(Fault(pause, only=('POST', path)))
    before = len(d.rest.requests)
    sending = asyncio.create_task(request)
    await settle()
    assert not d.rest.plans and not sending.done()
    if reopened:
        await start_again(d)
    else:
        await d.client.close()
    await ends_at_once(sending)
    await asyncio.sleep(100)
    assert [request.method for request in d.rest.requests[before:]].count('POST') == 1


def forget_limits() -> None:
    """Those of an earlier test, whose clock was another one."""
    async_context.set(AsyncWebhookAdapter())


async def own_webhook(d: Any) -> discord.Webhook:
    if '1' not in d.rest.hooks:
        d.rest.webhook(1, 'hook', channel=CHANNEL)
    return await d.client.fetch_webhook(1)


@on_fake_clock
async def test_queue_of_a_webhook(d):
    """All calls of the closed client end. Those of the next start wait for the limit and for nothing else."""
    forget_limits()
    hook = await own_webhook(d)
    tell_to_wait(d.rest, 50, 'POST', '/webhooks/1/.*')
    waiting = [asyncio.create_task(hook.send(f'old {n}')) for n in range(4)]
    await settle()
    told = time.monotonic()
    await d.client.close()
    for task in waiting:
        await ends_at_once(task)
    with pytest.raises(RuntimeError, match=CLOSED):
        await hook.send('on a closed client')
    assert time.monotonic() == told

    await start_again(d)
    hook = await own_webhook(d)
    await asyncio.gather(*(hook.send('new') for _ in range(2)))
    assert time.monotonic() - told == pytest.approx(50, abs=0.1)
    sent = [r.body['content'] for r in d.rest.requests if r.method == 'POST' and r.path.startswith('/webhooks/1')]
    assert sent == ['old 0', 'new', 'new']


@on_fake_clock
async def test_queue_of_a_webhook_without_a_limit(d):
    """The call that gets its turn has nothing to wait for. It looks anyway."""
    forget_limits()
    hook = await own_webhook(d)
    d.rest.plans.append(Fault(502, only=('POST', '/webhooks/1/.*')))
    waiting = [asyncio.create_task(hook.send('x')) for _ in range(3)]
    await settle()
    await d.client.close()
    for task in waiting:
        await ends_at_once(task)


@on_fake_clock
async def test_webhook_with_a_session_of_the_user(d):
    """It has nothing to do with the client, and goes on."""
    forget_limits()
    hook = await own_webhook(d)
    async with aiohttp.ClientSession() as session:
        own = discord.Webhook.partial(hook.id, hook.token, session=session)
        tell_to_wait(d.rest, 50, 'POST', '/webhooks/1/.*')
        sending = asyncio.create_task(own.send('x'))
        await settle()
        await d.client.close()
        await sending


class StandIn:
    """What a user can give as a session: nothing says that it can have weak references."""

    __slots__ = ('headers', 'sent')

    def __init__(self) -> None:
        self.headers, self.sent = {}, 0

    @asynccontextmanager
    async def request(self, *args: Any, **kwargs: Any) -> Any:
        self.sent += 1
        yield Mock(status=204, headers={}, text=AsyncMock(return_value=''))


class WithoutHash(StandIn):
    __slots__ = ('__weakref__',)
    __hash__ = None  # type: ignore


@pytest.mark.parametrize('kind', [StandIn, WithoutHash])
@fake_clock
async def test_webhook_with_any_object_as_its_session(kind):
    session = kind()
    await discord.Webhook.partial(1, 'hook', session=session).send('x')
    assert session.sent == 1


@on_fake_clock
async def test_webhook_for_a_closed_client(d):
    """The error is the same after clear(), when the client has no session any more."""
    url = f'https://discord.com/api/webhooks/{"1" * 18}/{"a" * 68}'
    await d.client.close()
    for _ in range(2):
        with pytest.raises(RuntimeError, match=CLOSED):
            await discord.Webhook.partial(1, 'hook', client=d.client).send('x')
        with pytest.raises(RuntimeError, match=CLOSED):
            await discord.Webhook.from_url(url, client=d.client).send('x')
        d.client.clear()
    new = discord.Client(intents=discord.Intents.none())
    with pytest.raises(TypeError):
        discord.Webhook.partial(1, 'hook', client=new)
    with pytest.raises(ValueError, match='must be logged in'):
        discord.Webhook.from_url(url, client=new)


@pytest.mark.parametrize('then', ['nothing', 'clear', 'start'])
@pytest.mark.parametrize('kind', ['response', 'follow-up', 'webhook'])
@on_fake_clock
async def test_webhook_or_interaction_from_before_the_close(d, kind, then):
    """It is never used with the session of the next start, and the error says why it doesn't work any more."""
    forget_limits()
    interaction = await d.command()
    hook = await own_webhook(d)
    if then == 'start':
        await start_again(d)
    else:
        await d.client.close()
        if then == 'clear':
            d.client.clear()
    sent = len(d.rest.requests)
    with pytest.raises(RuntimeError, match=CLOSED + ' after this webhook or interaction was created'):
        if kind == 'response':
            await interaction.response.send_message('x')
        elif kind == 'follow-up':
            await interaction.followup.send('x')
        else:
            await hook.send('x')
    assert len(d.rest.requests) == sent


@pytest.mark.parametrize('kind', ['response', 'webhook'])
@on_fake_clock
async def test_later_parts_of_a_webhook_call(d, kind):
    """They keep the session of their client, so the next start sends neither queued edits nor late deletions."""
    forget_limits()
    if kind == 'response':
        interaction = await d.command()
        await interaction.response.send_message('x', delete_after=30)
        message, path = await interaction.original_response(), f'/webhooks/{APP}/.*'
    else:
        message, path = await (await own_webhook(d)).send('x', wait=True), '/webhooks/1/.*'
        await message.delete(delay=30)
    tell_to_wait(d.rest, 15, 'GET', path)
    edits = [asyncio.create_task(message.add_files(NEW_FILE())) for _ in range(8)]
    await settle()
    sent = len(d.rest.requests)
    await start_again(d)
    for edit in edits:
        await ends_at_once(edit)
    await asyncio.sleep(100)
    assert not [request for request in d.rest.requests[sent:] if 'webhooks' in request.path]


def test_sessions_are_not_kept():
    """Otherwise a client that is started again and again would leave one each time."""

    async def main():
        server = Server()
        http = await connected(server)
        assert len(_openings) == before + 1
        await http.close()
        await log_in(http, server)
        gc.collect()
        assert len(_openings) == before + 1

    gc.collect()
    before = len(_openings)
    clock.run(main(), patch_time=False)
