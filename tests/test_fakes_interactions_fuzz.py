"""Generated traces and loopback tests. Set INTERACTIONS_LONG=1 for the long profile."""

import asyncio
import io
import json
import struct
import sys
import os
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from hypothesis import given, settings, strategies as st
import pytest
from yarl import URL

from fakes import forms
from fakes.interactions import Interactions
from test_fakes_interactions import CHANNEL, COMMANDS, interaction, paths, replay, schema, send

LONG = os.getenv('INTERACTIONS_LONG') == '1'
fast = settings(max_examples=500 if LONG else 40, derandomize=True, deadline=None, database=None)
wire = settings(max_examples=75 if LONG else 6, derandomize=True, deadline=None, database=None)
scalar = st.none() | st.booleans() | st.integers() | st.text()
keys = st.sampled_from(
    ['type', 'data', 'content', 'flags', 'embeds', 'components', 'name', 'id', 'attachments', 'options', 'choices']
)
json_data = st.recursive(scalar, lambda s: st.lists(s) | st.dictionaries(keys, s))


@fast
@given(st.floats(0, 2**31), st.sampled_from([3, 900]), st.sampled_from([-1, 0, 1]), st.booleans())
def test_boundary(start, deadline, offset, inclusive):
    with Interactions(inclusive=inclusive) as api:
        callback, hook, _ = paths(api.deliver(lambda: start))
        at = start + deadline
        if offset:
            # Adjacent positive binary64 values, including on Python 3.8.
            (bits,) = struct.unpack('>Q', struct.pack('>d', at))
            (at,) = struct.unpack('>d', struct.pack('>Q', bits + offset))
        # Compare exact represented instants, including a sub-ULP fractional start.
        from fractions import Fraction

        elapsed = Fraction(at) - Fraction(start)
        ok = elapsed < deadline or (inclusive and elapsed == deadline)
        if deadline == 3:
            send(api, 'POST', callback, dict(type=5), 204 if ok else 404, None if ok else 10062, at)
        else:
            send(api, 'POST', callback, dict(type=5), 204, at=start)
            send(api, 'POST', hook, dict(content='hi'), 200 if ok else 404, None if ok else 10015, at)


@fast
@given(json_data, keys, st.integers(0, 5))
def test_bad_forms(value, key, route):
    with Interactions() as api:
        cb = paths(api.deliver(lambda: 0))[0]
        field = {key: value}
        method, path, data = [
            ('POST', cb, value),
            ('POST', cb, dict(type=4, data=field)),
            ('POST', CHANNEL, field),
            ('PUT', COMMANDS, [field]),
            ('POST', CHANNEL, dict(components=[field], flags=32768)),
            ('POST', cb, dict(type=9, data=dict(title='form', custom_id='id', components=[field]))),
        ][route]
        status, headers, result = api.handle(method, path, {}, data, lambda: 0)
        schema(path, status, headers, result)
        if status >= 400:
            api.assert_clean(result['code'])
            assert not api.messages and not api.commands and not api.events
            assert not next(iter(api.responses.values())).accepted


@fast
@given(st.lists(st.tuples(st.integers(0, 8), st.booleans()), min_size=1, max_size=100), st.booleans())
def test_many_tokens(actions, only_user):
    with Interactions() as api:
        owners = {'1': '1'} if only_user else {'0': '0', '1': '1'}
        tokens = [paths(api.deliver(lambda: 0, owners=owners)) for _ in range(9)]
        assert len({c for c, _, _ in tokens}) == len(tokens)
        history = [[] for _ in tokens]
        for index, private in actions:
            cb, hook, original = tokens[index]
            sent = history[index]
            if not sent:
                send(api, 'POST', cb, dict(type=5, data=dict(flags=64 * private)), 204)
                sent.append(send(api, 'GET', original)['id'])
            elif only_user and len(sent) == 7:
                send(api, 'POST', hook, dict(content='full'), 400, 40094)
            else:
                result = send(api, 'POST', hook, dict(content=str(index), flags=64 * private))
                assert (result['id'] == sent[0]) == (len(sent) == 1)
                if len(sent) > 1:
                    assert result['flags'] == 64 * private and result['id'] not in sent
                sent.append(result['id'])
        assert len({i for h in history for i in h}) == len(api.messages)
        assert len(api.messages) == sum(max(len(h) - 1, 1) for h in history if h)


@st.composite
def histories(draw):
    # Ticks stop at expiry. Every callback and webhook remains available.
    ops = []
    ticks = 0
    for _ in range(draw(st.integers(1, 50))):
        op = draw(st.integers(1, 12 if ticks < 2 else 11))
        ops.append(op)
        ticks += int(op == 12)
    return ops


@fast
@given(histories())
def test_graph_histories(ops):
    replay(ops)


def dispatch(api, method, path, query, now, uploads, headers, raw):
    if forms.oversized(method, path, len(raw)):
        return 400, {'Content-Type': forms.JSON}, dict(code=40005, message='Request entity too large')
    try:
        parsed, files = forms.decode(headers, raw)
    except ValueError as exc:
        return 400, {'Content-Type': forms.JSON}, dict(code=50035, message=str(exc))
    uploads.extend(content for _, content in files.values())
    response = api.handle(method, path, query, parsed, now, files)
    schema(path, *response)
    return response


class Memory:
    """Test-only session. The HTTP fake owns general fault plans and transport policy."""

    def __init__(self, api, now):
        self.api, self.now = api, now
        self.plan = []
        self.uploads = []
        self.headers = {}
        self.closed = False

    async def close(self):
        self.closed = True

    @asynccontextmanager
    async def request(self, method, url, *, data=None, params=None, **kwargs):
        incoming = dict(kwargs.get('headers') or {})
        if isinstance(data, (str, bytes, bytearray)):
            incoming.setdefault('Content-Type', forms.JSON)
        raw = await forms.encode(incoming, data)
        status, headers, body = dispatch(
            self.api, method, URL(url).path, params or {}, self.now, self.uploads, incoming, raw
        )
        if self.plan:
            fault = self.plan.pop(0)
            if isinstance(fault, Exception):
                raise fault
            await fault

        async def text(**kwargs):
            return json.dumps(body) if body is not None else ''

        yield SimpleNamespace(status=status, headers={k.lower(): v for k, v in headers.items()}, reason='', text=text)


@asynccontextmanager
async def socket(api, now, uploads):
    async def handle(request):
        status, headers, body = dispatch(
            api, request.method, request.path, request.query, now, uploads, request.headers, await request.read()
        )
        return web.Response(status=status, headers=headers, body=json.dumps(body).encode() if body is not None else None)

    app = web.Application(client_max_size=0)
    app.router.add_route('*', '/{path:.*}', handle)
    async with TestServer(app, host='127.0.0.1') as server:
        yield str(server.make_url('/')).rstrip('/')


async def exercise(api, base, private, text, file, count):
    import discord
    from discord.ext import commands
    from discord.http import Route

    with patch.object(Route, 'BASE', base):
        async with commands.Bot(command_prefix='!', intents=discord.Intents.none()) as bot:
            await bot.login('fixture')

            @bot.tree.command()
            async def go(interaction: discord.Interaction):
                pass

            synced = await bot.tree.sync()
            assert [cmd.name for cmd in synced] == ['go']
            guild = discord.Object(2)
            bot.tree.copy_global_to(guild=guild)
            guild_commands = await bot.tree.sync(guild=guild)
            assert [(cmd.name, cmd.guild_id) for cmd in guild_commands] == [('go', 2)]
            events = [api.deliver(lambda: 0, data=dict(name='go', type=1, id=str(synced[0].id))) for _ in range(count)]
            for event in events:
                interaction(event)

            async def respond(event: Any):
                obj = discord.Interaction(data=event, state=bot._connection)
                reply = await obj.response.defer(ephemeral=private)
                assert reply and reply.is_thinking() and reply.is_ephemeral() == private
                original = await obj.original_response()
                result = await obj.followup.send(text, ephemeral=not private, wait=True)
                assert result.id == original.id and result.flags.ephemeral == private and result.content == text
                edited = await obj.edit_original_response(content='edited')
                assert edited.id == original.id and edited.content == 'edited'
                await obj.delete_original_response()

            await asyncio.gather(*(respond(event) for event in events))
            event: Any = api.deliver(lambda: 0)
            obj = discord.Interaction(data=event, state=bot._connection)
            await obj.response.send_message('upload', file=discord.File(io.BytesIO(file), filename='test.txt'))
            last = next(iter(api.messages.values()))
            assert last['attachments'][0]['size'] == len(file)
            return sorted((m, p, status) for m, p, _, _, _, status in api.requests)


@pytest.mark.skipif(sys.version_info < (3, 10), reason='discord.py requires Python 3.10')
@pytest.mark.asyncio
@wire
@given(st.booleans(), st.text(min_size=1), st.binary(), st.integers(1, 16))
async def test_real_client_and_transport_parity(private, text, file, count):
    with Interactions() as memory, Interactions() as remote:
        session = Memory(memory, lambda: 0)
        with patch.object(aiohttp, 'ClientSession', return_value=session):
            a = await exercise(memory, 'http://memory.invalid', private, text, file, count)
        assert session.closed
        uploaded = []
        async with socket(remote, lambda: 0, uploaded) as base:
            b = await exercise(remote, base, private, text, file, count)
        assert a == b and session.uploads == uploaded == [file]
        assert memory.messages == remote.messages


@pytest.mark.asyncio
async def test_held_and_lost_replies():
    with Interactions() as api:
        now = time.time
        cb, hook, orig = paths(api.deliver(now))
        session = Memory(api, now)
        gate = asyncio.get_running_loop().create_future()
        session.plan = [gate, ConnectionResetError()]

        async def post(path, body):
            async with session.request('POST', 'http://memory.invalid' + path, data=json.dumps(body)) as response:
                return response.status

        task = asyncio.create_task(post(cb, dict(type=5)))
        await asyncio.sleep(0)
        assert not task.done() and api.requests[-1][-1] == 204
        with pytest.raises(ConnectionResetError):
            await post(hook, dict(content='delivered'))
        assert send(api, 'GET', orig, at=now())['content'] == 'delivered'
        gate.set_result(None)
        assert await task == 204 and not session.plan


@pytest.mark.asyncio
@pytest.mark.skipif(sys.version_info < (3, 10), reason='discord.py requires Python 3.10')
@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason='File-only callback sends null for the optional, non-nullable content field'
)
async def test_file_only_callback_omits_content():
    import discord
    from discord.http import Route

    api = Interactions(accept_null_content=False)
    session = Memory(api, lambda: 0)
    with patch.object(aiohttp, 'ClientSession', return_value=session), patch.object(Route, 'BASE', 'http://memory.invalid'):
        async with discord.Client(intents=discord.Intents.none()) as client:
            await client.login('fixture')
            event: Any = api.deliver(lambda: 0)
            obj = discord.Interaction(data=event, state=client._connection)
            try:
                await obj.response.send_message(file=discord.File(io.BytesIO(b'x'), filename='a.txt'))
            except discord.HTTPException as exc:
                if exc.code != 50035:
                    raise
                data = api.requests[-1][3]['data']
                if 'content' not in data or data['content'] is not None:
                    raise
                assert 'content' not in data


@pytest.mark.asyncio
@wire
@given(st.lists(st.booleans(), min_size=2, max_size=20), st.integers(0, 1000))
async def test_competing_clients(flags, delay):
    """Each request has a separate TCP connection and races for one acknowledgement."""

    with Interactions() as api:
        at = time.time()
        event = api.deliver(lambda: at)
        callback, _, original = paths(event)
        async with socket(api, lambda: at, []) as base:

            async def submit(index, private):
                async with aiohttp.ClientSession() as client:
                    await asyncio.sleep((index * delay % 1000) / 1000000)
                    data = dict(type=4, data=dict(content=str(index), flags=64 * private))
                    async with client.post(base + callback + '?with_response=true', json=data) as result:
                        reply = await result.json()
                        if result.status == 200:
                            assert reply['resource']['message']['content'] == str(index)
                            return index
                        assert (result.status, reply['code']) == (400, 40060)
                        return None

            results = await asyncio.gather(*(submit(i, flag) for i, flag in enumerate(flags)))
        (winner,) = (i for i in results if i is not None)
        api.assert_clean(*([40060] * (len(flags) - 1)))
        saved = send(api, 'GET', original, at=at)
        assert (saved['content'], saved['flags']) == (str(winner), 64 * flags[winner])


@pytest.mark.asyncio
async def test_large_upload():
    content = bytes(1048577)
    for memory in (True, False):
        with Interactions() as api:
            cb = paths(api.deliver(lambda: 0))[0]
            async with socket(api, lambda: 0, []) as base:
                session = Memory(api, lambda: 0) if memory else aiohttp.ClientSession()
                try:
                    # Match discord.py so older aiohttp keeps the brackets in files[0].
                    form = aiohttp.FormData(quote_fields=False)
                    form.add_field('payload_json', json.dumps(dict(type=4, data=dict(content=None))))
                    form.add_field('files[0]', io.BytesIO(content), filename='a')
                    async with session.request('POST', base + cb, data=form, params={'with_response': 'true'}) as reply:
                        assert reply.status == 200
                        payload = json.loads(await reply.text())
                        assert payload['resource']['message']['attachments'][0]['size'] == len(content)
                finally:
                    await session.close()


@pytest.mark.asyncio
async def test_opaque_file_parts():
    files = [
        ('message/rfc822', b'From: a@example.org\r\n\r\nmail\r\n'),
        ('message/global', b'\xff\r\n--outer-other\r\n'),
        ('multipart/mixed; boundary=inner', b'--inner\r\n\r\nnested\r\n--inner--\r\n'),
        ('text/plain', b'\r\nline\r\n--outerX\r\n--outer--extra\r\n\r\n'),
        ('application/octet-stream', bytes(range(256))),
        ('application/octet-stream', b''),
    ]
    headers = {'Content-Type': 'multipart/form-data; boundary="outer"'}
    raw = (
        b''.join(
            (
                f'--outer\r\nContent-Disposition: form-data; name="files[{i}]"; filename="file{i}"\r\n'
                f'Content-Type: {mime}\r\n\r\n'
            ).encode()
            + value
            + b'\r\n'
            for i, (mime, value) in enumerate(files)
        )
        + b'--outer--\r\n'
    )
    with Interactions() as api:
        uploads = []
        memory = Memory(api, lambda: 0)
        async with socket(api, lambda: 0, uploads) as base, aiohttp.ClientSession() as client:
            for session, received in ((memory, memory.uploads), (client, uploads)):
                async with session.request('POST', base + CHANNEL, headers=headers, data=raw) as reply:
                    result = json.loads(await reply.text())
                    assert reply.status == 200, result
                    assert received == [value for _, value in files]
                    assert [a['size'] for a in result['attachments']] == [len(value) for _, value in files]


@pytest.mark.asyncio
async def test_multipart_bodies():
    headers = {'Content-Type': 'multipart/form-data; boundary=B'}
    with Interactions() as api:
        async with socket(api, lambda: 0, []) as base, aiohttp.ClientSession() as client:
            for suffix, buffer, status in (
                ('filename="x"', bytearray, 200),
                ('filename*', bytes, 400),
                ('filename=', bytes, 400),
            ):
                part = f'--B\r\nContent-Disposition: form-data; name="files[0]"; {suffix}\r\n\r\nabc\r\n--B--\r\n'
                for session in (Memory(api, lambda: 0), client):
                    async with session.request('POST', base + CHANNEL, headers=headers, data=buffer(part.encode())) as reply:
                        assert reply.status == status, (suffix, await reply.text())


@pytest.mark.asyncio
async def test_channel_forms():
    assert not forms.oversized('POST', CHANNEL, 25 << 20)
    assert forms.oversized('POST', CHANNEL, (25 << 20) + 1)
    for memory in (True, False):
        with Interactions() as api:
            async with socket(api, lambda: 0, []) as base:
                session = Memory(api, lambda: 0) if memory else aiohttp.ClientSession()
                try:
                    for mode in ('file', 'fields', 'conflict', 'oversize'):
                        form = aiohttp.FormData(quote_fields=False)
                        if mode in ('fields', 'conflict'):
                            form.add_field('content', 'text')
                            form.add_field('tts', 'true')
                        if mode == 'conflict':
                            form.add_field('payload_json', '{}')
                        if mode == 'oversize':
                            for i in range(2):
                                form.add_field(f'files[{i}]', io.BytesIO(bytes(13 << 20)), filename=f'f{i}')
                        else:
                            form.add_field('files[0]', io.BytesIO(b'hi'), filename='file')
                        async with session.request('POST', base + CHANNEL, data=form) as reply:
                            result = json.loads(await reply.text())
                            if mode in ('oversize', 'conflict'):
                                assert reply.status == 400 and result['code'] == (40005 if mode == 'oversize' else 50035)
                            else:
                                assert reply.status == 200 and result['attachments'][0]['size'] == 2
                                assert result['content'] == ('text' if mode == 'fields' else '')
                                assert result['tts'] == (mode == 'fields')
                    assert len(api.messages) == 2
                finally:
                    await session.close()


@pytest.mark.skipif(sys.version_info < (3, 10), reason='discord.py requires Python 3.10')
@pytest.mark.asyncio
async def test_client_polls():
    import datetime
    import discord
    from discord.http import Route

    with Interactions() as api:
        session = Memory(api, time.time)
        with (
            patch.object(aiohttp, 'ClientSession', return_value=session),
            patch.object(Route, 'BASE', 'http://memory.invalid'),
        ):
            async with discord.Client(intents=discord.Intents.none()) as client:
                await client.login('fixture')
                for deferred in (False, True):
                    event: Any = api.deliver(time.time, guild_id=2)
                    obj = discord.Interaction(data=event, state=client._connection)
                    poll = discord.Poll(question='Pick', duration=datetime.timedelta(hours=24))
                    poll.add_answer(text='a').add_answer(text='b')
                    if deferred:
                        await obj.response.defer()
                        await obj.edit_original_response(poll=poll)
                    else:
                        await obj.response.send_message(poll=poll)
                    msg = await obj.original_response()
                    saved = msg.poll
                    assert saved and saved.question == 'Pick' and saved.expires_at and saved.duration == poll.duration
                    assert [(a.id, a.text) for a in saved.answers] == [(1, 'a'), (2, 'b')]
                    assert not saved.is_finalised() and saved.total_votes == 0
                    with pytest.raises(discord.HTTPException) as error:
                        await obj.edit_original_response(content='changed')
                    assert error.value.code == 520003
                    api.assert_clean(520003)
