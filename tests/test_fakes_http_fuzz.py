"""Deterministic Hypothesis profiles. Set FAKES_HTTP_LONG=1 for the longer run."""

import asyncio
import io
import json
import math
import os
import time
from contextlib import closing
from decimal import Decimal
from typing import Any

import aiohttp
import discord
import pytest
from discord.http import Route
from hypothesis import given, settings, strategies as st

from fakes import clock, payloads
from fakes.http import JSON, Bucket, FakeSession, FakeSyncSession, Fault, Limits, Rest, server
from test_fakes_http import AUTH, CHANNEL, HOOK, NOW, UA, Echo, call, client, form
from test_fakes_http_graph import quota_history, webhook_history

profile = settings(max_examples=200 if os.getenv('FAKES_HTTP_LONG') else 12, deadline=None, derandomize=True, database=None)
content = st.text(min_size=1)
ids = st.integers(1, 2**64 - 1)
wait = st.sampled_from(['true', 'True', '1', 'false', 'False', '0'])
data = st.one_of(
    st.none(), st.booleans(), st.integers(), st.text(), st.lists(st.text()), st.dictionaries(st.text(), st.integers())
)


# A fresh loop per draw consumes a TCP socket pair per example on Windows.
@pytest.fixture(scope='module')
def run_async():
    with closing(asyncio.new_event_loop()) as loop:
        yield loop.run_until_complete
        loop.run_until_complete(loop.shutdown_asyncgens())
        if hasattr(loop, 'shutdown_default_executor'):
            loop.run_until_complete(loop.shutdown_default_executor())


@pytest.fixture(scope='module')
def virtual():
    loop = clock.FakeClockLoop()
    try:
        yield loop
    finally:
        loop.finish()


@profile
@given(st.integers(1, 10), st.integers(1, 5000), st.lists(st.integers(0, 1000), min_size=1))
def test_step_history(limit, step, gaps):
    """Independent queue of occupied slots, with integer millisecond release times."""
    limits = Limits(global_limit=len(gaps), invalid_limit=len(gaps))
    limits.bind(Bucket('step', limit, step / 1000), ('GET', '/gateway'))
    with Rest(limits=limits) as rest:
        queue = []
        now = 0
        for gap in gaps:
            now += gap
            queue = [t for t in queue if t > now]
            status, h, data = call(rest, '/gateway', at=Decimal(NOW) + Decimal(now) / 1000)
            if len(queue) == limit:
                assert status == 429 and data['retry_after'] == max(300, queue[0] - now) / 1000
                assert int(h['Retry-After']) == math.ceil((queue[-1] - now) / 1000)
            else:
                assert status == 200
                queue.append((queue[-1] if queue else now) + step)
            assert int(h['X-RateLimit-Remaining']) == limit - len(queue)
            assert float(h['X-RateLimit-Reset-After']) == (queue[-1] - now) / 1000


@profile
@given(limit=st.integers(1, 100), micros=st.integers(1, 100000000), fraction=st.integers(0, 999))
def test_fractional_windows(limit, micros, fraction):
    limits = Limits(global_limit=limit + 3)
    limits.bind(Bucket('x', limit, micros / 1e6, fixed=True), ('GET', '/gateway'))
    start = Decimal(NOW) + Decimal(fraction) / 1000000
    with Rest(limits=limits) as rest:
        for i in range(limit):
            status, h, _ = call(rest, '/gateway', at=start)
            assert status == 200 and int(h['X-RateLimit-Remaining']) == limit - i - 1
        status, h, body = call(rest, '/gateway', at=start)
        assert status == 429 and h['X-RateLimit-Scope'] == 'user'
        assert int(h['Retry-After']) == math.ceil(micros / 1e6)
        assert float(h['X-RateLimit-Reset-After']) == math.ceil(micros / 1000) / 1000
        assert body['retry_after'] == max(0.3, math.ceil(micros / 1000) / 1000)
        assert Decimal(h['X-RateLimit-Reset']) == NOW + Decimal(math.ceil((fraction + micros) / 1000)) / 1000
        assert call(rest, '/gateway', at=start + Decimal(micros) / 1000000)[0] == 200


@profile
@given(
    st.lists(st.tuples(st.sampled_from(['send', 'fetch', 'edit', 'delete', 'bad']), content, wait), min_size=1, max_size=60),
    ids,
)
def test_history(steps, thread):
    with Rest() as rest:
        rest.threads[str(thread)] = dict(parent_id='2', archived=True)
        rest.webhook()
        expected = {}
        target = '0'
        for i, (op, text, wait_value) in enumerate(steps):
            method = {'send': 'POST', 'fetch': 'GET', 'edit': 'PATCH', 'delete': 'DELETE', 'bad': 'GET'}[op]
            path = HOOK + '/messages/' + target if op not in ('send', 'bad') else HOOK if op == 'send' else '/webhooks/1/no'
            query = {'wait': wait_value, 'thread_id': str(thread)}
            if op == 'bad' or (op != 'send' and target not in expected):
                rest.expect(401 if op == 'bad' else 404)
            status, _, body = call(rest, path, method, {'content': text}, UA, at=NOW + i, query=query)
            if op == 'bad':
                assert status == 401 and body['code'] == 50027
            elif op == 'send':
                target = next(reversed(rest.messages))
                assert int(target) >> 22 == (NOW + i) * 1000 - 1420070400000 and target not in expected
                expected[target] = text
                assert status == (200 if wait_value in ('true', 'True', '1') else 204)
            elif target not in expected:
                assert status == 404 and body['code'] == 10008
            elif op == 'delete':
                assert status == 204
                del expected[target]
            else:
                assert status == 200
                if op == 'edit':
                    expected[target] = text
                    assert body['edited_timestamp'] is not None
            if status == 200:
                payloads.validate('message', body)
                assert body['channel_id'] == str(thread) and body['id'] == target and body['content'] == expected[target]
            if status == 204:
                assert body is None
            assert {key: value['content'] for key, value in rest.messages.items()} == expected


@profile
@given(
    st.sampled_from(
        ['content', 'attachments', 'embeds', 'flags', 'tts', 'allowed_mentions', 'components', 'nonce', 'username']
    ),
    data,
)
def test_random_fields(key, value):
    rest = Rest()
    rest.webhook()
    status, headers, body = call(rest, HOOK, 'POST', {'content': 'x', key: value}, query={'wait': '1'})
    assert headers['Content-Type'] == JSON
    if status == 400:
        assert body['code'] in (50035, 50006, 30015)
        assert not rest.messages and len(rest.violations) == 1
    else:
        assert status == 200 and not rest.violations
        payloads.validate('message', body)


@profile
@given(st.binary(), st.sampled_from([JSON, 'multipart/form-data; boundary=broken', 'text/plain']), st.text())
def test_bad_wire(run_async, raw, mime, path):
    async def run():
        rest = Rest()
        rest.webhook()
        session = FakeSession(rest, headers=UA)
        async with session.request('POST', HOOK, data=b'!' + raw, headers={'Content-Type': mime}) as response:
            assert response.status == 400
            body = await response.json()
            assert body['code'] == 50035 and body['errors']['_errors'][0]['message']
        status, _, _ = call(rest, '/unknown/' + path)
        assert status == 404 and len(rest.violations) == 2

    run_async(run())


@profile
@given(st.binary(), content, st.integers(0, 99999), wait)
def test_wire_parity(run_async, raw, text, index, flag):
    async def run():
        memory, network = Rest(), Rest()
        for rules in (memory, network):
            rules.webhook()
            rules.limits.bind(Bucket('h', 1, 3.51), ('*', '/webhooks/.*'))

        async def answers(session, base):
            result = []
            for _ in range(2):
                async with session.request(
                    'POST', base + HOOK, data=form(raw, text, index), params={'wait': flag}
                ) as response:
                    headers = {
                        k.lower(): v
                        for k, v in response.headers.items()
                        if k.lower().startswith(('x-', 'retry', 'via', 'content-type'))
                    }
                    result.append((response.status, headers, await response.json()))
            return result

        async with server(network, now=lambda: NOW) as base:
            async with FakeSession(memory, now=lambda: NOW, headers=UA) as fake, aiohttp.ClientSession(headers=UA) as real:
                result = await answers(fake, base)
                assert result == await answers(real, base)
                try:
                    import requests
                except ImportError:
                    pass
                else:
                    sync = Rest()
                    sync.webhook()
                    sync.limits.bind(Bucket('h', 1, 3.51), ('*', '/webhooks/.*'))
                    with FakeSyncSession(sync, headers=UA, now=lambda: NOW) as session:
                        assert isinstance(session, requests.Session)
                        for status, h, body in result:
                            res = session.post(
                                base + HOOK,
                                params={'wait': flag},
                                data={'payload_json': json.dumps({'content': text, 'attachments': [{'id': index}]})},
                                files={f'files[{index}]': ('x.dat', raw)},
                            )
                            assert (res.status_code, dict((k.lower(), v) for k, v in res.headers.items()), res.json()) == (
                                status,
                                h,
                                body,
                            )
                        assert sync.requests[0].files == memory.requests[0].files
                assert [status for status, _, _ in result] == [200, 429]
                assert result[0][2]['content'] == text and result[0][2]['attachments'][0]['size'] == len(raw)
                assert memory.requests[0].files == network.requests[0].files == {str(index): ('x.dat', raw)}

    run_async(run())


@profile
@given(st.integers(2, 80), st.integers(1, 20), ids)
def test_concurrent_sessions(run_async, count, limit, channel):
    async def run():
        rules = Rest(limits=Limits(global_limit=count))
        rules.limits.bind(Bucket('hash', limit, 2), ('GET', '/channels/.*'))
        rules.mount(Echo(), ('GET', '/channels/.*'))

        async def fetch(i):
            session = FakeSession(rules, headers=AUTH, now=lambda: NOW)
            async with session.request('GET', f'/channels/{channel}/{i}') as response:
                return response.status

        statuses = await asyncio.gather(*(fetch(i) for i in range(count)))
        assert statuses.count(200) == min(count, limit)
        assert statuses.count(429) == max(count - limit, 0)
        rules.assert_clean()

    run_async(run())


@profile
@given(content, ids, st.binary(), st.booleans())
def test_webhook_client(run_async, text, thread, raw, network):
    async def run():
        rules = Rest()
        rules.threads[str(thread)] = dict(parent_id='2', archived=True)
        rules.webhook()
        async with server(rules):
            session: Any = aiohttp.ClientSession(headers=UA) if network else FakeSession(rules, headers=UA)
            async with session:
                hook = discord.Webhook.partial(1, 'hook', session=session)
                target = discord.Object(id=thread)
                msg = await hook.send(text, wait=True, thread=target, file=discord.File(io.BytesIO(raw), filename='x.dat'))
                assert msg.content == text and msg.channel.id == thread and msg.attachments[0].size == len(raw)
                edit = await hook.edit_message(msg.id, thread=target, content='changed')
                assert edit.content == 'changed'
                await hook.delete_message(msg.id, thread=target)
                assert not rules.messages

    run_async(run())


@profile
@given(content, ids, st.binary())
def test_sync_client(text, thread, raw):
    pytest.importorskip('requests')
    rest = Rest()
    rest.threads[str(thread)] = dict(parent_id='2', archived=True)
    rest.webhook()
    with FakeSyncSession(rest, headers=UA) as session:
        hook = discord.SyncWebhook.partial(1, 'hook', session=session)
        target = discord.Object(id=thread)
        msg = hook.send(text, wait=True, thread=target, file=discord.File(io.BytesIO(raw), filename='x.dat'))
        assert msg.content == text and msg.channel.id == thread and msg.attachments[0].size == len(raw)
        assert hook.edit_message(msg.id, thread=target, content='changed').content == 'changed'
        hook.delete_message(msg.id, thread=target)
        assert not rest.messages


@profile
@given(content, st.integers(1, 20000), st.booleans())
def test_http_client(virtual, text, ms, after):
    started = virtual.time()

    async def run():
        rest = Rest(agent='allow')
        rest.limits.bind(Bucket('h', 1, ms / 1000), ('POST', CHANNEL))
        rest.plans.append(Fault(502, after=after))
        async with FakeSession(rest, now=lambda: NOW + virtual.time()) as session:
            http = client(session)
            result = await http.request(Route('POST', CHANNEL), json={'content': text, 'nonce': 'a', 'enforce_nonce': True})
            assert len(rest.messages) == 1 and result['content'] == text
            assert virtual.time() - started >= 1 and rest.requests[0].status == 502 and rest.requests[-1].status == 200

    virtual.run_until_complete(run())


@profile
@given(st.integers(1, 100000), st.integers(1, 1000))
def test_real_clock(run_async, micros, delay):
    async def run():
        rest = Rest()
        rest.limits.bind(Bucket('clock', 1, micros / 1e6), ('GET', '/gateway'))
        async with FakeSession(rest, headers=UA) as session:
            for i in range(2):
                before = time.time()
                async with session.request('GET', '/gateway') as response:
                    assert before <= rest.requests[-1].at <= time.time()
                    elapsed = Decimal(str(rest.requests[-1].at)) - Decimal(str(rest.requests[0].at))
                    assert response.status == (429 if i and elapsed < Decimal(micros) / 1000000 else 200)
                if i == 0:
                    await asyncio.sleep(delay / 1e6)

    run_async(run())


@profile
@given(st.lists(st.integers(1, 7), min_size=1))
def test_quota_history(operations):
    quota_history(operations)


@st.composite
def webhook_traces(draw):
    # Also sample retries with a live hook, so an early deletion cannot
    # turn every remaining step into an unknown-webhook response.
    action = st.tuples(st.integers(8, 17), st.integers())
    if draw(st.booleans()):
        return draw(st.lists(action, min_size=1))
    prefix = draw(st.lists(st.tuples(st.integers(8, 13), st.integers())))
    retry = [(17, 0), (8, 0), (10, -1)]
    edits = draw(st.lists(st.tuples(st.just(11), st.sampled_from([-1, -2])), min_size=2))
    return prefix + retry + edits + [(10, -1), (10, -2)] + draw(st.lists(action))


@profile
@given(webhook_traces())
def test_webhook_history(operations):
    webhook_history(operations)
