"""Runs the program against the fake Discord."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
from pathlib import Path
from typing import Dict

import pytest
import yarl

import discord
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


# Bugs of the library that make a scenario fail: the scenario, and a part of what it prints. README.md names the pull requests
# that fix them. Once a scenario passes, its check fails until it is taken out here and there
SILENT = 'waited 30 s for 25 voice packets '
KNOWN: Dict[str, str] = {
    'gateway.dead-resume-url': 'waited 30 s for the bot to log in again',
    'gateway.resume-url-503': 'waited 30 s for bot-a to get the message "after the resume URL failed (503)"',
    'gateway.close-codes': 'not true: after close code 4007 the bot sends IDENTIFY',
    'gateway.close-during-reconnect': 'not true: start() returned before the pause was over',
    'gateway.reopen': 'RuntimeError: Session is closed',
    'members.chunking': 'waited 30 s for the second chunk()',
    **{name: SILENT for name in ('voice.play', 'voice.moves', 'voice.reordered', 'voice.faults', 'voice.new-session')},
    **{name: SILENT for name in ('dave.rejoin', 'long-run')},
    'voice.moves unencrypted': 'waited 30 s for the voice client to arrive after two moves in a row',
    'voice.new-session unencrypted': 'not true: the bot still has its voice client in the new session',
    'long-run unencrypted': 'fault 2 (move the bot, bot-b): waited 30 s for the moves',
    'voice.faults unencrypted': SILENT,
}
# These depend on a race in the library, so they also pass
SOMETIMES = {'voice.faults unencrypted'}
# Discord always encrypts calls. The other variant shows the rest of a scenario if a bug in the encryption hides it
UNENCRYPTED = ' unencrypted'


class KnownBug(Exception):
    pass


def _parameters():
    names = list(runner.SCENARIOS)
    names += [name + UNENCRYPTED for name in names if name.startswith(('voice.', 'long-run')) and name != 'voice.events']
    for name in names:
        marks = []
        if name in KNOWN:
            marks = [pytest.mark.xfail(strict=name not in SOMETIMES, raises=KnownBug, reason=KNOWN[name])]
        yield pytest.param(name, marks=marks)


@pytest.mark.parametrize('variant', list(_parameters()))
def test_scenario(variant, arguments, monkeypatch):
    name = variant.partition(' ')[0]
    if name == 'dave.rejoin' and fake_server.Mls is None:
        pytest.skip('needs davey')
    if name == 'gateway.stall':
        monkeypatch.setattr(runner.Times, 'heartbeat', 3.0)

    def prepare(server):
        server.CLICKS = name == 'interactive'
        server.ENCRYPTED = server.ENCRYPTED and variant == name

    code, output, server = run(arguments, name, prepare=prepare)
    print(output)
    assert [channel['name'] for channel in server.channels.values()] == ['general']
    assert 'Discord behaved differently' not in output  # The fake does what assumptions.py says
    if variant in KNOWN and f'{name:<26} failed' in output and f'failed: {KNOWN[variant]}' in output:
        assert code == 1
        raise KnownBug(output)
    assert f'{name:<26} passed' in output
    assert code == 0
