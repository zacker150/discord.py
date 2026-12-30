"""How a client connects, resumes, reconnects and closes, against a fake Discord. Grouped by the bug that a test is for."""

import asyncio

import pytest
import pytest_asyncio

from fake_gateway_server import DEFAULT, HEARTBEAT, RECONNECT, RESUME_HOST, FakeGateway, ended, settle, until


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    async with FakeGateway.run(monkeypatch) as gateway:
        yield gateway


async def close(client):
    await ended(asyncio.create_task(client.close()), 'close()')


async def closed(client, task):
    await close(client)
    await ended(task, 'start() to return')


# BareFallbackUrl: the fallback after a 5xx doesn't ask for the version, encoding and compression that the client decodes


@pytest.mark.asyncio
async def test_fallback_after_a_5xx_asks_for_the_same_format(gateway):
    client = gateway.client()
    task, first = await gateway.connected(client)

    gateway.hosts[RESUME_HOST] = 503
    await first.send(RECONNECT)

    second = await gateway.connection(2, login=True)
    assert second.path == DEFAULT
    assert first.query.keys() == {'v', 'encoding', 'compress'}
    assert second.query == first.query
    await closed(client, task)


# CloseCodeLost: Discord receives 4000 instead of 1000, so the session stays alive and the bot can look online


@pytest.mark.asyncio
async def test_close_ends_the_session_at_discord(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    await settle()

    await closed(client, task)
    await until(lambda: not connection.open, 'the connection to close')
    assert connection.close_code == 1000
    assert not gateway.sessions[0].alive


# HeartbeatReplyQueued: the client waits for the limit on sending before it answers a heartbeat request, and reads nothing


@pytest.mark.asyncio
async def test_heartbeat_request_is_answered_while_ratelimited(gateway):
    client = gateway.client()
    task, connection = await gateway.connected(client)
    while not client.is_ws_ratelimited():
        await client.change_presence()

    before = connection.heartbeats
    await connection.send(HEARTBEAT)
    await until(lambda: connection.heartbeats > before, 'the heartbeat')
    await closed(client, task)
