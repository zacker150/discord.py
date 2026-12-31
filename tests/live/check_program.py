"""What the program itself promises: no secrets, only its own channels, clean-up, and honest results."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

import pytest

import discord
from discord.backoff import ExponentialBackoff
import assumptions
import http_scenarios
import long_run
import runner
from check_scenarios import KNOWN, arguments, program, quick, run  # noqa: F401 - the second and fourth are fixtures
from events import Watch
from fake_server import BOTS, SERVER, SOMEBODY, STRANGER_SERVER, TOKENS, Bucket, FakeDiscord
from record import CleanStream, Privacy, Trace
from server import Place, Rest

FOLDER = Path(__file__).parent
TOKEN = TOKENS['bot-a']
ID, SIGNATURE = TOKEN.split('.')[0], TOKEN.split('.')[2]
LONG_ID = '123456789012345678'


def written(path):
    return ''.join(file.read_text(encoding='utf-8') for file in Path(path).rglob('*') if file.is_file())


def assert_clean(text):
    for token in TOKENS.values():
        for secret in (token, token.split('.')[0], token.split('.')[2]):
            assert secret not in text
    for id in (SERVER, *BOTS.values()):
        assert id not in text


# Privacy


@pytest.fixture
def privacy():
    privacy = Privacy()
    privacy.token(TOKEN)
    return privacy


@pytest.mark.parametrize(
    'text, clean',
    [
        (f'Bot {TOKEN}', 'Bot <token>'),
        (f'{ID} and {SIGNATURE}', '<token> and <token>'),
        # A token that nobody told us about
        ('.'.join(('MTIzNDU2Nzg5MDEyMzQ1Njc4', 'GabcdE', 'abcdefghijklmnopqrstuvwxyz0123456789AB')), '<token>'),
        ('https://x.test/api/webhooks/1/abc-DEF_1 failed', 'https://x.test/api/webhooks/<secret> failed'),
        ('/interactions/12/aW50ZXJh/callback', '/interactions/<secret>/callback'),
        ('session 0123456789abcdef0123456789abcdef', 'session <secret>'),
        (f'user {LONG_ID} and {LONG_ID}', 'user id-1 and id-1'),
        ('from 203.0.113.9 to 127.0.0.1:80', 'from <ip> to 127.0.0.1:80'),
        ('mail a.b@example.org', 'mail <email>'),
        (
            '<Member id=1 name=\'somebody\' global_name="x y" nick=None>',
            '<Member id=1 name=<name> global_name=<name> nick=None>',
        ),
        ('File "C:\\Users\\me\\discord\\http.py", line 3', 'File "http.py", line 3'),
        ('File "/home/me/discord/http.py", line 3', 'File "http.py", line 3'),
        ('cannot open /home/me/token.txt', 'cannot open <path>'),
        ('cannot open D:\\bots\\token.txt', 'cannot open <path>'),
        ('ws://127.0.0.1:80/gateway/?v=10', 'ws://127.0.0.1:80/gateway/?v=10'),
        ('discord.py 2.8.0a, Python 3.14.11', 'discord.py 2.8.0a, Python 3.14.11'),
    ],
)
def test_text(privacy, text, clean):
    assert privacy.text(text) == clean


def test_names(privacy):
    privacy.name(LONG_ID, 'text-1')
    privacy.name('region-1.example.org', 'voice-server-1')
    assert privacy.text(f'<#{LONG_ID}> at region-1.example.org:443') == '<#text-1> at voice-server-1:443'
    assert privacy.data({'channel': int(LONG_ID), 'size': 12, LONG_ID: [TOKEN]}) == {
        'channel': 'text-1',
        'size': 12,
        'text-1': ['<token>'],
    }


def test_output_in_pieces(privacy):
    screen = io.StringIO()
    clean = CleanStream(screen, privacy)
    for character in f'one {TOKEN}\ntwo ':
        clean.write(character)
    print(TOKEN[:20], end='', file=clean)
    print(TOKEN[20:], end='', file=clean)
    clean.finish()
    assert screen.getvalue() == 'one <token>\ntwo <token>\n'


def test_logs_exceptions_and_threads(privacy, monkeypatch):
    screen = io.StringIO()
    clean = CleanStream(screen, privacy)
    monkeypatch.setattr(sys, 'stderr', clean)
    logger = logging.getLogger('a test')
    handler = logging.StreamHandler(clean)
    logger.addHandler(handler)
    try:
        raise ValueError(TOKEN)
    except ValueError:
        logger.exception('with %s', TOKEN)
        traceback.print_exc()

    def fail():
        raise ValueError(TOKEN)

    monkeypatch.setattr(threading, 'excepthook', threading.__excepthook__)
    thread = threading.Thread(target=fail)
    thread.start()
    thread.join()
    logger.removeHandler(handler)
    clean.finish()
    assert screen.getvalue().count('ValueError: <token>') == 3
    assert_clean(screen.getvalue())


def test_trace(privacy):
    file = io.StringIO()
    Trace(file, privacy).write('a message', text=TOKEN, user=LONG_ID, count=3, nothing=None)
    line = json.loads(file.getvalue())
    assert (line['text'], line['user'], line['count']) == ('<token>', 'id-1', 3)
    assert 'nothing' not in line


def test_other_servers_and_people_are_ignored():
    watch = Watch(Privacy(), int(SERVER), {'10': 'bot-a'}, {'5'})

    def see(event, **data):
        return watch.gateway({'op': 0, 't': event, 'd': data}, 'down')

    assert see('MESSAGE_CREATE', guild_id='1', channel_id='5', author={'id': '10'}, content='x') is None
    assert see('MESSAGE_CREATE', guild_id=SERVER, channel_id='6', author={'id': '10'}, content='x') is None
    assert see('VOICE_STATE_UPDATE', guild_id=SERVER, user_id='11', channel_id='5') is None
    assert see('GUILD_CREATE', id='1', members=[]) is None
    assert see('TYPING_START', guild_id=SERVER, channel_id='5', user_id='11') is None
    assert see('MESSAGE_CREATE', guild_id=SERVER, channel_id='5', author={'id': '11'}, content='x') is None
    own = see('MESSAGE_CREATE', guild_id=SERVER, channel_id='5', author={'id': '10'}, content='x')
    assert own is not None and own['content'] == 'x'


def test_a_whole_run_writes_nothing_private(arguments, tmp_path):
    def everything_logged(server):
        logging.getLogger('discord').setLevel(logging.DEBUG)

    try:
        code, output, _ = run(arguments, 'gateway.resume', 'webhooks', prepare=everything_logged)
    finally:
        logging.getLogger('discord').setLevel(logging.NOTSET)
    text = output + written(tmp_path / 'results')
    assert code == 0
    assert_clean(text)
    assert 'w' * 68 not in text  # the token of the webhook
    assert str(tmp_path) not in text


# The program as a process, as somebody would start it


SCRIPT = """
import asyncio, runpy, sys
folder, mode = sys.argv[1:3]
sys.argv[:3] = [folder]
sys.path.insert(0, folder)
import discord, runner
from fake_server import TOKENS, FakeDiscord

async def no_pause(self, shard_id, *, initial=False):
    pass

discord.Client.before_identify_hook = no_pause
runner.Times.between_logins = 0.05

async def around(coro):
    async with FakeDiscord() as server:
        if mode == 'broken':
            server.REPLY['POST', '/channels/'] = 403, {'message': 'no ' + TOKENS['bot-a'], 'code': 50001}
        try:
            return await coro
        finally:
            names = [channel['name'] for channel in server.channels.values()]
            print('channels left:', *names, file=sys.__stdout__, flush=True)

start = asyncio.run
asyncio.run = lambda coro: start(around(coro))
runpy.run_path(folder, run_name='__main__')
"""


def process(arguments, *names, mode='normal'):
    group: Any = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == 'win32' else {}
    return subprocess.Popen(
        [sys.executable, '-u', '-c', SCRIPT, str(FOLDER), mode, *arguments, *names],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **group,
    )


def test_process(arguments, tmp_path):
    with process(arguments, 'gateway.resume') as program:
        output = program.communicate(timeout=300)[0]
    assert program.returncode == 0, output
    assert 'gateway.resume             passed' in output
    assert 'channels left: general\n' in output
    assert_clean(output + written(tmp_path / 'results'))


def test_failure_cleans_up_and_hides_the_token(arguments, tmp_path):
    with process(arguments, 'gateway.resume', mode='broken') as program:
        output = program.communicate(timeout=300)[0]
    assert program.returncode == 1, output
    assert 'gateway.resume             failed' in output
    assert 'no <token>' in output
    assert 'channels left: general\n' in output
    assert_clean(output + written(tmp_path / 'results'))


def test_interrupt_cleans_up(arguments, tmp_path):
    with process(arguments, 'gateway.resume', 'http') as program:
        assert program.stdout is not None
        lines = []
        for line in program.stdout:
            lines.append(line)
            if line.startswith('gateway.resume '):
                break
        number = signal.CTRL_BREAK_EVENT if sys.platform == 'win32' else signal.SIGINT  # type: ignore
        os.kill(program.pid, number)
        os.kill(program.pid, number)  # Impatient people press it twice
        output = ''.join(lines) + program.communicate(timeout=300)[0]
    assert program.returncode == 130, output
    assert 'Interrupted.' in output and 'channels left: general\n' in output


# Its own channels


def test_nothing_else_is_touched(arguments):
    _, _, server = run(arguments, 'gateway.resume', 'http', 'messages', 'webhooks')
    general = next(iter(server.channels))
    assert not [request for request in server.requests if f'/channels/{general}' in request]
    changes = [request for request in server.requests if f'/guilds/{SERVER}' in request and not request.startswith('GET')]
    assert changes == [f'POST /guilds/{SERVER}/channels'] * 5
    assert not [request for request in server.requests if '/guilds/' in request and SERVER not in request]


def test_nobody_else_sees_the_channels(arguments):
    seen = []

    async def look(server, task):
        while len(server.channels) < 6:
            await asyncio.sleep(0.01)
        seen.extend(list(server.channels.values())[1:])

    run(arguments, 'gateway.sessions', meanwhile=look)
    assert [channel['type'] for channel in seen] == [4, 0, 0, 2, 2]
    for channel in seen:
        (everyone,) = channel['permission_overwrites']
        assert everyone['id'] == SERVER and int(everyone['allow']) == 0
        assert int(everyone['deny']) == discord.Permissions(view_channel=True, connect=True).value


@pytest.mark.parametrize('name', ['gateway.resume', 'shards.drops', 'members.lost-request'])
def test_members_of_other_servers_are_not_requested(name, arguments):
    _, output, server = run(arguments, name, prepare=lambda server: server.OTHER_SERVERS.append(STRANGER_SERVER))
    assert f'{name:<26} passed' in output, output
    assert set(server.asked) <= {SERVER}
    assert bool(server.asked) == name.startswith('members.')


def test_members_at_startup_are_those_of_the_test_server(arguments, monkeypatch):
    monkeypatch.setattr(runner.Times, 'patience', 8.0)
    _, _, server = run(arguments, 'members.chunking', prepare=lambda server: server.OTHER_SERVERS.append(STRANGER_SERVER))
    # chunk() and query_members() of the one bot, startup and two times chunk() of the other one
    assert len(server.asked) >= 4 and set(server.asked) == {SERVER}


def test_a_channel_that_is_created_during_the_interruption():
    async def main():
        async with FakeDiscord() as server:
            place = Place(Rest(TOKEN), int(SERVER), Privacy())
            creating = asyncio.ensure_future(place.create())
            while not any('POST' in request for request in server.requests):
                await asyncio.sleep(0)
            creating.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await creating
            assert len(server.channels) == 2
            assert await place.remove() == []
            assert len(server.channels) == 1

    asyncio.run(main())


def test_an_interrupted_interactive_part_removes_its_commands(arguments):
    async def interrupt(server, task):
        while not any(message['components'] for message in server.messages.values()):
            await asyncio.sleep(0.05)
        assert len(server.commands['bot-a']) == 2
        task.cancel()
        await asyncio.wait([task])
        assert not server.commands['bot-a'] and len(server.channels) == 1

    with pytest.raises(asyncio.CancelledError):
        run(arguments, 'interactive', meanwhile=interrupt)


def test_other_people_do_not_disturb(arguments, tmp_path):
    async def chat(server, task):
        while not task.done():
            for channel in list(server.channels):
                await server.post(SOMEBODY, channel, {'content': 'missed 1'})
            await asyncio.sleep(0.05)

    _, output, server = run(arguments, 'gateway.resume', 'messages', meanwhile=chat)
    assert '3 passed' in output, output
    assert len(server.messages) > 100
    assert len(written(tmp_path / 'results').split('MESSAGE_CREATE')) < 100


def test_a_channel_that_cannot_be_deleted(arguments):
    def forbid(server):
        server.REPLY['DELETE', '/channels/'] = 403, {'message': 'Missing Access', 'code': 50001}

    code, output, _ = run(arguments, 'gateway.reopen', prepare=forbid)
    assert code == 1
    assert output.count('Not deleted: ') == 5


# When it does not start


def refusal(arguments, *names, prepare=lambda server: None):
    with pytest.raises(program.Refused) as error:
        run(arguments, *names, prepare=prepare)
    return str(error.value)


def test_refusals(arguments, tmp_path):
    def change(name, value):
        return lambda server: setattr(server, name, value)

    def reply(path, status, body):
        return lambda server: server.REPLY.update({('GET', path): (status, body)})

    assert 'There is no scenario' in refusal(arguments, 'nonsense')
    assert 'administrator' in refusal(arguments, 'http', prepare=change('PERMISSIONS', '0'))
    assert 'half of the logins' in refusal(arguments, 'http', prepare=change('LOGINS_LEFT', 1))
    assert 'presence, server members, message content' in refusal(
        arguments, 'http', prepare=reply('/applications/@me', 200, {'flags': 0})
    )
    assert 'not in the test server' in refusal(arguments, 'http', prepare=reply('/guilds/', 404, {}))
    assert 'does not accept the token' in refusal(arguments, 'http', prepare=reply('/users/@me', 401, {}))
    (tmp_path / 'bot-b').write_text(TOKENS['bot-a'])
    assert 'same bot' in refusal(arguments, 'http')
    (tmp_path / 'bot-b').write_text('not a token')
    assert 'does not hold a bot token' in refusal(arguments, 'http')
    (tmp_path / 'bot-b').unlink()
    text = refusal(arguments, 'http')
    assert 'cannot be read' in text and str(tmp_path) not in text


# Results


@pytest.mark.parametrize(
    'name, key, change',
    [
        ('members.chunking', 'chunk-limit', {'CHUNK_SECONDS': 0.0}),
        ('http.burst', 'http-steps-end', {'WINDOW': True}),
        ('http.burst', 'http-steps-left', {'WINDOW': True}),
        ('shards.drops', 'identify-spacing', {}),
    ],
)
def test_another_discord(name, key, change, arguments, monkeypatch):
    """Discord that behaves differently is reported with what was expected, and isn't a failure."""
    if key == 'identify-spacing':
        monkeypatch.setattr(runner.Times, 'between_logins', 5.5)

    def prepare(server):
        vars(server).update(change)
        if 'WINDOW' in change:
            server._limits.bind(Bucket('window', 5, 5, fixed=True), ('POST', r'/channels/\d+/messages'))

    code, output, _ = run(arguments, name, prepare=prepare)
    assumption = assumptions.ASSUMPTIONS[key]
    assert f'{name:<26} differs' in output
    assert f'Discord behaved differently than expected: {assumption.text} (models: {assumption.models})' in output
    assert code == 0


# Six messages at once in a fresh channel of the real Discord, and the next one: status, Remaining, Reset, Reset-After
MEASURED = [
    (200, 4, 252.683, 1.000),
    (200, 3, 253.684, 1.946),
    (200, 2, 254.683, 2.945),
    (200, 1, 255.683, 3.944),
    (200, 0, 256.685, 4.929),
    (429, 0, 256.684, 4.917),
    (200, 0, 257.684, 4.631),
]


@pytest.mark.parametrize(
    'index, reply, different',
    [
        (0, MEASURED[0], set()),
        (2, (200, 1, 254.683, 2.945), {'http-steps-left'}),
        (5, (429, 1, 256.684, 4.917), {'http-steps-left'}),
        (6, (200, 0, 256.700, 4.631), {'http-steps-end'}),
        (6, (200, 0, 258.684, 4.631), {'http-steps-end'}),
    ],
)
def test_steps(index, reply, different):
    """The rule fits what was measured, and one reply that doesn't fit is noticed. The order of the replies doesn't matter."""
    replies = [*MEASURED[:index], reply, *MEASURED[index + 1 :]]
    found = set()

    class Run:
        note = staticmethod(lambda text: None)
        assume = staticmethod(lambda key, holds, observed: None if holds else found.add(key))

    calls = []
    for status, *numbers in reversed(replies):
        call = http_scenarios.Call('POST', '/channels/1/messages')
        call.status = status
        names = ('Limit', 'Remaining', 'Reset', 'Reset-After')
        call.headers = {f'X-RateLimit-{name}': str(number) for name, number in zip(names, (5, *numbers))}
        calls.append(call)
    http_scenarios.check_steps(Run, calls, 'messages', 1.0)  # type: ignore
    assert found == different


@pytest.mark.parametrize('state_first', [True, False])
def test_the_order_of_voice_events_is_noted(state_first, arguments):
    def prepare(server):
        server.STATE_FIRST = state_first
        server.ENCRYPTED = False  # a bug in the encryption would end the scenario earlier

    _, output, _ = run(arguments, 'voice.moves', prepare=prepare)
    first, second = ('state', 'server') if state_first else ('server', 'state')
    for what in ('bot-a joins voice-1', 'bot-a moves itself'):
        assert f'{what}: the {first} event came first, the {second} event' in output


@pytest.mark.parametrize('name, text, count', [('messages.commands', 'live!one', 17), ('http.burst', 'burst 1', 12)])
def test_messages_that_are_overtaken_are_noted(name, text, count, arguments):
    """It isn't a difference: the real Discord does it."""
    for overtaken in ('', text):
        code, output, _ = run(arguments, name, prepare=lambda server: setattr(server, 'OVERTAKEN', overtaken))
        assert code == 0 and '1 passed, 0 failed, 0 differ' in output
        if overtaken:
            found = re.search(
                rf'1 of {count} messages arrived after a newer one, which is (\d+) to (\d+) ms newer\.', output
            )
            assert found and 50 <= int(found[1]) == int(found[2])
            assert 'For 1 of them it has the same author.' in output
        else:
            assert f'0 of {count} messages arrived after a newer one.' in output


def test_leftovers_are_found(arguments, monkeypatch):
    kept = []

    async def careless(run):
        thread = threading.Event()
        threading.Thread(target=thread.wait, name='forgotten', daemon=True).start()
        kept.extend([thread, asyncio.ensure_future(asyncio.sleep(60)), await asyncio.open_connection('127.0.0.1', port)])

    async def listen():
        server = await asyncio.start_server(lambda reader, writer: None, '127.0.0.1', 0)
        return server.sockets[0].getsockname()[1]

    port = 0

    async def meanwhile(server, task):
        nonlocal port
        port = await listen()

    scenario = runner.Scenario('careless', '', careless, lambda: (0, 0), lambda: 0.0)
    monkeypatch.setitem(runner.SCENARIOS, 'careless', scenario)
    _, output, _ = run(arguments, 'careless', meanwhile=meanwhile)
    kept[0].set()
    assert 'left behind: the task ' in output and 'in sleep' in output
    assert 'left behind: the thread forgotten' in output
    assert "left behind: the socket TCP ('127.0.0.1', " in output


def test_without_the_voice_packages(arguments, monkeypatch):
    monkeypatch.setattr(program.voice_scenarios, 'davey', None)
    code, output, _ = run(arguments, 'voice.play', 'gateway.resume')
    assert 'voice.play                 not run: davey or PyNaCl is not installed' in output
    assert '1 passed, 0 failed, 0 differ, 1 not run.' in output
    assert code == 0


def test_short_pauses():
    backoff = ExponentialBackoff()
    with long_run.short_pauses(0.01) as wanted:
        assert max(backoff.delay() for _ in range(20)) <= 0.01 < max(wanted)
    assert max(backoff.delay() for _ in range(20)) > 0.01


def test_the_plan_of_the_long_run():
    assert long_run.plan(5, 10) == long_run.plan(5, 10) != long_run.plan(6, 10)
    assert {step.fault for step in long_run.plan(5, 600)} == set(long_run.FAULTS)


# The table


def test_table():
    names = set(runner.SCENARIOS)
    for key, assumption in assumptions.ASSUMPTIONS.items():
        scenarios = set(filter(None, assumption.scenarios.split(', ')))
        assert scenarios or assumption.why_not, key
        assert scenarios <= names, key
    readme = (FOLDER / 'README.md').read_text(encoding='utf-8')
    assert assumptions.table() in readme


def test_the_known_bugs_are_in_the_readme():
    text = (FOLDER / 'README.md').read_text(encoding='utf-8')
    rows = text.partition('| Scenario |')[2].partition('\n\n')[0].splitlines()[2:]
    named = {name for row in rows for name in re.findall('`([^`]+)`', row.split('|')[1])}
    assert named == {variant.partition(' ')[0] for variant in KNOWN}
