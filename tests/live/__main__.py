"""Runs the fork of discord.py against the real Discord. See README.md."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import random
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import aiohttp

import discord
from events import Watch
from proxy import Proxy
from record import CleanStream, Privacy
from runner import SCENARIOS, Account, Result, Run, Scenario, limits, stamp
from server import ADMINISTRATOR, Place, Rest, RestError

import gateway_scenarios  # noqa: F401 - these add their scenarios to SCENARIOS
import voice_scenarios
import http_scenarios  # noqa: F401
import message_scenarios  # noqa: F401
import long_run

ON_REQUEST = {'interactive'}  # not part of a full run
# The bits of the application flags: allowed with and without a review by Discord
INTENTS = {'presence': (12, 13), 'server members': (14, 15), 'message content': (18, 19)}


class Refused(Exception):
    """The program can't start. The text says why."""


def parse(arguments: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='python tests/live', description=__doc__)
    parser.add_argument('scenarios', nargs='*', help='names, or first parts such as "voice" (all but "interactive")')
    parser.add_argument('--bot-a', type=Path, metavar='FILE', help='file with the token of the first bot')
    parser.add_argument('--bot-b', type=Path, metavar='FILE', help='file with the token of the second bot')
    parser.add_argument('--server', type=int, metavar='ID', help='ID of the test server')
    parser.add_argument('--minutes', type=float, default=10.0, help='length of long-run (10)')
    parser.add_argument('--seed', type=int, default=None, help='seed of long-run (random)')
    parser.add_argument('--results', type=Path, default=Path(__file__).parent / 'results', help='folder for the traces')
    parser.add_argument('--list', action='store_true', help='show the scenarios')
    return parser.parse_args(arguments)


def choose(names: Sequence[str]) -> List[Scenario]:
    if not names:
        return [scenario for name, scenario in SCENARIOS.items() if name not in ON_REQUEST]
    chosen: List[Scenario] = []
    for wanted in names:
        found = [scenario for name, scenario in SCENARIOS.items() if name == wanted or name.startswith(f'{wanted}.')]
        if not found:
            raise Refused(f'There is no scenario "{wanted}".')
        chosen += [scenario for scenario in found if scenario not in chosen]
    return chosen


def show(scenarios: Sequence[Scenario]) -> None:
    for scenario in scenarios:
        a, b = scenario.logins()
        print(f'{scenario.name}\n    {scenario.expects}\n    logins {a} + {b}, about {scenario.seconds():.0f} s')
    print(total(scenarios))


def total(scenarios: Sequence[Scenario]) -> str:
    a, b = (sum(scenario.logins()[index] for scenario in scenarios) for index in (0, 1))
    minutes = sum(scenario.seconds() for scenario in scenarios) / 60
    return f'{len(scenarios)} scenarios, about {minutes:.0f} minutes, {a} logins of bot-a and {b} of bot-b.'


def read_token(path: Optional[Path], option: str, privacy: Privacy) -> str:
    if path is None:
        raise Refused(f'{option} is missing.')
    try:
        token = path.read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f'The file of {option} cannot be read: {type(exc).__name__}.') from None
    privacy.token(token)
    if len(token) < 50 or token.count('.') != 2 or any(character.isspace() for character in token):
        raise Refused(f'The file of {option} does not hold a bot token and nothing else.')
    return token


async def open_account(name: str, token: str, server: int, privacy: Privacy) -> Account:
    """Check that this bot can do what the scenarios need."""
    rest = Rest(token)
    try:
        user = await rest('GET', '/users/@me')
    except RestError as exc:
        raise Refused(f'Discord does not accept the token of {name} (HTTP {exc.status}).') from None
    privacy.name(user['id'], name)
    flags = (await rest('GET', '/applications/@me')).get('flags', 0)
    missing = [intent for intent, bits in INTENTS.items() if not any(flags >> bit & 1 for bit in bits)]
    if missing:
        raise Refused(f'{name} is not allowed to use these privileged intents: {", ".join(missing)}.')
    try:
        guild = await rest('GET', f'/guilds/{server}')
        member = await rest('GET', f'/guilds/{server}/members/{user["id"]}')
    except RestError as exc:
        raise Refused(f'{name} is not in the test server (HTTP {exc.status}).') from None
    roles = [role for role in guild['roles'] if role['id'] in member['roles'] or role['id'] == guild['id']]
    if guild['owner_id'] != user['id'] and not any(int(role['permissions']) & ADMINISTRATOR for role in roles):
        raise Refused(f'{name} is not an administrator of the test server.')
    return Account(name, int(user['id']), token, rest)


def voice_problem() -> Optional[str]:
    """Why there can't be calls on this computer."""
    if voice_scenarios.davey is None:
        return 'davey or PyNaCl is not installed'
    if not discord.opus.is_loaded() and not discord.opus._load_default():
        return 'the Opus library was not found'
    return None


def needs_voice(scenario: Scenario) -> bool:
    return scenario.name.startswith(('voice.', 'dave.', 'long-run'))


def library() -> str:
    """Which version is tested. A commit says more than the version number."""
    folder = Path(discord.__file__).parent
    with contextlib.suppress(OSError):
        git = ['git', '-C', str(folder), 'describe', '--always', '--dirty', '--exclude=*']
        commit = subprocess.run(git, capture_output=True, text=True)
        if commit.returncode == 0:
            return f'discord.py {discord.__version__}, commit {commit.stdout.strip()}'
    return f'discord.py {discord.__version__}'


async def test(options: argparse.Namespace, scenarios: List[Scenario], privacy: Privacy) -> int:
    names = {'bot-a': options.bot_a, 'bot-b': options.bot_b}
    tokens = {name: read_token(path, f'--{name}', privacy) for name, path in names.items()}
    if options.server is None:
        raise Refused('--server is missing.')
    privacy.name(options.server, 'test-server')
    accounts = {name: await open_account(name, token, options.server, privacy) for name, token in tokens.items()}
    if accounts['bot-a'].id == accounts['bot-b'].id:
        raise Refused('Both tokens belong to the same bot.')

    folder = options.results / stamp()
    folder.mkdir(parents=True)
    lines: List[str] = []

    def say(text: str) -> None:
        text = privacy.text(text)
        print(text)
        lines.append(text)
        (folder / 'summary.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')

    say(f'{library()}, Python {sys.version.split()[0]}, aiohttp {aiohttp.__version__}, {sys.platform}')
    if any(scenario.name == 'long-run' for scenario in scenarios):
        say(f'long-run: --minutes {options.minutes:g} --seed {options.seed}')
    say(total(scenarios))
    place = Place(accounts['bot-a'].rest, options.server, privacy)
    watch = Watch(privacy, options.server, {str(account.id): account.name for account in accounts.values()}, place.watched)
    async with Proxy(watch) as proxy:
        for index, (name, account) in enumerate(accounts.items()):
            start_limit = (await account.rest('GET', '/gateway/bot'))['session_start_limit']
            planned = sum(scenario.logins()[index] for scenario in scenarios)
            say(f'{name}: {planned} logins planned. {limits(start_limit)}.')
            # A library that logs in again and again must not use up the bot's logins for the day
            proxy.allowed[name] = start_limit['remaining'] // 2
            if planned > proxy.allowed[name]:
                raise Refused(f'That is more than half of the logins that {name} has left.')
        try:
            await place.create()
            run = Run(accounts, options.server, place, proxy, privacy, folder)
            results = await _run_all(run, scenarios, say)
        finally:
            problems = await place.remove()
            for problem in problems:
                say(f'Not deleted: {problem}')
        used = ', '.join(f'{name} {len(proxy.logins.get(name, ()))}' for name in accounts)
        counts = ', '.join(
            f'{sum(result.status == status for result in results)} {text}'
            for status, text in (('passed', 'passed'), ('failed', 'failed'), ('differs', 'differ from the models'))
        )
        say(f'{counts}, {len(scenarios) - len(results)} not run. Logins used: {used}.')
    return int(bool(problems) or any(result.status == 'failed' for result in results))


async def _run_all(run: Run, scenarios: List[Scenario], say: Any) -> List[Result]:
    results: List[Result] = []
    no_voice = voice_problem() if any(needs_voice(scenario) for scenario in scenarios) else None
    for scenario in scenarios:
        if no_voice and needs_voice(scenario):
            say(f'{scenario.name:<26} not run: {no_voice}')
            continue
        out_of_logins = [
            name
            for name, count in zip(run.accounts, scenario.logins())
            if len(run.proxy.logins.get(name, ())) + count > run.proxy.allowed[name]
        ]
        if out_of_logins:
            say(f'{scenario.name:<26} not run: half of the logins that {out_of_logins[0]} had left are used')
            continue
        results.append(await run.execute(scenario))
        for line in results[-1].lines():
            say(line)
    return results


async def _until_interrupted(coro: Any) -> int:
    """Ctrl+C cancels the test, which then cleans up. More of them don't interrupt that."""
    task = asyncio.ensure_future(coro)
    loop = asyncio.get_running_loop()

    def interrupt(number: int, frame: Any) -> None:
        if not interrupted:
            interrupted.append(number)
            loop.call_soon_threadsafe(task.cancel)

    interrupted: List[int] = []
    numbers = [getattr(signal, name) for name in ('SIGINT', 'SIGTERM', 'SIGBREAK') if hasattr(signal, name)]
    old: Dict[int, Any] = {number: signal.signal(number, interrupt) for number in numbers}
    try:
        await asyncio.wait([task])
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)
    if task.cancelled():
        print('Interrupted.')
        return 130
    return task.result()


def main(arguments: Optional[Sequence[str]] = None) -> int:
    options = parse(arguments)
    if options.seed is None:
        options.seed = random.randrange(1_000_000)
    long_run.LongRun.settings = (options.seed, options.minutes)
    privacy = Privacy()
    streams = sys.stdout, sys.stderr
    clean = CleanStream(sys.stdout, privacy), CleanStream(sys.stderr, privacy)
    sys.stdout, sys.stderr = clean  # type: ignore
    # Errors go to the traces. Without a handler, logging would write them to the screen
    handler = logging.NullHandler()
    logging.getLogger('discord').addHandler(handler)
    try:
        scenarios = choose(options.scenarios)
        if options.list:
            show(scenarios)
            return 0
        return asyncio.run(_until_interrupted(test(options, scenarios, privacy)))
    except Refused as exc:
        print(exc)
        return 2
    except Exception:
        # Not left to the interpreter, which would print it after the streams are back
        sys.excepthook(*sys.exc_info())  # type: ignore
        return 1
    finally:
        logging.getLogger('discord').removeHandler(handler)
        for stream in clean:
            stream.finish()
        sys.stdout, sys.stderr = streams


if __name__ == '__main__':
    sys.exit(main())
