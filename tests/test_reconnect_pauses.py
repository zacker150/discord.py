"""How long a client and a voice client wait before they connect again, against the fakes of Discord."""

import asyncio
import time
import types

import pytest
import pytest_asyncio

from discord import backoff, gateway, voice_state
from discord.backoff import ExponentialBackoff
from discord.gateway import DiscordWebSocket

from fakes.clock import settle, skip
from fakes.gateway import Plan
from real_client import (
    DEFAULT,
    HEARTBEAT,
    IDENTIFY,
    INVALID_SESSION,
    RECONNECT,
    RESUME,
    RESUME_HOST,
    Client,
    ShardedClient,
    World,
    ended,
    until,
)

DAY = 24 * 60 * 60
LOGINS_PER_DAY = 1000


class Pauses(list):
    """The longest that each pause could have been. The client doesn't really wait."""

    delay = ExponentialBackoff.delay

    def record(self, backoff):
        Pauses.delay(backoff)
        self.append(backoff._base * 2**backoff._exp)
        return 0.0


def later(seconds):
    """The module time, but its monotonic clock is ahead by seconds()."""
    clock = types.SimpleNamespace(**vars(time))
    clock.monotonic = lambda: time.monotonic() + seconds()
    return clock


@pytest_asyncio.fixture
async def world(monkeypatch):
    world = World()
    world.pauses = Pauses()
    world.delay = 0.0  # what each pause takes
    world.error = None  # what the next read raises

    def delay(backoff):
        world.server.history.append('pause')
        return world.pauses.record(backoff) + world.delay

    def short_pause(shortest, longest):
        assert 0 < shortest < longest <= 5
        world.server.history.append('short pause')
        return world.delay

    monkeypatch.setattr(ExponentialBackoff, 'delay', delay)
    monkeypatch.setattr('random.uniform', short_pause)
    # The client sees how long a connection holds. No timer runs out because of that
    monkeypatch.setattr(gateway, 'time', later(lambda: world.held))

    poll = DiscordWebSocket.poll_event

    async def poll_event(ws):
        await poll(ws)
        if world.error is not None:
            error, world.error = world.error, None
            await ws.close()
            raise error

    monkeypatch.setattr(DiscordWebSocket, 'poll_event', poll_event)
    async with world.running(monkeypatch):
        yield world


async def connected(world, client):
    """Start a client and wait until it is ready. Returns the task of start()."""
    task = world.start(client)
    await world.ready(client, task)
    return task


async def closed(client, task):
    await ended(client.loop.create_task(client.close()), 'close()')
    await ended(task, 'start() to return')


@pytest_asyncio.fixture(params=[Client, ShardedClient], ids=['client', 'shard'])
async def bot(world, request):
    """A client that is connected, and works."""
    client = world.client(request.param, shards=1)
    task = await connected(world, client)
    world.hold(1000)
    yield client
    await closed(client, task)


async def logged_in(world, number):
    """Wait until the client has logged in on the connection with this number, and uses it."""
    wire = await world.wire(number)
    await until(lambda: wire.conn.session is not None, 'the answer to the login')
    # The client has to read it, too
    await wire.seen()
    await settle()
    return wire


async def reconnects(world, lose, *, uptime=0.0):
    """The connection is lost after so many seconds. Returns the next one, once the client is logged in there."""
    wire = world.wires[-1]
    world.hold(uptime)
    count = len(world.wires)
    await lose(world, wire)
    return await logged_in(world, count + 1)


async def asked_to_reconnect(world, wire):
    await world.signal(wire, RECONNECT)


async def closed_by_discord(world, wire):
    wire.conn.close(4000)
    await wire.flush()


async def closed_for_a_while(world, wire):
    # The first attempt is refused before it gets to the gateway. After a 5xx the client would try elsewhere at once
    world.server.plans.appendleft(Plan(refuse=429))
    await closed_by_discord(world, wire)


async def network_lost(world, wire):
    await wire.abort()


RESET = ConnectionResetError(10054, 'Connection reset by peer')


async def network_reset(world, wire, error=RESET):
    world.error = error
    await world.signal(wire, HEARTBEAT)  # Something to read


async def network_failed(world, wire):
    await network_reset(world, wire, ConnectionAbortedError(10053, 'Software caused connection abort'))


async def session_ended(world, wire):
    await world.signal(wire, INVALID_SESSION, False)


@pytest.mark.asyncio
async def test_pauses_start_over_after_each_connection_that_held(world, bot):
    for _ in range(6):
        await reconnects(world, closed_for_a_while, uptime=100)
    assert world.pauses == [2] * 6


@pytest.mark.asyncio
async def test_pauses_start_over_after_a_long_outage(world, bot):
    world.server.plans.extend(Plan(refuse=429) for _ in range(4))
    await reconnects(world, closed_for_a_while)
    outage = list(world.pauses)
    assert outage == sorted(outage) and outage[-1] >= 32

    # The first one is too short for what was before it
    del world.pauses[:]
    await reconnects(world, closed_for_a_while, uptime=20)
    assert world.pauses == [outage[-1] * 2]
    await reconnects(world, closed_for_a_while, uptime=1000)
    assert world.pauses[1:] == [2]


@pytest.mark.asyncio
async def test_a_day_of_short_outages(world):
    """The connection is lost every 15 seconds, and each time the first attempt fails and the second one resumes."""
    client = world.client()
    task = await connected(world, client)
    world.hold(100)
    for _ in range(12):
        connection = await reconnects(world, closed_for_a_while, uptime=15)
        assert world.login(connection) == RESUME
    assert world.pauses == [2] * 12
    await closed(client, task)


@pytest.mark.parametrize('lose', [asked_to_reconnect, closed_by_discord, network_lost, network_reset])
@pytest.mark.asyncio
async def test_resumed_and_dropped_in_a_loop(world, bot, lose):
    await reconnects(world, lose)
    world.server.history.clear()
    for _ in range(5):
        connection = await reconnects(world, lose)
        assert world.login(connection) == RESUME
    # The first connection that didn't hold is replaced at once
    assert world.paths == [RESUME_HOST] + ['pause', RESUME_HOST] * 4
    assert world.pauses == [2, 4, 8, 16]

    # One that holds ends that, and what comes next is again replaced at once
    del world.pauses[:]
    await reconnects(world, lose, uptime=100)
    await reconnects(world, lose)
    assert world.pauses == []
    await reconnects(world, lose)
    assert world.pauses == [2]


@pytest.mark.asyncio
async def test_connections_that_end_with_an_error(world, bot):
    """Each needs a pause, also the first. They count like all others."""
    for _ in range(3):
        await reconnects(world, network_failed)
    assert world.pauses == [2, 4, 8]
    await reconnects(world, network_failed, uptime=100)
    assert world.pauses == [2, 4, 8, 2]


@pytest.mark.parametrize('lose', [asked_to_reconnect, network_reset])
@pytest.mark.asyncio
async def test_the_next_attempt_waits_for_the_pause(world, bot, lose):
    await reconnects(world, lose)
    await reconnects(world, lose)
    count = len(world.wires)
    world.delay = 100.0  # Discord keeps the session for longer than that
    await lose(world, world.wires[-1])
    await until(lambda: 'pause' in world.paths, 'a pause')
    await asyncio.sleep(0.1)
    assert len(world.wires) == count
    skip(100)
    await logged_in(world, count + 1)


@pytest_asyncio.fixture
async def clock(world, monkeypatch):
    """The pauses take their time, as the client sees it: on average half as long as they can be."""
    ages = later(lambda: world.held)
    monkeypatch.setattr(backoff, 'time', ages)

    def delay(self):
        world.server.history.append('pause')
        world.pauses.record(self)
        world.hold(world.pauses[-1] / 2)
        return 0.0

    monkeypatch.setattr(ExponentialBackoff, 'delay', delay)
    return ages.monotonic


@pytest.mark.parametrize('uptime', [0, 20, 80])
@pytest.mark.asyncio
async def test_a_day_of_sessions_that_end(world, bot, clock, uptime):
    midnight = clock()
    logins = 0
    while clock() < midnight + DAY:
        connection = await reconnects(world, session_ended, uptime=uptime)
        assert world.login(connection) == IDENTIFY
        logins += 1
        assert logins < LOGINS_PER_DAY


@pytest.mark.asyncio
async def test_a_day_of_refused_logins(world, bot, clock):
    """Discord answers each IDENTIFY with INVALID_SESSION."""
    world.server.hosts[DEFAULT] = Plan(login=INVALID_SESSION)
    midnight = clock()
    await session_ended(world, world.wires[-1])
    while clock() <= midnight + DAY:
        # Each login has to come in time. How long they take together depends on the machine
        count = len(world.wires)
        await until(lambda: len(world.wires) > count, 'the next login')
        assert len(world.wires) < LOGINS_PER_DAY
    # The login on the last one may still be on its way
    assert {world.login(wire) for wire in world.wires[:-1]} == {IDENTIFY}
    world.server.hosts.clear()
    await until(lambda: not world.wires[-1].closed and world.wires[-1].conn.session, 'a login that works')
    await logged_in(world, len(world.wires))


@pytest.mark.asyncio
async def test_a_refused_login_waits(world, bot):
    world.server.plans.extend(Plan(login=INVALID_SESSION) for _ in range(4))
    world.server.history.clear()
    await session_ended(world, world.wires[-1])
    await until(lambda: len(world.gateway.sessions) == 2, 'a login that works')
    await logged_in(world, 6)
    assert world.paths == [DEFAULT] + ['pause', DEFAULT] * 4
    assert world.pauses == [2, 4, 8, 16]


@pytest.mark.asyncio
async def test_a_refused_resume_waits_for_a_moment(world, bot):
    world.wires[-1].conn.session.alive = False
    world.server.history.clear()
    await asked_to_reconnect(world, world.wires[-1])
    await until(lambda: len(world.gateway.sessions) == 2, 'a new session')
    await logged_in(world, 3)
    assert world.login(world.wires[-2]) == RESUME
    assert world.paths == [RESUME_HOST, 'short pause', DEFAULT]


@pytest.mark.parametrize(
    'answer', [dict(first=4000), dict(first=4009), dict(login=4000)], ids=['4000', '4009', '4000 to a login']
)
@pytest.mark.asyncio
async def test_attempts_that_are_closed_wait(world, bot, answer, request):
    world.server.plans.extend(Plan(**answer) for _ in range(3))
    world.server.history.clear()
    await asked_to_reconnect(world, world.wires[-1])
    await logged_in(world, 5)
    # 4009 ends the session, so the next attempt is a login
    refused = '4009' in request.node.name
    assert [step for step in world.paths if 'pause' in step] == ['short pause' if refused else 'pause', 'pause', 'pause']
    assert world.pauses == [2, 4, 8][: 3 - refused]


@pytest.mark.asyncio
async def test_an_attempt_that_the_network_resets_waits(world, bot):
    world.server.history.clear()
    world.error = RESET  # The client notices after HELLO
    await asked_to_reconnect(world, world.wires[-1])
    await logged_in(world, 3)
    assert world.paths[0] == RESUME_HOST and world.paths[1] == 'pause'
    assert world.pauses == [2]


@pytest.mark.parametrize('failure', ['closed', 'reset'])
@pytest.mark.asyncio
async def test_a_shard_that_waits_does_not_hold_up_the_others(world, failure):
    client = world.client(ShardedClient, shards=2)
    task = await connected(world, client)
    first, second = world.wires
    world.hold(1000)
    world.delay = 1000.0
    if failure == 'closed':
        world.server.plans.append(Plan(first=4000))
    else:
        world.error = RESET
    await asked_to_reconnect(world, first)
    await until(lambda: 'pause' in world.paths, 'the pause of the first shard')
    await asked_to_reconnect(world, second)
    connection = await logged_in(world, 4)
    assert connection.conn.data(RESUME)[0]['session_id'] == second.conn.session.id
    await closed(client, task)


@pytest.mark.asyncio
async def test_a_login_needs_longer_than_a_resume(world, bot):
    await reconnects(world, session_ended)
    await reconnects(world, session_ended, uptime=80)
    assert world.pauses == []
    await reconnects(world, session_ended, uptime=80)
    connection = await reconnects(world, asked_to_reconnect, uptime=80)
    assert world.pauses == [2, 4]

    # This one has worked: it was a RESUME, and longer than the pauses before it
    assert world.login(connection) == RESUME
    await reconnects(world, asked_to_reconnect, uptime=80)
    await reconnects(world, session_ended)
    assert world.pauses == [2, 4]
    await reconnects(world, session_ended, uptime=80)
    assert world.pauses == [2, 4, 2]
    # So has a login that took its share of the day
    await reconnects(world, session_ended, uptime=90)
    await reconnects(world, session_ended)
    assert world.pauses == [2, 4, 2]


@pytest.mark.asyncio
async def test_no_connection_needs_longer_than_a_login(world):
    """After a long outage the pauses are longer than that."""
    client = world.client()
    task = await connected(world, client)
    world.hold(1000)
    world.server.plans.extend(Plan(refuse=429) for _ in range(8))
    connection = await reconnects(world, closed_for_a_while)
    assert world.login(connection) == RESUME and world.pauses[-1] == 512
    del world.pauses[:]
    await reconnects(world, closed_for_a_while, uptime=90)
    assert world.pauses == [2]
    await closed(client, task)


@pytest.mark.asyncio
async def test_closing_does_not_wait_for_the_pause(world):
    client = world.client()
    task = await connected(world, client)
    await reconnects(world, asked_to_reconnect)
    world.delay = 1000.0
    await asked_to_reconnect(world, world.wires[-1])
    await until(lambda: 'pause' in world.paths, 'a pause')
    await closed(client, task)


@pytest.mark.asyncio
async def test_voice_pauses_start_over_after_a_connection_that_held(monkeypatch):
    pytest.importorskip('nacl')
    pytest.importorskip('davey')
    from fakes.voice import Call

    pauses, held = Pauses(), 0.0
    monkeypatch.setattr(voice_state, 'time', later(lambda: held))
    async with Call(memory=True) as call:
        call._logged_in = True  # Like a gateway connection after READY
        await call.join()
        monkeypatch.setattr(ExponentialBackoff, 'delay', lambda backoff: pauses.record(backoff))

        async def lost(uptime):
            nonlocal held
            held += uptime
            links = len(call.links)
            call.link.end(1006)
            await until(lambda: len(call.links) > links and call.bot.is_connected(), 'the next connection')

        for _ in range(4):
            await lost(0)
        assert pauses == [pauses[0], pauses[0] * 2, pauses[0] * 4, pauses[0] * 8]

        del pauses[:]
        await lost(10)
        assert pauses == [32]
        await lost(60)
        await lost(60)
        assert pauses == [32, 2, 2]
