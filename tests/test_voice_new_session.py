"""What happens to a voice call when the gateway session is replaced.

Real clients talk to the fakes of the gateway and of the voice servers, over real sockets and UDP. As Discord does, the
gateway takes the bot out of voice when its session ends: the voice websocket is closed with 4014, and the new session
begins without a voice state and without an event about that.
"""

import asyncio
import contextlib
import threading
import time

import pytest
import pytest_asyncio

import discord
from discord.errors import ClientException
from fakes import clock, payloads
from fakes.clock import settle
from fakes.gateway import Plan
from real_client import (
    DEFAULT,
    INVALID_SESSION,
    LIMIT,
    RECONNECT,
    RESUME,
    RESUME_HOST,
    VOICE_STATE,
    Client,
    ShardedClient,
    World,
    ended,
    until,
)

pytest.importorskip('nacl')
pytest.importorskip('davey')

from fakes.voice import BOT, READY, SERVER, STATE, Placement, VoiceServer  # noqa: E402 # It needs nacl

GUILD, OTHER = 1 << 22, 2 << 22  # With two shards, the first is on shard 1 and the second on shard 0
A, B = 10, 11  # Channels. Those of OTHER have 100 added


class Place(Placement):
    """The bot's place in the voice channels of a guild. Discord can leave out its answers."""

    def __init__(self, world, guild_id):
        super().__init__(guild=guild_id)
        self.world = world

    def update(self, data, **options):
        events = super().update(data, **{'full': not self.world.answers, **options})
        return events if self.world.confirms or data['channel_id'] is not None else []


class Gate:
    """Something in the library that takes until open() is called."""

    def __init__(self):
        self._entered, self._open = asyncio.Event(), asyncio.Event()

    async def __call__(self):
        self._entered.set()
        await self._open.wait()

    async def reached(self):
        await until(self._entered.is_set, 'the client to get to the gate')

    def open(self):
        self._open.set()


class VoiceWorld(World):
    """Discord's guilds and voice, for one bot."""

    def __init__(self):
        super().__init__(bot_id=BOT, voice=())
        self.voices = {}  # guild ID -> its voice server
        self.answers = True  # to joins
        self.confirms = True  # that the bot left
        self.zombies = False  # Discord hasn't noticed yet that the old session is over, so it keeps its place in voice
        self.delay = 0.0  # what a backoff waits
        self.closes = asyncio.Event()  # lets stubborn() end
        self.pause = Gate()  # of Paused
        self.plan = Plan()  # of each attempt to connect to the gateway
        self.server.hosts = {DEFAULT: self.plan, RESUME_HOST: self.plan}

    @contextlib.asynccontextmanager
    async def running(self, monkeypatch):
        async with contextlib.AsyncExitStack() as self._voice_servers:
            async with super().running(monkeypatch):
                yield self

    async def add(self, guild_id, channels):
        """The bot is in this guild, which has these voice channels. This has to be before client()."""
        me = payloads.member(BOT, user=payloads.user(BOT, bot=True))
        voice = [payloads.channel(id, type=2, bitrate=64000, user_limit=0) for id in channels]
        self.gateway.guilds[str(guild_id)] = payloads.guild(guild_id, channels=voice, members=[me])
        place = self.gateway.places[str(guild_id)] = Place(self, guild_id)
        self.voices[guild_id] = await self._voice_servers.enter_async_context(VoiceServer(place=place))

    def _runners(self):
        return [*super()._runners(), *(voice.runner for voice in self.voices.values())]

    async def _clean_up(self):
        self.answers = self.confirms = True
        self.closes.set()
        self.pause.open()
        for voice in self.voices.values():
            for gate in voice.gates.values():
                gate.set()
        await self.log_in()
        return await super()._clean_up()

    # The gateway

    @property
    def creates(self):
        """Whether GUILD_CREATE follows READY."""
        return not self.plan.manual_guilds

    @creates.setter
    def creates(self, value):
        self.plan.manual_guilds = not value

    def hold_logins(self):
        """Discord takes its time to answer a login."""
        self.plan.hold = {'READY', 'GUILD_CREATE'}

    async def log_in(self):
        """It answers now."""
        self.plan.hold.clear()
        for wire in self.wires:
            while wire.held and not wire.closed:
                await wire.release()

    def session(self, guild_id=GUILD):
        """The newest one that the guild belongs to."""
        return [session for session in self.gateway.sessions.values() if session.owns(guild_id)][-1]

    def connection(self, guild_id=GUILD):
        conn = self.session(guild_id).connection
        return next((wire for wire in self.wires if wire.conn is conn), None)

    async def send(self, *events):
        for event in events:
            self.server.dispatch(*event)
        await self.server.flush()

    async def create(self, guild_id):
        self.gateway.available(self.gateway.guilds[str(guild_id)])
        await self.server.flush()

    async def remove(self, guild_id):
        """Somebody kicks the bot from the guild."""
        self.hang_up(guild_id)
        self.gateway.delete(guild_id, outage=False)
        await self.server.flush()

    async def end_session(self, guild_id=GUILD):
        await self.signal(self.connection(guild_id), INVALID_SESSION, False)

    async def new_session(self, guild_id=GUILD):
        """The session ends. Returns once the client has got READY for the next one."""
        old = self.session(guild_id)
        if self.zombies:
            # The client lost its connection and can't resume
            self.server.plans.append(Plan(login=INVALID_SESSION))
            await self.connection(guild_id).abort()
        else:
            await self.end_session(guild_id)
        await until(lambda: self.session(guild_id) is not old and self.connection(guild_id), 'a new session')
        await self.connection(guild_id).seen()

    # Voice

    @property
    def ops(self):
        """(guild ID, channel ID, self_mute, self_deaf) that the library sent."""
        return [
            (int(op['guild_id']), op['channel_id'] and int(op['channel_id']), op['self_mute'], op['self_deaf'])
            for conn in self.gateway.connections
            for op in conn.data(VOICE_STATE)
        ]

    @property
    def places(self):
        """Where the bot is in voice: guild ID -> place."""
        return {int(id): place for id, place in self.gateway.places.items() if place.channel is not None}

    @property
    def links(self):
        """The websockets to the voice servers."""
        return [link for voice in self.voices.values() for link in voice.links]

    def place(self, guild_id=GUILD):
        return self.gateway.places[str(guild_id)]

    def hang_up(self, guild_id):
        """Discord takes the bot out of voice, and doesn't say so on the gateway."""
        self.place(guild_id).drop()

    async def kick(self, guild_id):
        await self.send(*self.place(guild_id).join(None))

    async def move(self, guild_id, channel_id, **options):
        await self.send(*self.place(guild_id).join(channel_id, full=False, **options))

    async def hung_up(self, guild_id=GUILD):
        """Wait until the library has seen the end of its websocket to the voice server."""
        await until(lambda: not self.voices[guild_id].runner.server.connections, 'the end of the voice websocket')
        await settle()

    async def in_handshake(self, *, sending=False):
        """Call hold_handshakes() before the join. Returns once the library waits for the voice server."""
        await until(lambda: self.voices[GUILD].asked.is_set() if sending else self.place().link, 'the handshake')

    def hold_handshakes(self, *, sending=False):
        """The voice server doesn't answer the login, or not on UDP. After the second, the library sends something."""
        self.voices[GUILD].gates['udp' if sending else READY].clear()

    def finish_handshakes(self):
        voice = self.voices[GUILD]
        voice.gates[READY].set()
        voice.gates['udp'].set()
        while voice.delayed:
            voice.answer()

    async def break_voice(self, voice):
        """The network to the voice server fails. The library isn't reading, so it can't know yet."""
        transport = voice._connection.ws.ws._writer.transport
        for connection in self.voices[GUILD].runner.server.connections:
            connection.transport.abort()
        await until(transport.is_closing, 'the client to lose its connection')

    # What the tests do and ask

    def client(self, cls=Client, *, intents=discord.Intents(guilds=True, voice_states=True), **options):
        return super().client(cls, intents=intents, voice=list(self.voices.values()), **options)

    async def joined(self, client, guild_id=GUILD, **options):
        """Start a client and join a channel. Returns the voice client."""
        await self.started(client)
        return await self.join(client, guild_id, **options)

    async def started(self, client):
        self.starting = self.start(client)
        await self.ready(client, self.starting)
        await until(lambda: all(guild.channels for guild in client.guilds), 'the guilds')

    async def join(self, client, guild_id=GUILD, **options):
        channel = client.get_guild(guild_id).voice_channels[0]
        # Not wait_for(), because the tests move its clock
        return await ended(asyncio.create_task(channel.connect(**options)), 'connect()')

    def serves(self, voice, guild_id=GUILD):
        """Discord and the library agree that the bot is in voice, in the session that Discord has now."""
        place = self.places.get(guild_id)
        if place is None or place.link is None or not voice.is_connected():
            return False
        alive = place.guild in self.session(guild_id).voice and not voice._connection.ws.ws.closed
        return alive and voice._connection.token == place.token and str(voice.channel.id) == place.channel

    async def back(self, voice, guild_id=GUILD):
        await until(lambda: self.serves(voice, guild_id), f'the call to come back, the library sent {self.ops}')

    async def leaves(self, voice, guild_id=GUILD):
        """Discord confirms a leave, and disconnect() waits for that."""
        self.confirms = False
        disconnecting = asyncio.create_task(voice.disconnect())
        await until(lambda: guild_id not in self.places, 'the leave')
        await settle()
        assert not disconnecting.done()
        await self.send((STATE, self.place(guild_id).state))
        await ended(disconnecting, 'disconnect()')
        self.confirms = True

    def is_over(self, voice):
        """Nothing of it is left. The fixture looks for tasks and threads that are."""
        state = voice._connection
        socket_closed = not state.socket or state.socket.fileno() == -1
        return voice not in voice.client.voice_clients and socket_closed and self.places == {} and voice._runner_ended()


class VoiceClient(discord.VoiceClient):
    def _runner_ended(self):
        tasks = (self._connection._runner, self._connection._connector)
        return all(task is None or task.done() for task in tasks)


@pytest_asyncio.fixture
async def world(monkeypatch):
    world = VoiceWorld()
    monkeypatch.setattr('discord.backoff.ExponentialBackoff.delay', lambda _: world.delay)
    monkeypatch.setattr('random.uniform', lambda shortest, longest: world.delay)  # After a refusal to resume
    async with world.running(monkeypatch):
        await world.add(GUILD, [A, B])
        yield world


class Player(threading.Thread):
    """Does what AudioPlayer does when it notices that the client isn't connected."""

    def __init__(self, voice):
        super().__init__()
        self.voice = voice
        self.goes_on = None
        self.start()

    def run(self):
        end = time.monotonic() + LIMIT
        while self.voice.is_connected() and time.monotonic() < end:
            time.sleep(0.0005)
        self.goes_on = self.voice.wait_until_connected(LIMIT)


CLIENTS = pytest.mark.parametrize('cls, shards', [(Client, None), (ShardedClient, 1)], ids=['client', 'sharded'])


# The call comes back


@CLIENTS
@pytest.mark.asyncio
async def test_a_call_comes_back_in_a_new_session(world, cls, shards):
    client = world.client(cls, shards=shards)
    voice = await world.joined(client, cls=VoiceClient)
    old = voice.guild

    await world.new_session()
    await world.back(voice)

    guild = client.get_guild(GUILD)
    assert guild is not old
    assert client.voice_clients == [voice] and guild.voice_client is voice
    assert voice.channel is guild.get_channel(A)

    # It hears of everything again
    await world.move(GUILD, B)
    await world.back(voice)
    assert voice.channel is guild.get_channel(B)
    await ended(asyncio.create_task(voice.disconnect()), 'disconnect()')
    assert world.is_over(voice)


@pytest.mark.asyncio
async def test_a_call_comes_back_again_and_again(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    # The first new session ends before its GUILD_CREATE, the second one during the handshake, and the third one stays
    world.creates = False
    await world.new_session()
    world.creates = True
    world.hold_handshakes()
    await world.new_session()
    await world.in_handshake()
    await world.new_session()
    world.finish_handshakes()
    await world.back(voice)
    assert client.voice_clients == [voice] and [op[1] for op in world.ops] == [A, A, A]
    # The voice client logs that it tries again
    world.errors[:] = [error for error in world.errors if 'Retrying in' not in error]


MUTED = pytest.mark.parametrize('mute, deaf', [(True, False), (False, True)], ids=['muted', 'deafened'])


async def mutes(world, voice, mute, deaf):
    """The bot mutes or deafens itself during the call."""
    await voice.guild.change_voice_state(channel=voice.channel, self_mute=mute, self_deaf=deaf)
    await until(lambda: (world.place().state['self_mute'], world.place().state['self_deaf']) == (mute, deaf), 'the change')
    await world.connection().seen()


@MUTED
@pytest.mark.asyncio
async def test_a_call_comes_back_muted_as_it_was(world, mute, deaf):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    await mutes(world, voice, mute, deaf)
    for _ in range(2):
        await world.new_session()
        await world.back(voice)
        assert world.ops[-1] == (GUILD, A, mute, deaf)


@pytest.mark.asyncio
async def test_closing_the_client_ends_a_call_from_before_the_session(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    await world.new_session()
    assert client.voice_clients == [voice]
    await ended(asyncio.create_task(client.close()), 'close()')
    await until(lambda: world.is_over(voice), 'the call to end')


@pytest.mark.parametrize('away', ['gateway', 'login', 'guild'])
@pytest.mark.asyncio
async def test_a_call_waits_for_the_gateway_and_its_guild(world, away, caplog):
    """However long they are away. The voice client gives up on a new server much sooner."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    if away == 'guild':
        world.creates = False
        await world.new_session()
    elif away == 'login':
        world.hold_logins()
        await world.end_session()
        await world.wire(2)
    else:
        world.plan.refuse = 503
        world.delay = 0.01
        await world.end_session()
    await until(lambda: not world.places, 'Discord to end the call')
    await world.hung_up()

    for _ in range(4):
        clock.skip(5)
        await asyncio.sleep(0.03)
    assert client.voice_clients == [voice]

    if away == 'guild':
        await world.create(GUILD)
    elif away == 'login':
        await world.log_in()
    else:
        world.plan.refuse = None
    await world.back(voice)
    assert 'Could not join voice' not in caplog.text


@pytest.mark.parametrize('away', ['login', 'guild', 'nothing'])
@pytest.mark.asyncio
async def test_a_reconnecting_call_joins_only_once(world, away):
    """A join before Discord has sent the guild would be answered, too, and the two answers get in each other's way."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    if away == 'login':
        world.hold_logins()
    elif away == 'guild':
        world.creates = False
    world.delay = 0.5  # The gateway goes away before that is over
    world.links[0].end(4006)  # The voice client reconnects by itself after that
    await world.end_session()
    await world.wire(2)
    for _ in range(4):
        clock.skip(1)
        await asyncio.sleep(0.03)
    if away != 'nothing':
        assert [op[1] for op in world.ops if op[1]] == [A]
    world.creates = True
    if away == 'login':
        await world.log_in()
    elif away == 'guild':
        await world.create(GUILD)
    await world.back(voice)
    assert [op[1] for op in world.ops if op[1]] == [A, A]
    assert len(world.errors) == 1 and 'Disconnected from voice... Reconnecting.' in world.errors[0]
    world.errors.clear()


@pytest.mark.asyncio
async def test_a_call_that_comes_back_when_the_next_session_begins_joins_only_once(world):
    client = world.client()
    voice = await in_between(world, client, 'before joining again')
    world.answers = True
    world.hold_logins()
    await world.end_session()
    await world.wire(3)
    world.closes.set()
    await asyncio.sleep(0.05)
    assert [op[1] for op in world.ops] == [A]
    await world.log_in()
    await world.back(voice)
    assert [op[1] for op in world.ops] == [A, A]


@pytest.mark.asyncio
async def test_a_call_comes_back_without_the_guilds_intent(world):
    """Discord doesn't send the guilds then, so there is nothing to wait for."""
    world.creates = False
    client = world.client(intents=discord.Intents(voice_states=True))
    await world.ready(client, world.start(client))
    # As fetch_channel() makes it
    data = {'id': str(A), 'type': 2, 'name': 'A', 'position': 0, 'bitrate': 64000, 'user_limit': 0}
    channel = discord.VoiceChannel(state=client._connection, guild=client.get_guild(GUILD), data=data)
    voice = await asyncio.wait_for(channel.connect(cls=VoiceClient), LIMIT)
    await world.new_session()
    await world.back(voice)
    assert voice.channel is channel  # Discord hasn't sent anything better.


@pytest.mark.asyncio
async def test_a_voice_server_that_never_comes_still_ends_the_call(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    await world.new_session()
    await world.back(voice)
    world.links[-1].end(4014)
    await world.hung_up()
    clock.skip(5)
    await until(lambda: world.is_over(voice), 'the call to end')


@pytest.mark.asyncio
async def test_a_late_leave_of_the_old_session_is_not_a_kick(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.answers = False
    await world.new_session()
    await until(lambda: len(world.ops) == 2, 'the next join')
    await world.send((STATE, {**world.place().state, 'channel_id': None}))
    await world.move(GUILD, A, session=world.session(GUILD).id)
    await world.back(voice)


@pytest.mark.asyncio
async def test_a_resumed_session_leaves_the_call_alone(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    await world.new_session()
    await world.back(voice)
    ops = list(world.ops)
    await world.signal(world.connection(), RECONNECT)
    third = await world.wire(3)
    assert world.login(third) == RESUME
    await until(lambda: world.connection() is third, 'the session to go on')
    await third.seen()
    await settle()
    assert world.serves(voice) and world.ops == ops and len(world.links) == 2


@pytest.mark.asyncio
async def test_a_call_in_a_session_that_discord_still_has_moves_to_the_new_one(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.zombies = True
    await world.new_session()
    await world.back(voice)
    assert [op[1] for op in world.ops] == [A, A]  # The join is enough. Discord would ignore a leave.


@pytest.mark.asyncio
async def test_a_player_goes_on_in_the_new_session(world):
    """It gives up if it is woken before the voice client is back."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    player = Player(voice)
    world.answers = False
    await world.new_session()
    await until(lambda: len(world.ops) == 2, 'the next join')
    await asyncio.sleep(0.05)
    assert player.goes_on is None
    await world.move(GUILD, A, session=world.session(GUILD).id)
    await until(lambda: player.goes_on is not None, 'the player')
    assert player.goes_on


class Tone(discord.AudioSource):
    """Audio without an end."""

    frames = 0

    def is_opus(self):
        return True

    def read(self):
        self.frames += 1
        return b'\xf8\xff\xfe'


class Impatient(VoiceClient):
    timeout = 0.2  # type: ignore # Of the player. Connecting has the timeout that connect() got


@pytest.mark.parametrize('soon', [True, False])
@pytest.mark.asyncio
async def test_a_player_goes_on_if_the_call_is_back_within_its_timeout(world, soon):
    """With the real player, whose thread waits in real time."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient if soon else Impatient, timeout=LIMIT)
    assert voice.timeout == (LIMIT if soon else 0.2)
    sound, results = Tone(), []
    voice.play(sound, after=results.append)
    await until(lambda: sound.frames > 2, 'the player')
    world.creates = False
    await world.new_session()
    if soon:
        await asyncio.sleep(0.05)
        assert voice.is_playing() and voice.timeout == LIMIT
    else:
        await until(lambda: results, 'the player to give up')
    await world.create(GUILD)
    await world.back(voice)
    if soon:
        frames = sound.frames
        await until(lambda: sound.frames > frames + 2, 'the player to go on')
        voice.stop()
        await until(lambda: results, 'the end of the player')
    assert results == [None] and not voice.is_playing()


@pytest.mark.asyncio
async def test_a_call_tries_again_if_the_first_join_fails(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.answers = False
    await world.new_session()
    for tries in (2, 3):
        await until(lambda: len([op for op in world.ops if op[1] == A]) == tries, 'the next join')
        await settle()
        clock.skip(30)
    world.answers = True
    await world.back(voice)
    assert client.voice_clients == [voice]


@CLIENTS
@pytest.mark.asyncio
async def test_many_calls_come_back_despite_the_send_limit(world, cls, shards, monkeypatch):
    """A join that waits for the limit would time out, and trying again would use up the limit once more."""
    guilds = [GUILD, *(guild << 22 for guild in range(2, 11))]
    for guild in guilds[1:]:
        await world.add(guild, [A + (guild >> 22) * 100])
    client = world.client(cls, shards=shards)
    await world.started(client)
    voices = [await world.join(client, guild, cls=VoiceClient, timeout=10) for guild in guilds]
    joins = len(world.ops)
    monkeypatch.setattr('discord.gateway.GatewayRatelimiter.__init__.__defaults__', (4, 11.0))
    await world.new_session()
    limiter = client._get_websocket(GUILD)._rate_limiter

    def back():
        return sum(map(world.serves, voices, guilds))

    while True:
        await until(lambda: limiter.is_ratelimited() or back() == len(guilds), 'the client to send what it may')
        await world.connection().seen()  # So that the joins have arrived, too
        await until(lambda: back() == len(world.ops) - joins, 'the calls to come back')
        if back() == len(guilds):
            break
        # The time of the limit passes, and with it the timeout. skip() only moves the clock of the event loop
        limiter.sent.clear()
        clock.skip(11)
    assert sorted(op[0] for op in world.ops[joins:]) == guilds and all(op[1] for op in world.ops)
    limiter.max = 110  # So that the end of the test takes no time


def a_minute_passes(limiter):
    limiter.sent.clear()  # skip() only moves the clock of the event loop
    clock.skip(limiter.per)


async def held_up(world, client, guild_id=GUILD, per=60.0):
    """A new session, in which the client has sent as much as it may in this minute. Returns its limiter."""
    world.creates = False
    await world.new_session(guild_id)
    limiter = client._get_websocket(guild_id)._rate_limiter
    limiter.sent.extend([time.monotonic()] * limiter.max)
    limiter.per = per
    world.creates = True
    await world.create(guild_id)
    await until(lambda: client.get_guild(guild_id).channels, 'the guild')
    await settle()
    return limiter


@pytest.mark.asyncio
async def test_a_call_waits_for_the_send_limit_of_its_shard(world):
    await world.add(OTHER, [A + 100])
    client = world.client(ShardedClient, shards=2)
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    other = await world.join(client, OTHER, cls=VoiceClient, timeout=5)
    limiter = await held_up(world, client, per=25.0)  # After 30 seconds of silence, the other call would reconnect.
    joins = len(world.ops)
    clock.skip(20)
    await settle()
    assert len(world.ops) == joins and client.voice_clients == [voice, other]

    await world.new_session(OTHER)
    await world.back(other, OTHER)
    assert GUILD not in [op[0] for op in world.ops[joins:]]
    limiter.sent.clear()
    clock.skip(5)
    await world.back(voice)


@pytest.mark.parametrize('zombies', [False, True])
@pytest.mark.parametrize('ending', ['disconnect', 'close'])
@pytest.mark.asyncio
async def test_a_call_that_waits_for_the_send_limit_can_end_at_once(world, ending, zombies):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.zombies = zombies
    limiter = await held_up(world, client)
    await ended(asyncio.create_task(getattr(voice if ending == 'disconnect' else client, ending)()), f'{ending}()')
    assert limiter.is_ratelimited() and voice not in client.voice_clients and voice._runner_ended()
    assert [op[1] for op in world.ops] == [A]
    limiter.sent.clear()


@pytest.mark.asyncio
async def test_a_first_join_that_waits_for_the_send_limit_times_out(world):
    client = world.client()
    await world.started(client)
    world.answers = False
    joining = asyncio.create_task(world.join(client, cls=VoiceClient, timeout=5))
    await until(lambda: world.ops, 'the join')
    limiter = await held_up(world, client)
    assert not joining.done()
    clock.skip(5)
    with pytest.raises(asyncio.TimeoutError):
        await ended(joining, 'connect()')
    assert limiter.is_ratelimited() and client.voice_clients == []
    limiter.sent.clear()


async def left(world, client):
    """The voice connection fails. The leave is the last that the client may send in this minute. Returns the limiter."""
    limiter = client._get_websocket(GUILD)._rate_limiter
    limiter.sent.clear()
    limiter.sent.extend([time.monotonic()] * (limiter.max - 1))
    limiter.per = 25.0  # A gateway connection that is silent for a minute is replaced.
    before = len(world.ops)
    world.links[-1].end(4006)
    await until(lambda: len(world.ops) > before, 'the leave')
    await settle()
    assert limiter.is_ratelimited() and [op[1] for op in world.ops[before:]] == [None]
    assert len(world.errors) == 1 and 'Disconnected from voice... Reconnecting.' in world.errors[0]
    world.errors.clear()
    return limiter


@pytest.mark.asyncio
async def test_a_reconnecting_call_waits_for_the_send_limit_outside_of_its_timeout(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    limiter = await left(world, client)
    for _ in range(3):
        clock.skip(5)
        await asyncio.sleep(0.03)
    assert client.voice_clients == [voice] and len(world.ops) == 2
    a_minute_passes(limiter)
    await world.back(voice)
    assert [op[1] for op in world.ops] == [A, None, A]  # After a timeout, it would leave once more.


@MUTED
@pytest.mark.asyncio
async def test_a_reconnecting_call_that_waits_for_the_send_limit_stays_deafened(world, mute, deaf):
    """By the time it may join, Discord has confirmed the leave, and the guild no longer knows how the bot was."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    await mutes(world, voice, mute, deaf)
    limiter = await left(world, client)
    await world.connection().seen()
    assert voice.guild.me.voice is None
    a_minute_passes(limiter)
    await world.back(voice)
    assert world.ops[-1] == (GUILD, A, mute, deaf)


@MUTED
@pytest.mark.asyncio
async def test_a_reconnecting_call_that_tries_again_stays_deafened(world, mute, deaf):
    """Discord doesn't answer the first two joins."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    await mutes(world, voice, mute, deaf)
    joins = len(world.ops)
    world.answers = False
    world.links[-1].end(4006)
    for tries in (1, 2):
        await until(lambda: len([op for op in world.ops[joins:] if op[1] == A]) == tries, 'the next join')
        await settle()
        clock.skip(30)
    world.answers = True
    await world.back(voice)
    assert [op for op in world.ops[joins:] if op[1] == A] == [(GUILD, A, mute, deaf)] * 3
    world.errors.clear()


@pytest.mark.asyncio
async def test_a_new_session_while_a_reconnecting_call_waits_for_the_send_limit(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    await left(world, client)
    await world.new_session()  # Its connection has a limit of its own.
    await world.back(voice)
    assert [op[1] for op in world.ops] == [A, None, A]


@pytest.mark.asyncio
async def test_a_resumed_session_while_a_reconnecting_call_waits_for_the_send_limit(world):
    """The new connection has a limit of its own, so the call goes on at once."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    limiter = await left(world, client)
    session = world.session()
    await world.connection().abort()
    await world.back(voice)
    assert [op[1] for op in world.ops] == [A, None, A] and world.session() is session
    assert client.ws._rate_limiter is not limiter


@pytest.mark.asyncio
async def test_a_reconnecting_call_whose_leave_could_not_be_sent_leaves_again(world):
    """The gateway connection breaks, too, and the session goes on. Another join alone would bring no voice server."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    ws = client.ws

    async def broken(*args):
        world.plan.refuse = 503
        await world.connection(GUILD).abort()
        while ws.open:
            await asyncio.sleep(0)
        raise ConnectionResetError('Cannot write to closing transport')

    ws.voice_state = broken
    world.delay = 0.05
    world.links[-1].end(4006)
    await until(lambda: world.plan.refuse, 'the leave')
    await asyncio.sleep(0.2)
    world.plan.refuse = None
    await world.back(voice)
    assert client.ws is not ws and [op[1] for op in world.ops] == [A, None, A]
    world.errors.clear()


@pytest.mark.parametrize('ending', ['disconnect', 'close'])
@pytest.mark.asyncio
async def test_a_reconnecting_call_that_waits_for_the_send_limit_can_end(world, ending):
    """It stops at once, and joins no more. It asks to leave first, and that has to wait for the limit as well."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, timeout=5)
    limiter = await left(world, client)
    call = asyncio.create_task(getattr(voice if ending == 'disconnect' else client, ending)())
    await settle()
    assert voice._runner_ended() and not call.done() and len(world.ops) == 2
    a_minute_passes(limiter)
    await until(lambda: len(world.ops) == 3, 'the second leave')
    await settle()
    clock.skip(5)  # Discord doesn't answer that one.
    await ended(call, f'{ending}()')
    assert client.voice_clients == [] and [op[1] for op in world.ops] == [A, None, None]


# The call ends


@CLIENTS
@pytest.mark.asyncio
async def test_a_call_without_reconnect_ends(world, cls, shards):
    client = world.client(cls, shards=shards)
    voice = await world.joined(client, cls=VoiceClient, reconnect=False)
    await world.new_session()
    await until(lambda: world.is_over(voice), 'the call to end')
    assert client.get_guild(GUILD).voice_client is None
    assert [op[1] for op in world.ops[1:]] in ([None], [])
    again = await world.join(client, cls=VoiceClient)
    assert world.serves(again)


@pytest.mark.asyncio
async def test_only_a_call_with_reconnect_waits_for_the_gateway(world):
    await world.add(OTHER, [A + 100])
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, reconnect=False, timeout=5)
    other = await world.join(client, OTHER, cls=VoiceClient, timeout=5)
    world.hold_logins()
    await world.end_session()
    await world.wire(2)
    await until(lambda: not world.places, 'Discord to end the call')
    await world.hung_up()
    clock.skip(5)
    await until(lambda: world.is_over(voice), 'the call to end')
    assert client.voice_clients == [other]
    await world.log_in()
    await world.back(other, OTHER)


@pytest.mark.parametrize('when', ['while logged out', 'before its GUILD_CREATE', 'while joining again', 'in a call'])
@pytest.mark.asyncio
async def test_a_call_ends_if_the_bot_was_removed(world, when):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    if when == 'while logged out':
        del world.gateway.guilds[str(GUILD)]
        await world.new_session()
    else:
        world.answers = False
        world.creates = when != 'before its GUILD_CREATE'
        if when != 'in a call':
            await world.new_session()
        if when == 'while joining again':
            await until(lambda: len(world.ops) >= 2, 'the next join')
        await world.remove(GUILD)
    await until(lambda: world.is_over(voice), 'the call to end')
    assert list(client.guilds) == []


@pytest.mark.asyncio
async def test_a_call_ends_if_its_channel_is_gone(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    channels = world.gateway.guilds[str(GUILD)]['channels']
    channels[:] = [channel for channel in channels if channel['id'] != str(A)]
    await world.new_session()
    await until(lambda: world.is_over(voice), 'the call to end')


# Shards


@pytest.mark.asyncio
async def test_a_new_session_of_another_shard_leaves_the_call_alone(world):
    await world.add(OTHER, [A + 100])
    client = world.client(ShardedClient, shards=2)
    voice = await world.joined(client, cls=VoiceClient)
    other = await world.join(client, OTHER, cls=VoiceClient)
    socket = voice._connection.ws

    await world.new_session(OTHER)
    await world.back(other, OTHER)

    assert voice._connection.ws is socket and world.serves(voice)
    assert len([op for op in world.ops if op[0] == GUILD]) == 1
    assert set(client.voice_clients) == {voice, other}
    await world.leaves(voice)


# disconnect() and connect() at that moment

MOMENTS = pytest.mark.parametrize('moment', ['before the guild', 'before joining again', 'while joining again'])


async def stubborn(world):
    """What the voice client was doing, if ending it takes a while. For example, it is closing a websocket."""
    try:
        await asyncio.sleep(LIMIT)
    finally:
        await world.closes.wait()


async def in_between(world, client, moment, **options):
    """A call whose session was just replaced, at some point on its way back."""
    voice = await world.joined(client, cls=VoiceClient, **options)
    world.answers = False
    world.creates = moment != 'before the guild'
    if moment == 'before joining again':
        voice._connection._runner.cancel()
        runner = voice._connection._runner = asyncio.create_task(stubborn(world))
    await world.new_session()
    if moment == 'before joining again':
        await until(lambda: voice._connection._runner is not runner, 'the voice client to hear of the new session')
    elif moment == 'while joining again':
        await until(lambda: len(world.ops) >= 2, 'the next join')
        await settle()
    return voice


@MOMENTS
@pytest.mark.parametrize('force', [False, True])
@pytest.mark.asyncio
async def test_disconnecting_on_the_way_back(world, moment, force):
    client = world.client()
    voice = await in_between(world, client, moment)
    assert client.voice_clients == [voice]
    disconnecting = asyncio.create_task(voice.disconnect(force=force))
    if moment == 'while joining again':
        await settle()
        clock.skip(30)  # Discord ignored the join, and doesn't confirm the leave
    await ended(disconnecting, 'disconnect()')
    if moment == 'before the guild':
        await world.create(GUILD)
        await until(lambda: client.get_guild(GUILD).channels, 'the guild')
    world.closes.set()
    await until(lambda: world.is_over(voice), 'the call to end')

    world.answers = True
    again = await world.join(client, cls=VoiceClient)
    await settle()
    assert world.serves(again) and client.voice_clients == [again]


@pytest.mark.asyncio
async def test_closing_does_not_wait_for_the_guild(world):
    client = world.client()
    voice = await in_between(world, client, 'before the guild')
    await ended(asyncio.create_task(client.close()), 'close()')
    assert world.is_over(voice)


@pytest.mark.parametrize('guild', ['follows', 'is away'])
@pytest.mark.asyncio
async def test_a_session_that_ends_while_disconnecting(world, guild, caplog):
    """Discord doesn't confirm the leave any more."""
    caplog.set_level('INFO', logger='discord.voice_state')
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.confirms, world.creates = False, guild == 'follows'
    disconnecting = asyncio.create_task(voice.disconnect())
    await until(lambda: not world.places, 'the leave')
    await settle()
    assert not disconnecting.done()
    await world.new_session()
    await until(lambda: guild == 'is away' or client.get_guild(GUILD).channels, 'the guild')
    await ended(disconnecting, 'disconnect()')
    await settle()
    assert world.is_over(voice) and [op[1] for op in world.ops] == [A, None]
    assert 'joining voice again' not in caplog.text


@pytest.mark.asyncio
async def test_removing_the_bot_while_disconnecting(world):
    """Discord doesn't confirm the leave any more."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.confirms = False
    disconnecting = asyncio.create_task(voice.disconnect())
    await until(lambda: not world.places, 'the leave')
    await settle()
    assert not disconnecting.done()
    await world.remove(GUILD)
    await ended(disconnecting, 'disconnect()')
    assert world.is_over(voice)


@pytest.mark.parametrize('kicked', [False, True])
@pytest.mark.asyncio
async def test_disconnecting_an_old_client_leaves_the_next_call_alone(world, kicked):
    client = world.client()
    old = await world.joined(client, cls=VoiceClient)
    if kicked:
        await world.kick(GUILD)
        await until(lambda: client.voice_clients == [], 'the call to end')
    else:
        await ended(asyncio.create_task(old.disconnect()), 'disconnect()')
    new = await world.join(client, cls=VoiceClient)
    ops = list(world.ops)
    await ended(asyncio.create_task(old.disconnect()), 'disconnect()')
    await world.connection().seen()
    await settle()
    assert world.ops == ops and world.serves(new)
    await ended(asyncio.create_task(new.disconnect()), 'disconnect()')


@MOMENTS
@pytest.mark.asyncio
async def test_connecting_on_the_way_back(world, moment):
    client = world.client()
    voice = await in_between(world, client, moment)
    with pytest.raises(ClientException, match='Already connected'):
        await voice.channel.connect(cls=VoiceClient)
    world.answers = True
    world.closes.set()
    if moment == 'before the guild':
        await world.create(GUILD)
    elif moment == 'while joining again':
        clock.skip(30)
    await world.back(voice)


@pytest.mark.parametrize('zombies', [False, True])
@pytest.mark.asyncio
async def test_a_new_client_in_the_new_session_is_left_alone(world, zombies):
    """The old one was disconnected, and the next one connects before the guild is there."""
    world.zombies = zombies
    client = world.client()
    voice = await in_between(world, client, 'before the guild')
    assert client.voice_clients == [voice]
    world.confirms = False
    await ended(asyncio.create_task(voice.disconnect(force=True)), 'disconnect()')
    count = len(world.ops)
    joining = asyncio.create_task(voice.channel.connect(cls=VoiceClient))
    await until(lambda: len(world.ops) > count, 'the join')
    if zombies:
        # Discord confirms the leave only now
        await world.send((STATE, world.place().state))
        await world.connection().seen()
    await world.move(GUILD, A, session=world.session(GUILD).id)
    again = await ended(joining, 'connect()')
    ops = list(world.ops)
    await world.create(GUILD)
    await until(lambda: client.get_guild(GUILD).channels, 'the guild')
    await settle()
    assert again._connection.ws.ws.closed is False and world.ops == ops


# The session is replaced during the first connect()


@pytest.mark.parametrize('answered', ['nothing', 'the state', 'the server'])
@pytest.mark.asyncio
async def test_a_first_join_goes_on_in_the_new_session(world, answered):
    client = world.client()
    await world.started(client)
    world.answers = False
    joining = asyncio.create_task(world.join(client, cls=VoiceClient, self_deaf=True))
    await until(lambda: world.ops, 'the join')
    if answered != 'nothing':
        events = dict(world.place().join(A, self_deaf=True, full=False))
        name = STATE if answered == 'the state' else SERVER
        await world.send((name, events[name]))
        await world.connection().seen()
    if answered == 'the server':
        await until(lambda: client.voice_clients[0]._connection.socket, 'the UDP socket')
    socket = client.voice_clients[0]._connection.socket
    world.answers = True
    await world.new_session()
    voice = await ended(joining, 'connect()')
    assert world.serves(voice) and len(world.links) == 1
    assert not socket or socket.fileno() == -1
    assert world.ops == [(GUILD, A, False, True)] * 2

    await world.leaves(voice)


@pytest.mark.parametrize('zombies', [False, True])
@pytest.mark.asyncio
async def test_a_handshake_starts_over_in_the_new_session(world, zombies):
    client = world.client()
    await world.started(client)
    world.zombies = zombies
    world.hold_handshakes()
    joining = asyncio.create_task(world.join(client, cls=VoiceClient))
    await world.in_handshake()
    await world.new_session()
    await until(lambda: world.links[0].ended.is_set(), 'the old websocket to close')
    world.finish_handshakes()
    voice = await ended(joining, 'connect()')
    await world.back(voice)
    assert [op[1] for op in world.ops] == [A, A]


class Paused(Client):
    """Waits before the login of a new session, as every client does. There it takes 5 seconds."""

    async def before_identify_hook(self, shard_id, *, initial=False):
        await super().before_identify_hook(shard_id, initial=initial)
        if not initial:
            await self.world.pause()


@pytest.mark.parametrize('session, failure', [('new', 'taken out'), ('new', 'sending'), ('resumed', 'closed')])
@pytest.mark.asyncio
async def test_a_first_join_waits_for_the_gateway(world, session, failure):
    """The voice client loses its websocket while the gateway is still away."""
    client = world.client(Paused)
    await world.started(client)
    sending = failure == 'sending'
    world.hold_handshakes(sending=sending)
    joining = asyncio.create_task(world.join(client, cls=VoiceClient))
    await world.in_handshake(sending=sending)
    if session == 'new':
        await world.end_session()
        await world.pause.reached()
    else:
        world.plan.refuse = 503
        world.delay = 0.01
        await world.connection().abort()
        await until(lambda: len(world.paths) > 1, 'the client to notice')
        world.links[0].end(4015)
    await until(lambda: world.links[0].ended.is_set(), 'the old websocket to close')
    if sending:
        await world.break_voice(client.voice_clients[0])
    world.finish_handshakes()
    if failure != 'taken out':  # After that, it waits for news without saying so
        await until(lambda: any('Retrying in' in error for error in world.errors), 'the voice client to notice')
    for _ in range(3):
        clock.skip(1)
        await asyncio.sleep(0.02)
    assert not joining.done() and len(world.ops) == 1

    world.pause.open()
    world.plan.refuse = None
    voice = await ended(joining, 'connect()')
    await world.back(voice)
    # In a session that goes on, the bot is still in voice, and has to leave first
    assert [op[1] for op in world.ops] == ([A, A] if session == 'new' else [A, None, A])
    if failure != 'taken out':
        assert len(world.errors) == 1 and ('ConnectionResetError' in world.errors[0]) is sending
        world.errors.clear()


@pytest.mark.parametrize('ending', ['disconnect', 'close', 'timeout'])
@pytest.mark.asyncio
async def test_a_first_join_that_waits_for_the_gateway_can_end(world, ending):
    client = world.client(Paused)
    await world.started(client)
    world.hold_handshakes()
    joining = asyncio.create_task(world.join(client, cls=VoiceClient, timeout=5))
    await world.in_handshake()
    voice = client.voice_clients[0]
    await world.end_session()
    await world.pause.reached()
    await world.hung_up()
    world.finish_handshakes()
    clock.skip(1)
    await asyncio.sleep(0.02)
    if ending == 'timeout':
        clock.skip(5)
    elif ending == 'close':
        await ended(asyncio.create_task(client.close()), 'close()')
    else:
        await ended(asyncio.create_task(voice.disconnect(force=True)), 'disconnect()')
    with pytest.raises(asyncio.TimeoutError if ending == 'timeout' else ClientException):
        await ended(joining, 'connect()')
    world.pause.open()
    await until(lambda: world.is_over(voice), 'the call to end')
    await settle()
    assert len(world.ops) == 1
    world.errors.clear()


@pytest.mark.asyncio
async def test_a_first_join_without_reconnect_fails_at_once(world):
    client = world.client()
    await world.started(client)
    world.answers = False
    joining = asyncio.create_task(world.join(client, cls=VoiceClient, reconnect=False))
    await until(lambda: world.ops, 'the join')
    voice = client.voice_clients[0]
    began = time.monotonic()
    await world.new_session()
    with pytest.raises(ClientException, match='Disconnected from voice'):
        await ended(joining, 'connect()')
    assert time.monotonic() - began < 5
    await until(lambda: world.is_over(voice), 'the call to end')
    assert all('Error connecting to voice' in error for error in world.errors)
    world.errors.clear()


# Other voice protocols


class Protocol(discord.VoiceProtocol):
    """For example a client of an external player such as Lavalink."""

    def __init__(self, client, channel):
        super().__init__(client, channel)
        self.states = []
        self.disconnects = 0

    async def on_voice_state_update(self, data):
        self.states.append(data)

    async def on_voice_server_update(self, data):
        pass

    async def connect(self, *, timeout, reconnect, self_deaf=False, self_mute=False):
        await self.channel.guild.change_voice_state(channel=self.channel, self_deaf=self_deaf)
        await until(lambda: self.states, 'the voice state')

    async def disconnect(self, *, force):
        self.disconnects += 1
        self.cleanup()


class Leaver(Protocol):
    async def on_voice_state_update(self, data):
        await super().on_voice_state_update(data)
        if data['channel_id'] is None:
            await self.disconnect(force=True)


class OwnConnection(discord.VoiceClient):
    """Subclasses VoiceClient without its connection, as older examples for Lavalink did."""

    on_voice_server_update = Protocol.on_voice_server_update
    on_voice_state_update = Protocol.on_voice_state_update
    connect = Protocol.connect
    disconnect = Protocol.disconnect

    def __init__(self, client, channel):
        self.client, self.channel = client, channel
        self.states, self.disconnects = [], 0


class OtherConnection(OwnConnection):
    """The same, and its own connection has the name that ours has."""

    def __init__(self, client, channel):
        super().__init__(client, channel)
        self._connection = object()


@pytest.mark.parametrize('base', [Protocol, OwnConnection])
@pytest.mark.asyncio
async def test_a_protocol_without_a_channel_attribute_can_connect(world, base):
    class NoChannel(base):
        def __init__(self, client, channel):
            self.client, self.target, self.states = client, channel, []

        async def connect(self, **options):
            await self.target.guild.change_voice_state(channel=self.target, self_deaf=True)
            await until(lambda: self.states, 'the voice state')

        async def disconnect(self, *, force):
            self.cleanup()

    client = world.client()
    voice = await world.joined(client, cls=NoChannel)
    assert client.voice_clients == [voice] and world.ops == [(GUILD, A, False, True)]


@pytest.mark.parametrize('protocol', [Protocol, OwnConnection, OtherConnection])
@CLIENTS
@pytest.mark.asyncio
async def test_another_protocol_hears_that_the_bot_left(world, cls, shards, protocol):
    client = world.client(cls, shards=shards)
    voice = await world.joined(client, cls=protocol, self_deaf=True)
    joined = voice.states[0]
    await world.new_session()
    await until(lambda: len(voice.states) == 2, 'the news')
    left = {**joined, 'channel_id': None}
    del left['request_to_speak_timestamp']
    assert voice.states[1] == left

    # It decides what to do. Until then it stays, and gets the events of the new session
    assert client.voice_clients == [voice] and voice.disconnects == 0
    await world.move(GUILD, B)
    await until(lambda: len(voice.states) == 3, 'an event of the new session')
    await ended(asyncio.create_task(client.close()), 'close()')
    assert voice.disconnects == 1


@pytest.mark.parametrize('removed', [False, True])
@pytest.mark.asyncio
async def test_a_protocol_that_leaves_makes_room(world, removed):
    client = world.client()
    voice = await world.joined(client, cls=Leaver)
    if removed:
        del world.gateway.guilds[str(GUILD)]
    await world.new_session()
    await until(lambda: not client.voice_clients, 'the protocol to leave')
    assert voice.disconnects == 1


@pytest.mark.asyncio
async def test_a_protocol_that_left_before_its_guild_came_hears_nothing(world):
    await world.add(OTHER, [A + 100])
    client = world.client()
    voice = await world.joined(client, cls=Protocol)
    other = await world.join(client, OTHER, cls=Protocol)
    world.creates = False
    await world.new_session()
    await voice.disconnect(force=True)
    await world.create(GUILD)
    await world.create(OTHER)
    await until(lambda: len(other.states) == 2, 'the news')
    assert len(voice.states) == 1 and client.voice_clients == [other]


@pytest.mark.asyncio
async def test_a_protocol_that_is_still_in_voice_hears_nothing(world):
    client = world.client()
    voice = await world.joined(client, cls=Protocol)
    world.zombies = True
    await world.new_session()
    await until(lambda: client.get_guild(GUILD).channels, 'the guild')
    await settle()
    assert len(voice.states) == 1 and client.voice_clients == [voice]


# clear()


@pytest.mark.asyncio
async def test_clearing_a_running_client_keeps_its_calls(world):
    """clear() doesn't close anything, so close() still has to find them."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    client.clear()
    assert client.voice_clients == [voice]
    closing = asyncio.create_task(client.close())
    await until(lambda: not world.places, 'the bot to leave')
    await ended(closing, 'close()')
    assert world.is_over(voice)


@pytest.mark.asyncio
async def test_reopening_forgets_a_call_that_could_not_end(world):
    class Stubborn(Protocol):
        async def disconnect(self, *, force):
            raise RuntimeError('no')

    client = world.client()
    voice = await world.joined(client, cls=Stubborn)
    await world.new_session()
    assert client.voice_clients == [voice]
    await ended(asyncio.create_task(client.close()), 'close()')
    client.clear()
    assert client.voice_clients == []


# A call that starts while the client closes


class Unloaded(discord.app_commands.Translator):
    """Its unload() is the part of close() that comes after the voice clients."""

    def __init__(self, gate):
        self.gate = gate

    async def unload(self):
        await self.gate()

    async def translate(self, string, locale, context):
        return None


@pytest.mark.parametrize('when', ['closing', 'closed'])
@CLIENTS
@pytest.mark.asyncio
async def test_no_call_starts_once_the_client_closes(world, cls, shards, when):
    """close() would not end it, and clear() forgets it. Its thread stayed, and it left voice in the next opening."""
    client, gate, made = world.client(cls, shards=shards), Gate(), []

    class Recorded(VoiceClient):
        def __init__(self, *args):
            super().__init__(*args)
            made.append(self)

    await world.started(client)
    channel = client.get_channel(A)
    await discord.app_commands.CommandTree(client).set_translator(Unloaded(gate))
    closing = asyncio.create_task(client.close())
    await gate.reached()
    if when == 'closed':
        gate.open()
        await ended(closing, 'close()')
    assert client.is_closed() and closing.done() == (when == 'closed')

    with pytest.raises(ClientException, match='closing or closed'):
        await ended(asyncio.create_task(channel.connect(cls=Recorded, timeout=LIMIT)), 'connect()')
    assert made == [] and client.voice_clients == []  # Making one starts its thread
    gate.open()
    await ended(closing, 'close()')
    await ended(world.starting, 'start()')
    assert world.ops == []

    client.clear()
    world.hold(6)  # Discord allows one login in 5 seconds
    voice = await world.joined(client, cls=VoiceClient)
    await world.back(voice)
    assert world.ops == [(GUILD, A, False, False)]


@pytest.mark.parametrize('event', ['move', 'move by a moderator', 'kick', 'disconnect', 'lost connection'])
@pytest.mark.asyncio
async def test_a_call_goes_on_after_clearing_a_running_client(world, event):
    """The guild isn't in the cache any more. Discord's events still have its ID, and that's what the call goes by."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    other = voice.guild.get_channel(B)
    client.clear()
    assert client.get_guild(GUILD) is None

    if event == 'move':
        await ended(asyncio.create_task(voice.move_to(other)), 'the move')
    elif event == 'move by a moderator':
        await world.move(GUILD, B)
        await until(lambda: voice.channel.id == B, 'the move')
    elif event == 'kick':
        await world.kick(GUILD)
    elif event == 'disconnect':
        await world.leaves(voice)
    else:
        world.links[-1].end(4006)
        await until(lambda: len(world.links) == 2, 'another connection')
        world.errors.clear()

    if event in ('kick', 'disconnect'):
        await until(lambda: world.is_over(voice), 'the call to end')
    else:
        await world.back(voice)
        await world.leaves(voice)


@pytest.mark.parametrize('again', ['after a new session', 'after a lost connection'])
@MUTED
@pytest.mark.asyncio
async def test_a_call_stays_muted_after_clearing_a_running_client(world, mute, deaf, again):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    client.clear()
    await mutes(world, voice, mute, deaf)
    await settle()
    if again == 'after a new session':
        await world.new_session()
    else:
        world.links[-1].end(4006)
        await until(lambda: len(world.links) == 2, 'another connection')
        world.errors.clear()
    await world.back(voice)
    assert world.ops[-1] == (GUILD, A, mute, deaf)
    await world.leaves(voice)


# A mute just before the call starts over


@pytest.mark.parametrize('again', ['after a new session', 'after a lost connection'])
@pytest.mark.parametrize('when', ['before the handler has run', 'before the handler of an older event has ended'])
@pytest.mark.asyncio
async def test_a_call_stays_muted_if_its_handler_is_slow(world, when, again):
    """A subclass can take its time. The last event from Discord counts, and not the last that the handler gets to."""
    gate, paused = Gate(), []

    class Slow(VoiceClient):
        async def on_voice_state_update(self, data):
            if paused:
                paused.clear()
                await gate()
            await super().on_voice_state_update(data)

    client = world.client()
    voice = await world.joined(client, cls=Slow)
    paused.append(True)
    if when == 'before the handler of an older event has ended':
        await mutes(world, voice, False, True)
        await gate.reached()
        await mutes(world, voice, True, False)
        await settle()
        gate.open()
        await settle()
    else:
        await mutes(world, voice, True, False)
        await gate.reached()
    if again == 'after a new session':
        await world.new_session()
    else:
        world.links[-1].end(4006)
        await until(lambda: len(world.links) == 2, 'another connection')
        world.errors.clear()
    await world.back(voice)
    gate.open()
    await settle()
    assert world.ops[-1] == (GUILD, A, True, False)
    await world.leaves(voice)


@pytest.mark.asyncio
async def test_a_call_stays_muted_if_it_joins_right_after_the_event(world, monkeypatch):
    """The event is read after the turn of the join has come, and before the join goes out."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.plan.hold.add(STATE)
    await voice.guild.change_voice_state(channel=voice.channel, self_mute=True)
    await until(lambda: world.connection().held, 'the confirmation')
    wire, state = world.connection(), client._connection
    reserve, turns = client.ws.reserve_send, []

    def read():
        world.plan.hold.clear()
        muted, *left = [event['d'] for event in wire.held]
        wire.held.clear()
        state.parse_voice_state_update(muted)
        for event in left:
            assert event['channel_id'] is None
            asyncio.get_running_loop().call_soon(state.parse_voice_state_update, event)

    async def reserve_send():
        turns.append(await reserve())
        if len(turns) == 2:  # The first is for the leave
            soon = asyncio.get_running_loop().call_soon
            soon(soon, read)
        return turns[-1]

    monkeypatch.setattr(client.ws, 'reserve_send', reserve_send)
    world.links[-1].end(4006)
    await until(lambda: len(world.links) == 2, 'another connection')
    world.errors.clear()
    await world.back(voice)
    assert len(turns) == 2 and world.ops[-1] == (GUILD, A, True, False)
    await world.leaves(voice)


@pytest.mark.parametrize('again', ['after a new session', 'after a lost connection'])
@MUTED
@pytest.mark.asyncio
async def test_a_call_stays_muted_if_only_the_guild_says_so(world, mute, deaf, again):
    """After an outage, GUILD_CREATE can have a change that came without an event."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    guild = world.gateway.guilds[str(GUILD)]
    world.gateway.delete(GUILD, outage=True)
    await world.connection().seen()
    assert voice.guild.unavailable
    world.plan.lose.add(STATE)
    await mutes(world, voice, mute, deaf)
    world.plan.lose.clear()
    world.gateway.available(guild)
    await world.connection().seen()
    assert not voice.guild.unavailable and world.serves(voice)
    if again == 'after a new session':
        await world.new_session()
    else:
        world.links[-1].end(4006)
        await until(lambda: len(world.links) == 2, 'another connection')
        world.errors.clear()
    await world.back(voice)
    assert world.ops[-1] == (GUILD, A, mute, deaf)
    await world.leaves(voice)


@pytest.mark.parametrize('source', ['GUILD_CREATE', 'an event'])
@pytest.mark.parametrize('fetched', [False, True], ids=['cached channel', 'fetched channel'])
@pytest.mark.asyncio
async def test_an_old_session_does_not_unmute_a_new_call(world, source, fetched):
    """Discord still has the bot in voice in the old session, where it isn't muted."""
    client = world.client()
    await world.started(client)
    guild = client.get_guild(GUILD)
    await guild.change_voice_state(channel=guild.get_channel(A))
    await until(lambda: GUILD in world.places, 'the old call')
    await world.connection().seen()
    world.zombies = True
    if source == 'an event':
        await world.new_session()
    world.answers = False
    channel = client.get_channel(B)
    if fetched:
        data = {'id': str(B), 'type': 2, 'name': 'B', 'position': 0, 'bitrate': 64000, 'user_limit': 0}
        of = discord.Guild(state=client._connection, data={'id': str(GUILD), 'name': 'guild'})
        channel = discord.VoiceChannel(state=client._connection, guild=of, data=data)
    joining = asyncio.create_task(channel.connect(cls=VoiceClient, self_mute=True, self_deaf=True))
    await until(lambda: len(world.ops) == 2, 'the join')
    assert world.place().session != world.session().id or source == 'GUILD_CREATE'
    if source == 'an event':
        await world.move(GUILD, A)
        await world.connection().seen()
        await settle()
        world.zombies = False
        world.hang_up(GUILD)
    world.answers = True
    await world.new_session()
    voice = await ended(joining, 'connect()')
    await world.back(voice)
    assert world.ops[1:] == [(GUILD, B, True, True)] * 2
    await world.leaves(voice)


# A channel object from before the session


@pytest.mark.parametrize('again', ['after a new session', 'after a lost connection'])
@pytest.mark.parametrize('joins', ['before its GUILD_CREATE', 'after its GUILD_CREATE'])
@pytest.mark.parametrize('was', [(False, False), (True, True)], ids=['open', 'muted and deafened'])
@MUTED
@pytest.mark.asyncio
async def test_a_call_in_a_kept_channel_stays_muted(world, mute, deaf, was, joins, again):
    """The channel belongs to the guild object of the old session, and Discord's events change the new one."""
    client = world.client()
    await world.started(client)
    channel = client.get_channel(A)
    world.creates = False
    await world.new_session()
    if joins == 'after its GUILD_CREATE':
        await world.create(GUILD)
        await until(lambda: client.get_guild(GUILD).channels, 'the guild')
    options = dict(zip(('self_mute', 'self_deaf'), was))
    voice = await ended(asyncio.create_task(channel.connect(cls=VoiceClient, **options)), 'connect()')
    if joins == 'before its GUILD_CREATE':
        await world.create(GUILD)
        await until(lambda: client.get_guild(GUILD).channels, 'the guild')
    await mutes(world, voice, mute, deaf)
    await settle()
    assert voice.guild is channel.guild is not client.get_guild(GUILD)

    world.creates = True
    if again == 'after a new session':
        await world.new_session()
    else:
        world.links[-1].end(4006)
        await until(lambda: len(world.links) == 2, 'another connection')
        world.errors.clear()
    await world.back(voice)
    assert world.ops[-1] == (GUILD, A, mute, deaf)
    await world.leaves(voice)


@pytest.mark.parametrize('again', ['after a new session', 'after a lost connection'])
@MUTED
@pytest.mark.asyncio
async def test_a_second_call_in_a_kept_channel_stays_muted(world, mute, deaf, again):
    """The guild object of the old session still has the first call, which wasn't muted."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, reconnect=False)
    channel = voice.channel
    await world.new_session()
    await until(lambda: world.is_over(voice), 'the first call to end')

    join = channel.connect(cls=VoiceClient, self_mute=mute, self_deaf=deaf)
    voice = await ended(asyncio.create_task(join), 'connect()')
    await settle()
    if again == 'after a new session':
        await world.new_session()
    else:
        links = len(world.links)
        world.links[-1].end(4006)
        await until(lambda: len(world.links) == links + 1, 'another connection')
        world.errors.clear()
    await world.back(voice)
    assert world.ops[-1] == (GUILD, A, mute, deaf)
    await world.leaves(voice)


@pytest.mark.parametrize('again', ['after a new session', 'after a lost connection'])
@pytest.mark.parametrize('guild', ['cached', 'fetched'])
@MUTED
@pytest.mark.asyncio
async def test_a_call_in_a_channel_that_is_not_cached_stays_muted(world, mute, deaf, guild, again):
    """fetch_channel() and Guild.fetch_channels() make such a channel, for example if the bot has no guilds intent."""
    world.creates = False
    client = world.client(intents=discord.Intents(voice_states=True))
    await world.ready(client, world.start(client))
    of = client.get_guild(GUILD)
    if guild == 'fetched':
        of = discord.Guild(state=client._connection, data={'id': str(GUILD), 'name': 'guild'})
    data = {'id': str(A), 'type': 2, 'name': 'A', 'position': 0, 'bitrate': 64000, 'user_limit': 0}
    channel = discord.VoiceChannel(state=client._connection, guild=of, data=data)
    voice = await ended(asyncio.create_task(channel.connect(cls=VoiceClient)), 'connect()')
    await mutes(world, voice, mute, deaf)
    await settle()
    if again == 'after a new session':
        await world.new_session()
    else:
        world.links[-1].end(4006)
        await until(lambda: len(world.links) == 2, 'another connection')
        world.errors.clear()
    await world.back(voice)
    assert world.ops[-1] == (GUILD, A, mute, deaf)
    await world.leaves(voice)


@pytest.mark.parametrize('when', ['before its GUILD_CREATE', 'in a call'])
@pytest.mark.asyncio
async def test_a_call_ends_if_the_bot_was_removed_after_clearing_a_running_client(world, when):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    if when == 'before its GUILD_CREATE':
        world.creates = False
        await world.new_session()
    client.clear()
    await world.remove(GUILD)
    await until(lambda: world.is_over(voice), 'the call to end')


@pytest.mark.asyncio
async def test_an_outage_after_clearing_a_running_client_does_not_end_its_call(world):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    client.clear()
    world.gateway.delete(GUILD, outage=True)
    await world.server.flush()
    await world.connection().seen()
    await settle()
    assert client.voice_clients == [voice] and voice.is_connected()


# Between the login and READY


async def logging_in(world):
    """The client has asked for a new session, and Discord takes its time to answer. Until then it ignores what we ask for."""
    world.hold_logins()
    await world.end_session()
    return await world.wire(len(world.wires) + 1)


def sent(wire):
    return [op['channel_id'] and int(op['channel_id']) for op in wire.conn.data(VOICE_STATE)]


@pytest.mark.parametrize('guild', ['with its GUILD_CREATE', 'without the guilds intent'])
@CLIENTS
@pytest.mark.asyncio
async def test_a_call_that_starts_before_ready_joins_after_it(world, cls, shards, guild):
    """Discord ignores the first join. READY starts the client over."""
    intents = discord.Intents(voice_states=True, guilds=guild == 'with its GUILD_CREATE')
    client = world.client(cls, shards=shards, intents=intents)
    world.starting = world.start(client)
    await world.ready(client, world.starting)
    data = {'id': str(A), 'type': 2, 'name': 'A', 'position': 0, 'bitrate': 64000, 'user_limit': 0}
    channel = discord.VoiceChannel(state=client._connection, guild=client.get_guild(GUILD), data=data)
    wire = await logging_in(world)
    joining = asyncio.create_task(channel.connect(cls=VoiceClient, self_deaf=True))
    await until(lambda: sent(wire) == [A], 'the join that is lost')
    await settle()
    assert world.places == {} and not joining.done()
    await world.log_in()
    voice = await ended(joining, 'connect()')
    await world.back(voice)
    assert sent(wire) == [A, A] and world.ops[-1] == (GUILD, A, False, True)
    await world.leaves(voice)


@pytest.mark.asyncio
async def test_a_call_that_moves_before_ready_gets_there_after_it(world):
    """Discord ignores the move. The next join goes to the new channel."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    wire = await logging_in(world)
    moving = asyncio.create_task(voice.move_to(voice.guild.get_channel(B)))
    await until(lambda: sent(wire) == [B], 'the move that is lost')
    await settle()
    assert world.places == {} and not moving.done()
    await world.log_in()
    await ended(moving, 'move_to()')
    await world.back(voice)
    assert sent(wire) == [B, B] and voice.channel.id == B
    await world.leaves(voice)


@pytest.mark.asyncio
async def test_a_call_that_starts_before_resumed(world):
    """After RESUME, Discord takes the join. Its answer comes after RESUMED."""
    client = world.client()
    await world.started(client)
    channel = client.get_channel(A)
    world.plan.hold = {'RESUMED', STATE, SERVER}
    await world.signal(world.connection(), RECONNECT)
    wire = await world.wire(len(world.wires) + 1)
    joining = asyncio.create_task(channel.connect(cls=VoiceClient))
    await until(lambda: sent(wire) == [A], 'the join')
    assert not joining.done()
    await world.log_in()
    await world.back(await ended(joining, 'connect()'))
    assert sent(wire) == [A]


# A move keeps how the bot is muted


FLAGS = pytest.mark.parametrize(
    'mute, deaf',
    [(True, False), (False, True), (True, True), (False, False)],
    ids=['muted', 'deafened', 'muted and deafened', 'open'],
)


def flags(world):
    """How Discord has the bot in voice."""
    place = world.place()
    return int(place.channel), place.state['self_mute'], place.state['self_deaf']


async def moves(voice, channel_id):
    await ended(asyncio.create_task(voice.move_to(voice.guild.get_channel(channel_id))), 'move_to()')


@FLAGS
@pytest.mark.asyncio
async def test_a_move_keeps_the_flags_of_connect(world, mute, deaf):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, self_mute=mute, self_deaf=deaf)
    for channel_id in (B, A):
        await moves(voice, channel_id)
        await world.back(voice)
        assert world.ops[-1] == (GUILD, channel_id, mute, deaf) and flags(world) == (channel_id, mute, deaf)
    await world.leaves(voice)


@pytest.mark.parametrize('was', [(False, False), (True, True)], ids=['from open', 'from muted and deafened'])
@FLAGS
@pytest.mark.asyncio
async def test_a_move_keeps_flags_that_changed_in_the_call(world, mute, deaf, was):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, self_mute=was[0], self_deaf=was[1])
    await mutes(world, voice, mute, deaf)
    await settle()
    await moves(voice, B)
    await world.back(voice)
    assert world.ops[-1] == (GUILD, B, mute, deaf) and flags(world) == (B, mute, deaf)
    await world.leaves(voice)


@pytest.mark.parametrize('mute', [True, False], ids=['mute', 'unmute'])
@pytest.mark.asyncio
async def test_a_move_undoes_a_change_that_discord_has_not_confirmed(world, mute):
    """Discord can also ignore a request, so the client only keeps what it has confirmed. Both agree afterwards."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, self_mute=not mute)
    world.plan.hold = {STATE, SERVER}
    await voice.guild.change_voice_state(channel=voice.channel, self_mute=mute)
    moving = asyncio.create_task(voice.move_to(voice.guild.get_channel(B)))
    await until(lambda: len(world.ops) == 3, 'the move')
    await world.log_in()
    await ended(moving, 'move_to()')
    await world.back(voice)
    assert flags(world) == (B, not mute, False) and voice.guild.me.voice.self_mute is not mute
    await moves(voice, A)
    await world.back(voice)
    assert flags(world) == (A, not mute, False)
    await world.leaves(voice)


@pytest.mark.asyncio
async def test_a_request_that_is_sent_slowly_does_not_undo_a_newer_one(world, monkeypatch):
    """Discord has confirmed both before the first call returns."""
    client, gate = world.client(), Gate()
    voice = await world.joined(client, cls=VoiceClient, self_mute=True)
    send = client.ws.send

    async def slow(data):
        await send(data)
        await gate()

    with monkeypatch.context() as patch:
        patch.setattr(client.ws, 'send', slow)
        unmuting = asyncio.create_task(voice.guild.change_voice_state(channel=voice.channel))
        await gate.reached()
    await until(lambda: not world.place().state['self_mute'], 'the unmute')
    await mutes(world, voice, True, False)
    gate.open()
    await ended(unmuting, 'the first request')
    await moves(voice, B)
    await world.back(voice)
    assert world.ops[-1] == (GUILD, B, True, False) and flags(world) == (B, True, False)
    await world.leaves(voice)


@MUTED
@pytest.mark.asyncio
async def test_a_move_during_a_reconnect_keeps_the_flags(world, mute, deaf):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, self_mute=mute, self_deaf=deaf)
    world.hold_handshakes()
    world.links[-1].end(4006)
    await until(lambda: len(world.links) == 2, 'another connection')
    world.errors.clear()
    await world.in_handshake()
    moving = asyncio.create_task(voice.move_to(voice.guild.get_channel(B)))
    await until(lambda: world.ops[-1][1] == B, 'the move')
    world.finish_handshakes()
    await ended(moving, 'move_to()')
    await world.back(voice)
    assert all(op[2:] == (mute, deaf) for op in world.ops if op[1]) and flags(world) == (B, mute, deaf)
    await world.leaves(voice)


@MUTED
@pytest.mark.asyncio
async def test_a_call_that_somebody_moves_keeps_the_flags(world, mute, deaf):
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, self_mute=mute, self_deaf=deaf)
    await world.move(GUILD, B, self_mute=mute, self_deaf=deaf)
    await until(lambda: voice.channel.id == B, 'the move')
    await world.back(voice)
    links = len(world.links)
    world.links[-1].end(4006)
    await until(lambda: len(world.links) == links + 1, 'another connection')
    world.errors.clear()
    await world.back(voice)
    assert world.ops[-1] == (GUILD, B, mute, deaf)
    await moves(voice, A)
    await world.back(voice)
    assert world.ops[-1] == (GUILD, A, mute, deaf) and flags(world) == (A, mute, deaf)
    await world.leaves(voice)


@MUTED
@pytest.mark.asyncio
async def test_a_mute_during_a_reconnect_that_tries_again_stays(world, mute, deaf):
    """The bot is in voice while it waits for the voice server. If that fails, it joins again."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient)
    world.hold_handshakes()
    world.links[-1].end(4006)
    await until(lambda: len(world.links) == 2, 'another connection')
    await world.in_handshake()
    await mutes(world, voice, mute, deaf)
    await settle()
    world.links[-1].end(4006)
    await until(lambda: world.ops[-1][1] is None, 'the leave')
    world.finish_handshakes()
    await settle()
    clock.skip(1)
    await world.back(voice)
    world.errors.clear()
    assert world.ops[-1] == (GUILD, A, mute, deaf)
    await world.leaves(voice)


@pytest.mark.parametrize('channel_id', [A, B], ids=['the same channel', 'another channel'])
@pytest.mark.asyncio
async def test_a_request_that_discord_ignores_changes_no_flags(world, channel_id):
    """The bot stays where it is, and muted."""
    client = world.client()
    voice = await world.joined(client, cls=VoiceClient, self_mute=True)
    world.answers = False
    await voice.guild.change_voice_state(channel=voice.guild.get_channel(channel_id))
    await world.connection().seen()
    world.answers = True
    assert flags(world) == (A, True, False)
    await moves(voice, B)
    await world.back(voice)
    assert world.ops[-1] == (GUILD, B, True, False)
    await world.leaves(voice)
