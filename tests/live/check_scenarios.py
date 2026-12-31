"""Runs the program against the fake Discord."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
from pathlib import Path

import pytest
import yarl

import discord
from discord.state import ConnectionState
import fake_server
import proxy
import runner
from fake_server import BOTS, SERVER, TOKENS, FakeDiscord

spec = importlib.util.spec_from_file_location('live_main', Path(__file__).parent / '__main__.py')
assert spec is not None and spec.loader is not None
program = importlib.util.module_from_spec(spec)
spec.loader.exec_module(program)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """No long pauses, and a proxy that reaches a voice server without TLS."""
    monkeypatch.setattr(runner.Times, 'between_logins', 0.05)
    monkeypatch.setattr(runner.Times, 'quiet', 0.5)
    monkeypatch.setattr(runner.Times, 'patience', 30.0)

    async def no_pause(self, shard_id, *, initial=False):
        pass

    monkeypatch.setattr(discord.Client, 'before_identify_hook', no_pause)
    init = proxy.Proxy.__init__

    def plain(self, *args, **options):
        init(self, *args, **options)
        self.rewrite = lambda url: yarl.URL(str(url).replace('wss://', 'ws://'))

    monkeypatch.setattr(proxy.Proxy, '__init__', plain)


@pytest.fixture
def arguments(tmp_path):
    for name, token in TOKENS.items():
        (tmp_path / name).write_text(token + '\n')
    files = [f'--{name}={tmp_path / name}' for name in BOTS]
    return [*files, f'--server={SERVER}', f'--results={tmp_path / "results"}', '--seed=1', '--minutes=0.5']


def run(arguments, *names, prepare=lambda discord: None, meanwhile=None):
    """Run the program in a fake Discord. Returns its exit code, its output, and the fake."""

    async def main():
        async with FakeDiscord() as server:
            prepare(server)
            options = program.parse([*arguments, *names])
            program.long_run.LongRun.settings = (options.seed, options.minutes)
            privacy = program.Privacy()
            task = asyncio.ensure_future(program.test(options, program.choose(names), privacy))
            if meanwhile is not None:
                await meanwhile(server, task)
            return await task, server

    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code, server = asyncio.run(main())
    return code, output.getvalue(), server


def keep_voice_clients(monkeypatch):
    """READY empties the cache of the library, and its voice clients with it. This is that bug fixed."""
    clear = ConnectionState.clear

    def careful(self, **options):
        kept = getattr(self, '_voice_clients', {})
        clear(self, **options)
        self._voice_clients = kept

    monkeypatch.setattr(ConnectionState, 'clear', careful)


@pytest.mark.parametrize('name', list(runner.SCENARIOS))
def test_scenario(name, arguments, monkeypatch):
    if name == 'dave.rejoin' and fake_server.Mls is None:
        pytest.skip('needs tests/fake_voice_server.py')
    if name == 'gateway.stall':
        monkeypatch.setattr(runner.Times, 'heartbeat', 3.0)
    if name == 'voice.new-session':
        keep_voice_clients(monkeypatch)
    code, output, server = run(arguments, name, prepare=lambda server: setattr(server, 'CLICKS', name == 'interactive'))
    print(output)
    assert f'{name:<26} passed' in output
    assert code == 0
    assert [channel['name'] for channel in server.channels.values()] == ['general']


def test_a_lost_voice_client_is_a_failure(arguments):
    """The library as it is now. When this fails, the bug is fixed, and a new session can be a fault of long-run again."""
    code, output, _ = run(arguments, 'voice.new-session')
    assert code == 1
    assert 'failed: not true: the bot still has its voice client in the new session' in output
    assert 'left behind' not in output
