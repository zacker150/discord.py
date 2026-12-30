"""How a client connects, resumes, reconnects and closes, against a fake Discord. Grouped by the bug that a test is for."""

import asyncio

import pytest
import pytest_asyncio

from fake_gateway_server import FakeGateway, ended, settle, until


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    async with FakeGateway.run(monkeypatch) as gateway:
        yield gateway


async def close(client):
    await ended(asyncio.create_task(client.close()), 'close()')


async def closed(client, task):
    await close(client)
    await ended(task, 'start() to return')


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
