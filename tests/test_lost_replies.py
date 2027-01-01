"""Requests whose reply is lost: the connection ends, and Discord may have handled the request or not.

See "A lost reply" in specs/http-ratelimit/README.md and specs/http-ratelimit/LostReply.tla. Discord is the fake in tests/fakes.
Like the real one, it makes one message of two with the same nonce, as long as it remembers the nonce.
"""

from __future__ import annotations

import asyncio
import copy
import io
import itertools
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, List, Optional

import aiohttp
import pytest

import discord
from discord.ext import commands
from discord.http import HTTPClient, Route, handle_message_parameters

from fakes import clock
from fakes.http import FakeSession, Fault, Limits, Rest, server
from fake_views import CHANNEL, on_fake_clock, settle
from test_http_ratelimit import Server as LimitedServer, Trip, answer, client as limited_client, close, outcome, refusal

MESSAGES = r'/channels/\d+/messages'
POST = ('POST', MESSAGES)


def reset(number: Optional[int], cause: type = ConnectionResetError) -> aiohttp.ClientOSError:
    """What aiohttp raises. The number of a reset is 104 on Linux, 54 on macOS, and 22 or 10054 on Windows."""
    error = aiohttp.ClientOSError(number, 'the connection was lost')
    error.__cause__ = cause(number, 'the connection was lost')
    return error


def file(name: str = 'b.txt', content: bytes = b'content') -> discord.File:
    return discord.File(io.BytesIO(content), name)


class Threads:
    """Creates something for each request, and has no way to recognise one that comes twice."""

    def __init__(self) -> None:
        self.made: List[Any] = []

    def handle(self, method, path, query, body, now, files=None):
        self.made.append(body)
        return 201, {}, {'id': str(len(self.made))}


class Discord:
    """An HTTPClient, and the fake Discord that it talks to."""

    def __init__(self, session: Any = None) -> None:
        self.rest = Rest(limits=Limits())
        self.threads = Threads()
        self.rest.mount(self.threads, ('POST', r'/channels/\d+/threads'), auth=True)
        self.http: Any = HTTPClient(asyncio.get_running_loop())
        self.http.token = 'bot'
        self.http._HTTPClient__session = session or FakeSession(self.rest, now=asyncio.get_running_loop().time)

    async def send(self, **kwargs: Any) -> Any:
        with handle_message_parameters(**{'content': 'x', 'nonce': 7, 'file': file(), **kwargs}) as params:
            return await self.http.send_message(2, params=params)

    async def edit(self, message: Any) -> Any:
        kept = SimpleNamespace(to_dict=lambda: {'id': message['attachments'][0]['id']})
        with handle_message_parameters(attachments=[kept, file('new.txt')]) as params:  # type: ignore
            return await self.http.edit_message(2, message['id'], params=params)

    async def thread(self) -> Any:
        return await self.http.request(Route('POST', '/channels/{channel_id}/threads', channel_id=2), json={})

    def files(self) -> List[str]:
        (message,) = self.rest.messages.values()
        return [attachment['filename'] for attachment in message['attachments']]


# -- Every order of faults

# What can happen to one try: whether Discord handles it, and the error that the caller gets if it is the last one
FAULTS = {
    'lost before': (lambda: Fault('drop'), False, 'ServerDisconnectedError'),
    'lost after': (lambda: Fault('drop', after=True), True, 'ServerDisconnectedError'),
    'reset after': (lambda: Fault(reset(22), after=True), True, 'ClientOSError'),
    'cut': (lambda: Fault('cut'), True, 'ClientPayloadError'),
    '502 before': (lambda: Fault(502), False, 'DiscordServerError'),
    '502 after': (lambda: Fault(502, after=True), True, 'DiscordServerError'),
}
MAIN_FAULTS = ['lost before', 'lost after', '502 before', '502 after']


async def call(kind, faults):
    """Makes one call. Gives its result, how many objects or files it made, the number of tries, and how long it took."""
    d = Discord()
    message = await d.send() if kind == 'edit' else None
    d.rest.requests.clear()
    d.rest.plans.extend(FAULTS[fault][0]() for fault in faults)
    began = asyncio.get_running_loop().time()
    if kind == 'message':
        result, made = await outcome(d.send()), len(d.rest.messages)
        assert not made or d.files() == ['b.txt']
    elif kind == 'edit':
        result, made = await outcome(d.edit(message)), len(d.files()) - 1
        assert d.files() == ['b.txt', 'new.txt'][: 1 + made]
    else:
        result, made = await outcome(d.thread()), len(d.threads.made)
    requests = d.rest.requests
    assert all((r.body, r.files) == (requests[0].body, requests[0].files) for r in requests)  # the nonce, and the whole file
    return result, made, len(requests), pytest.approx(asyncio.get_running_loop().time() - began)


def expected(kind, faults):
    handled = tries = 0
    result = ''
    for tries, fault in enumerate([*faults, None], 1):
        _, is_handled, result = FAULTS[fault] if fault else (None, True, 'ok')
        handled += is_handled
        if fault is None or tries == 5 or (kind == 'thread' and not fault.startswith('502')):
            break
    made = handled if kind == 'thread' else min(handled, 1)
    waits = tries if result == 'DiscordServerError' else tries - 1  # it sleeps after the last 502 too
    return result, made, tries, sum(1 + 2 * n for n in range(waits))


@pytest.mark.parametrize('first', FAULTS)
@pytest.mark.parametrize('kind', ['message', 'edit', 'thread'])
def test_every_order_of_faults(kind, first):
    """Up to five tries, and each can go wrong. The rules are those of LostReply.tla:

    - a message is never there twice, and it is there once if the call returned
    - an edit that is applied twice changes nothing the second time
    - a thread has no key, so it isn't asked for again after a lost reply. After a 502 it is, and can be there twice
    """

    async def all_orders():
        # The kinds of a loss differ only in their error, so the first try alone has all of them
        for count in range(5 if first in MAIN_FAULTS else 3):
            for others in itertools.product(MAIN_FAULTS, repeat=count):
                faults = (first, *others)
                result = await call(kind, faults)
                assert result == expected(kind, faults), faults
                if kind == 'message':
                    assert result[1] == 1 if result[0] == 'ok' else result[1] <= 1

    clock.run(all_orders())


# -- What counts as a lost reply


LOST = {
    'closed': aiohttp.ServerDisconnectedError,
    'closed in the body': aiohttp.ClientPayloadError,
    'reset on Linux': lambda: reset(104),
    'reset on macOS': lambda: reset(54),
    'reset on Windows': lambda: reset(22),
    'reset on Windows with a SelectorEventLoop': lambda: reset(10054),
    'aborted': lambda: reset(10053, ConnectionAbortedError),
    'while sending': lambda: reset(32, BrokenPipeError),
    'without a cause': lambda: ConnectionResetError('Cannot write to closing transport'),
}
OTHERS = {
    'refused': lambda: reset(111, ConnectionRefusedError),
    'the file can not be read': lambda: reset(5, OSError),
    'an unrelated error': lambda: FileNotFoundError(2, 'certificate file unavailable'),
    'no reply in time': asyncio.TimeoutError,
}


@pytest.mark.parametrize('error', LOST.values(), ids=LOST)
@clock.fake_clock
async def test_lost_connection(error):
    d = Discord()
    d.rest.plans.append(Fault(error(), after=True))
    message = await d.send()
    d.rest.plans.append(Fault(error(), after=True))
    await d.edit(message)
    assert d.files() == ['b.txt', 'new.txt'] and len(d.rest.requests) == 4


@pytest.mark.parametrize('error', OTHERS.values(), ids=OTHERS)
@clock.fake_clock
async def test_other_errors(error):
    """They raise at once, as before."""
    d = Discord()
    message = await d.send()
    for make in (d.send, lambda: d.edit(message)):
        d.rest.plans.append(Fault(error()))
        assert await outcome(make()) == type(error()).__name__
    assert len(d.rest.requests) == 3


@pytest.mark.parametrize('kind', ['drop', 'reset', 'cut'])
@pytest.mark.asyncio
async def test_real_connection(kind):
    """The same with sockets, whose errors differ by platform."""
    async with aiohttp.ClientSession() as session:
        d = Discord(session)
        async with server(d.rest):
            d.rest.plans.append(Fault(kind, after=True))
            message = await d.send()
            d.rest.plans.append(Fault(kind, after=True))
            await d.edit(message)
    assert d.files() == ['b.txt', 'new.txt'] and len(d.rest.requests) == 4


# -- Which requests are safe


async def tries_after_a_loss(make):
    """How often the library sends a request whose reply is always lost."""
    d = Discord()
    d.rest.mount(Threads(), ('*', '/.*'), auth=True)
    d.rest.plans.extend(Fault('drop') for _ in range(5))
    assert await outcome(make(d.http)) == 'ServerDisconnectedError'
    return len(d.rest.requests)


@pytest.mark.parametrize('method, tries', [('GET', 5), ('PUT', 5), ('PATCH', 5), ('DELETE', 5), ('POST', 1)])
@clock.fake_clock
async def test_methods(method, tries):
    assert await tries_after_a_loss(lambda http: http.request(Route(method, '/guilds/1'))) == tries


SECOND_TIME = {
    'rename an event': (lambda http: http.edit_scheduled_event(1, 2, name='x'), 5),
    'start an event': (lambda http: http.edit_scheduled_event(1, 2, name='x', status=2), 5),
    'end an event': (lambda http: http.edit_scheduled_event(1, 2, name='x', status=3), 1),
    'cancel an event': (lambda http: http.edit_scheduled_event(1, 2, name='x', status=4), 1),
    'rename a server': (lambda http: http.edit_guild(1, name='x'), 5),
    'give a server away': (lambda http: http.edit_guild(1, name='x', owner_id=3), 1),
}


@pytest.mark.parametrize('make, tries', SECOND_TIME.values(), ids=SECOND_TIME)
@clock.fake_clock
async def test_edits_that_discord_refuses_the_second_time(make, tries):
    """An event can't be ended twice, and only its owner can give a server away. A second try would say that it failed."""
    assert await tries_after_a_loss(make) == tries


@pytest.mark.parametrize('nonce, tries', [(None, 1), ('', 1), (0, 5), ('own', 5)])
@clock.fake_clock
async def test_message_without_a_nonce(nonce, tries):
    """Messageable.send always has one. An empty one is none."""

    def make(http):
        with handle_message_parameters('x', nonce=nonce) as params:
            return http.send_message(2, params=params)

    assert await tries_after_a_loss(make) == tries


@clock.fake_clock
async def test_deleted_message_is_not_found():
    """The repeated request finds nothing. That is NotFound, as documented: the message was deleted already."""
    d = Discord()
    message = await d.send()
    d.rest.plans.append(Fault('drop', after=True))
    d.rest.expect(404)
    with pytest.raises(discord.NotFound):
        await d.http.delete_message(2, message['id'])
    assert not d.rest.messages


# -- Every way to send a message


WAYS = {
    'send': lambda d, original: d.channel.send('x'),
    'reply': lambda d, original: original.reply('x'),
    'forward': lambda d, original: original.forward(d.channel),
    'a nonce of the bot': lambda d, original: d.channel.send('x', nonce=5),
    'a text as the nonce': lambda d, original: d.channel.send('x', nonce='own'),
    'an embed': lambda d, original: d.channel.send(embed=discord.Embed(title='x')),
    'a view': lambda d, original: d.channel.send(view=discord.ui.View().add_item(discord.ui.Button(label='x'))),
    'one file': lambda d, original: d.channel.send(file=file()),
    'several files': lambda d, original: d.channel.send('x', files=[file('a.txt', b'1'), file('b.txt', b'2' * 100_000)]),
    'an unknown channel': lambda d, original: d.client.get_partial_messageable(CHANNEL).send('x'),
    'a text command': lambda d, original: context(d, original).send('x'),
    'a reply to a text command': lambda d, original: context(d, original).reply('x'),
}


def context(d, message):
    view = commands.view.StringView('')  # type: ignore
    return commands.Context(message=message, bot=d.client, view=view)


@pytest.mark.parametrize('way', WAYS.values(), ids=WAYS)
@on_fake_clock
async def test_every_way_to_send_a_message(d, way):
    original = await d.channel.send('original')
    before, sent = len(d.messages), len(d.rest.requests)
    d.rest.plans.append(Fault('drop', after=True, only=POST))
    message = await way(d, original)
    first, second = d.rest.requests[sent:]
    assert first.body['nonce'] and first.body['enforce_nonce'] is True
    assert (first.body, first.files) == (second.body, second.files)
    assert len(d.messages) == before + 1 and str(message.id) in d.messages
    assert message.nonce == first.body['nonce']


@on_fake_clock
async def test_bot_repeats_the_call_with_its_nonce(d):
    """All tries fail, and the bot calls again. It gets the message that is there, even if its text is another one."""
    d.rest.plans.extend(Fault('drop', after=True, only=POST) for _ in range(5))
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await d.channel.send('first', nonce='own')
    message = await d.channel.send('second', nonce='own')
    assert message.content == 'first' and len(d.messages) == 1


@on_fake_clock
async def test_files_of_an_edit(d):
    message = await d.channel.send('x', file=file('a.txt'))
    d.rest.plans.append(Fault('drop', after=True, only=('PATCH', '.*')))
    edited = await message.add_files(file('b.txt'))
    assert [attachment.filename for attachment in edited.attachments] == ['a.txt', 'b.txt']


@on_fake_clock
async def test_message_that_was_deleted_before_the_next_try(d):
    """It was there, and somebody has deleted it. Messageable.send documents NotFound for that."""
    d.rest.plans.append(Fault('drop', after=True, only=POST))
    sending = asyncio.create_task(d.channel.send('x'))
    await settle()
    (message,) = d.messages.values()
    d.api.store.delete(message)
    d.rest.expect(404)
    with pytest.raises(discord.NotFound):
        await sending
    assert [violation[0] for violation in d.api.violations] == [10008] and not d.messages
    d.api.violations.clear()


# -- Discord forgets the nonce


@pytest.mark.parametrize('kind, error', [('drop', 'ServerDisconnectedError'), (502, 'DiscordServerError')])
@pytest.mark.parametrize('limit', ['its own', 'global'])
@pytest.mark.parametrize('wait, is_late', [(238, False), (240, True), (1000, True)])
@clock.fake_clock
async def test_next_try_is_too_late(kind, error, limit, wait, is_late):
    """The second try gets a 429 that lasts for long. When it is over, Discord may not know the nonce any more."""
    d = Discord()
    body = {'retry_after': wait, 'global': limit == 'global'}
    d.rest.plans.extend([Fault(kind, after=True), Fault((429, {'Via': '1.1 google'}, body))])
    assert await outcome(d.send()) == (error if is_late else 'ok')
    assert len(d.rest.messages) == 1 and len(d.rest.requests) == (2 if is_late else 3)


@clock.fake_clock
async def test_global_limit_of_another_request_makes_it_too_late():
    """It begins during the pause, so the next try has to wait for it before it is sent."""
    d = Discord()
    d.rest.plans.append(Fault('drop', after=True))
    sending = asyncio.create_task(outcome(d.send()))
    await asyncio.sleep(0.5)
    d.rest.plans.append(Fault((429, {'Via': '1.1 google'}, {'retry_after': 290, 'global': True})))
    await d.thread()
    assert await sending == 'ServerDisconnectedError'
    assert len(d.rest.messages) == 1 and len(d.threads.made) == 1 and len(d.rest.requests) == 3


class SlowSession(FakeSession):
    """The n-th request needs so many seconds to get to Discord, like a big file on a bad line."""

    def __init__(self, rest, delays):
        super().__init__(rest, now=asyncio.get_running_loop().time)
        self.delays = iter(delays)

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        timeout = kwargs.get('timeout')
        await self._during(asyncio.sleep(next(self.delays, 0)), timeout and timeout.total)
        async with super().request(method, url, **kwargs) as response:
            yield response


SLOW = {
    'after a 429': ([0, 0, 70], [Fault((429, {'Via': '1.1 google'}, {'retry_after': 236}))]),
    'after two 504s': ([0, 0, 0, 95], [Fault(504, delay=100), Fault(504, delay=100)]),
}


@pytest.mark.parametrize('kind, error', [('drop', 'ServerDisconnectedError'), (502, 'DiscordServerError')])
@pytest.mark.parametrize('delays, faults', SLOW.values(), ids=SLOW)
@clock.fake_clock
async def test_slow_try_ends_in_time(delays, faults, kind, error):
    """The last try begins soon enough, but it would get to Discord more than 300 seconds after the first one."""
    d = Discord()
    d.http._HTTPClient__session = SlowSession(d.rest, delays)
    d.rest.plans.extend([Fault(kind, after=True), *copy.deepcopy(faults)])
    began = asyncio.get_running_loop().time()
    assert await outcome(d.send()) == error
    assert asyncio.get_running_loop().time() - began == 240
    assert len(d.rest.messages) == 1 and len(d.rest.requests) == len(delays) - 1


@pytest.mark.asyncio
async def test_real_try_ends_in_time(monkeypatch):
    monkeypatch.setattr(discord.http, 'NONCE_SECONDS', 1.5)
    async with aiohttp.ClientSession() as session:
        d = Discord(session)
        async with server(d.rest):
            d.rest.plans.extend([Fault('drop', after=True), Fault('hang')])
            assert await asyncio.wait_for(outcome(d.send()), 30) == 'ServerDisconnectedError'
    assert len(d.rest.messages) == 1 and len(d.rest.requests) == 2


@clock.fake_clock
async def test_time_limit_is_only_for_a_message_that_may_be_there():
    d = Discord()
    d.http._HTTPClient__session = SlowSession(d.rest, [250, 1, 250, 250])
    message = await d.send()  # the first try can take as long as it needs
    d.rest.plans.append(Fault('drop', after=True))
    await d.edit(message)
    assert d.files() == ['b.txt', 'new.txt'] and len(d.rest.requests) == 3


@pytest.mark.parametrize('ahead, is_late', [(200, False), (600, True), (-600, False)])
@clock.fake_clock(patch_time=False)
async def test_computer_sleeps(monkeypatch, ahead, is_late):
    """On Linux and macOS the clock of the event loop stands still meanwhile, and the time of day doesn't. That one can also be
    set back."""
    loop = asyncio.get_running_loop()
    d = Discord()
    monkeypatch.setattr(time, 'time', lambda: 1e9 + loop.time() + (ahead if d.rest.messages else 0))
    d.rest.plans.append(Fault('drop', after=True))
    assert await outcome(d.send()) == ('ServerDisconnectedError' if is_late else 'ok')
    assert len(d.rest.messages) == 1 and len(d.rest.requests) == (1 if is_late else 2)


@clock.fake_clock
async def test_thread_is_never_too_late():
    """A 5xx is repeated for everything, as before, also if Discord can't recognise the second request."""
    d = Discord()
    d.rest.plans.extend([Fault(502), Fault((429, {'Via': '1.1 google'}, {'retry_after': 1000}))])
    await d.thread()
    assert len(d.threads.made) == 1 and len(d.rest.requests) == 3


@clock.fake_clock
async def test_time_counts_from_the_first_lost_try():
    """Each try follows soon enough after the one before. But it was the first that posted the message, 300 seconds ago."""
    d = Discord()
    wait = Fault((429, {'Via': '1.1 google'}, {'retry_after': 150}))
    d.rest.plans.extend([Fault('drop', after=True), wait, Fault(502), wait])
    assert await outcome(d.send()) == 'ServerDisconnectedError'
    assert len(d.rest.messages) == 1 and len(d.rest.requests) == 4


@clock.fake_clock
async def test_edit_is_never_too_late():
    d = Discord()
    message = await d.send()
    d.rest.plans.extend([Fault('drop', after=True), Fault((429, {'Via': '1.1 google'}, {'retry_after': 1000}))])
    await d.edit(message)
    assert d.files() == ['b.txt', 'new.txt']


@clock.fake_clock
async def test_loss_that_is_noticed_late():
    """The connection ends 280 seconds after the message was sent. That is too late for another try."""
    d = Discord()
    d.rest.plans.append(Fault('drop', after=True, delay=280))
    assert await outcome(d.send()) == 'ServerDisconnectedError'
    assert len(d.rest.requests) == 1


# -- Rate limits


PATCH = ('PATCH', '/channels/{channel_id}/messages/{name}')


async def edit(http, name='x'):
    return await http.request(Route(*PATCH, channel_id=1, name=name), json={})


@clock.fake_clock(patch_time=False)
async def test_each_try_counts():
    """Two requests per 10 seconds. Discord has counted the lost one, so the next try has to wait for the next window."""
    limited = LimitedServer(2, 10)
    http = limited_client(limited, [Trip(), Trip(reply=aiohttp.ServerDisconnectedError())])
    await edit(http)
    http._HTTPClient__session.trips = iter([Trip(reply=aiohttp.ServerDisconnectedError())])
    limited.others()  # what the lost request uses up
    await edit(http)
    assert limited.count(429) == 0
    assert limited.times() == close(0, 0, 10)
    assert http._buckets['H:1'].outgoing == 0


@clock.fake_clock(patch_time=False)
async def test_others_go_on_while_a_request_waits():
    """The first request ever. Its reply is lost, and nobody else has to wait for its next try."""
    limited = LimitedServer()
    http = limited_client(limited, [Trip(reply=aiohttp.ServerDisconnectedError())])
    await asyncio.gather(edit(http, 'a'), edit(http, 'b'))
    assert limited.names() == [(0.0, 'a'), (0.0, 'b'), (1.0, 'a')]


@clock.fake_clock(patch_time=False)
async def test_next_try_goes_before_later_requests():
    """The bucket is empty when the wait of a is over. But a is older than b, which is in the queue by then."""
    limited = LimitedServer(1, 10)
    http = limited_client(limited, [Trip(reply=aiohttp.ServerDisconnectedError())])
    lost = asyncio.create_task(edit(http, 'a'))
    await asyncio.sleep(0.5)
    await edit(http, 'o')
    await asyncio.gather(lost, edit(http, 'b'))
    assert limited.names() == [(0.0, 'a'), (0.5, 'o'), (10.5, 'a'), (20.5, 'b')]


LONG_WAITS = {
    'a 429': [Trip(reply=refusal(50))],
    'a 429 of the bucket': [Trip(reply=refusal(50, 0, 50))],
    'a 502': [Trip(reply=answer(502, 0, 50))],
}


@pytest.mark.parametrize('trips', LONG_WAITS.values(), ids=LONG_WAITS)
@clock.fake_clock(patch_time=False)
async def test_maximum(trips):
    """RateLimited would mean that nothing was sent. But the first try may have worked, so the caller gets that error."""
    http = limited_client(LimitedServer(), trips, maximum=30)
    assert await outcome(edit(http)) == 'RateLimited'
    http = limited_client(LimitedServer(), [Trip(reply=aiohttp.ServerDisconnectedError()), *trips], maximum=30)
    began = asyncio.get_running_loop().time()
    assert await outcome(edit(http)) == 'ServerDisconnectedError'
    assert asyncio.get_running_loop().time() - began == pytest.approx(1)  # it doesn't wait for a try that never comes
    assert http._buckets.popitem()[1].outgoing == 0


@pytest.mark.parametrize(
    'kind, first, error',
    [
        ('message', 502, 'DiscordServerError'),
        ('edit', 502, 'RateLimited'),
        ('thread', 502, 'RateLimited'),
        ('thread', 54, 'ClientOSError'),
    ],
)
@clock.fake_clock
async def test_maximum_after_a_first_fault(kind, first, error):
    """A 5xx is a doubt only for a message. After a lost connection everything is in doubt."""
    d = Discord()
    message = await d.send()
    d.http._buckets.clear()
    d.http.max_ratelimit_timeout = 30
    fault = Fault(first) if first == 502 else Fault(reset(first))
    d.rest.plans.extend([fault, Fault((429, {'Via': '1.1 google'}, {'retry_after': 50}))])
    call = {'message': lambda: d.send(nonce=8), 'edit': lambda: d.edit(message), 'thread': d.thread}[kind]
    assert await outcome(call()) == error


@clock.fake_clock(patch_time=False)
async def test_maximum_in_the_queue():
    """The bucket is used up when the request wants its next token."""
    limited = LimitedServer(1, 60)
    http = limited_client(limited, [Trip(reply=aiohttp.ServerDisconnectedError())], maximum=30)
    lost = asyncio.create_task(outcome(edit(http)))
    await asyncio.sleep(0.5)
    await edit(http)
    assert await outcome(edit(http)) == 'RateLimited'
    assert await lost == 'ServerDisconnectedError'


# -- The end of a wait


@pytest.mark.parametrize('how', ['closed', 'cancelled'])
@on_fake_clock
async def test_wait_ends(d, how):
    """Nothing is sent after the client was closed, or the call was cancelled."""
    d.rest.plans.append(Fault('drop', only=POST))
    sending = asyncio.create_task(d.channel.send('x'))
    await settle()
    assert not sending.done() and not d.rest.plans
    before = asyncio.get_running_loop().time()
    if how == 'closed':
        await d.client.close()
        with pytest.raises(RuntimeError, match='The client was closed'):
            await sending
    else:
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
    assert asyncio.get_running_loop().time() == before
    await asyncio.sleep(100)
    assert not d.messages
    assert sum(bucket.outgoing for bucket in d.client.http._buckets.values()) == 0


@on_fake_clock
async def test_connection_that_ends_because_the_client_is_closed(d):
    """Discord may have got the message. The error of the connection says that, and it comes at once."""
    d.rest.plans.append(Fault('hang', after=True, only=POST))
    sending = asyncio.create_task(d.channel.send('x'))
    await settle()
    await d.client.close()
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await sending
    assert len(d.messages) == 1


@on_fake_clock
async def test_webhook_connection_that_ends_because_the_client_is_closed(d):
    d.rest.webhook(1, 'hook', channel=CHANNEL)
    webhook = await d.client.fetch_webhook(1)
    d.rest.plans.append(Fault('hang', after=True, only=('PATCH', '/webhooks/1.*')))
    editing = asyncio.create_task(webhook.edit(name='new'))
    await settle()
    await d.client.close()
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await editing
    assert d.rest.hooks['1']['name'] == 'new'
