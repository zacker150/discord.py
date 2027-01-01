"""Replays random behaviors of the model in specs/command-translator with the library, and compares them after each step.

traces.py there makes them with TLC. A behavior says what happens next, such as "the load of call 3 raises", and what can
be seen then: which translator is installed, which ones are loaded, what each call, each sync and the client is doing.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import pathlib

import discord
import pytest
from discord import app_commands

from fakes import payloads
from fakes.clock import run, settle

FILE = pathlib.Path(__file__).parents[1] / 'specs' / 'command-translator' / 'traces.txt'
# Another file can have more behaviors than the one in the repository
TRACES = pathlib.Path(os.environ.get('TRANSLATOR_TRACES', FILE)).read_text().splitlines()
STRINGS = ('one', 'two')  # the strings whose translation takes time. The model counts only them.

call = contextvars.ContextVar('call')  # the number of a set_translator(), or 'close'
syncing = contextvars.ContextVar('syncing')  # the number of a sync()


async def nothing(interaction: discord.Interaction): ...


class Translator(app_commands.Translator):
    def __init__(self, world, name):
        self.world = world
        self.name = name
        self.loaded = 0

    async def load(self):
        await self.world.hook('load', self)
        self.loaded += 1

    async def unload(self):
        self.loaded -= 1
        await self.world.hook('unload', self)

    async def translate(self, string, locale, context):
        if locale is discord.Locale.german and string.message in STRINGS:
            number = syncing.get()
            future = asyncio.get_running_loop().create_future()
            self.world.seen[f'sync {number}'] = f'asks {self.name} {STRINGS.index(string.message) + 1}'
            self.world.translations[number] = future
            await future
            return self.name


class Voice(discord.VoiceProtocol):
    def __init__(self, client, gate):
        super().__init__(client, None)
        self.gate = gate

    async def disconnect(self, *, force=False):
        await self.gate.wait()

    async def on_voice_state_update(self, data, /):
        pass  # READY says that the bot has left voice


class World:
    def __init__(self, first):
        self.client = discord.Client(intents=discord.Intents.none())
        self.tree = app_commands.CommandTree(self.client)
        self.group = app_commands.Group(name='all', description='0')
        for name in STRINGS:
            self.group.add_command(app_commands.Command(name=name, description='0', callback=nothing))
        self.tree.add_command(self.group)
        self.tree._http.bulk_upsert_global_commands = self.upload
        self.translators = {name: Translator(self, name) for name in 'AB'}
        self.first = first
        self.seen = {}  # what the calls and syncs do
        self.calls = 0
        self.orders = {}  # call -> what its load() or unload() does next
        self.translations = {}  # sync -> the translation that it waits for
        self.uploads = {}  # sync -> the same for its upload
        self.faults = 0
        self.tasks = []

        self.close_http, self.client.http.close = self.client.http.close, self.slow_close
        self.phase = 'open'

    async def start(self):
        await self.client._async_setup_hook()
        if self.first != 'none':
            self.tree.client._connection._translator = translator = self.translators[self.first]
            translator.loaded = 1

    # What the library calls

    async def hook(self, kind, translator):
        number = call.get()
        if number == 'close':
            number = self.closing
        key = f'call {number}'
        self.seen[key] = f'{kind} {translator.name}'
        orders = self.orders[number] = asyncio.Queue()
        try:
            while (order := await orders.get()) != 'return':
                if order == 'raise':
                    if call.get() == 'close':
                        raise ValueError
                    self.faults += 1
                    # One of them stands for a cancel
                    raise asyncio.CancelledError if self.faults % 2 else ValueError
                try:
                    await order()
                except (asyncio.CancelledError, ValueError):
                    pass  # the error of the closing
        finally:
            del self.seen[key]

    async def slow_close(self):
        self.phase = 'rest'
        await self.http_gate.wait()
        await self.close_http()

    async def upload(self, application_id, payload):
        number = syncing.get()
        (group,) = payload
        options = [option for option in group['options'] if option['name'] in STRINGS]
        names = {option.get('name_localizations', {}).get('de') for option in options} - {None}
        assert len(names) <= 1, 'two translators'
        extra = {option['name'] for option in group['options']} - set(STRINGS)
        texts = [group['description'], *(option['description'] for option in options), *(extra or {'0'})]
        assert len(set(texts)) == 1, 'two states of the commands'
        self.seen[f'sync {number}'] = f'sends {names.pop() if names else "none"} {texts[0]}'
        self.uploads[number] = asyncio.get_running_loop().create_future()
        await self.uploads[number]
        return []

    # Steps

    async def set(self, name, number):
        token = call.set(number)
        try:
            await self.tree.set_translator(None if name == 'none' else self.translators[name])
        except discord.ClientException:
            result = 'refused'
        except (asyncio.CancelledError, ValueError):
            result = 'error'
        else:
            result = 'ok'
        finally:
            call.reset(token)
        self.seen[f'call {number}'] = result

    async def sync(self, number):
        syncing.set(number)
        try:
            await self.tree.sync()
        except app_commands.TranslationError:
            self.seen[f'sync {number}'] = 'raised'
        else:
            self.seen[f'sync {number}'] = 'done'

    async def close(self):
        call.set('close')
        try:
            await self.client.close()
        except (asyncio.CancelledError, ValueError):
            pass

    def spawn(self, coro):
        self.tasks.append(asyncio.create_task(coro))

    async def do(self, what, *args):
        if what == 'set':
            name, *parent = args
            self.calls = number = self.calls + 1
            if parent:
                self.orders[parent[0]].put_nowait(lambda: self.set(name, number))
            else:
                self.spawn(self.set(name, number))
        elif what == 'await close':
            self.orders[args[0]].put_nowait(self.client.close)
        elif what in ('hook returns', 'hook fails'):
            self.orders[args[0]].put_nowait('return' if what == 'hook returns' else 'raise')
        elif what == 'hook is cancelled':  # the unload() of the closing
            self.client._closing_task.cancel()
        elif what in ('close', 'close again', 'waiting close again'):
            self.phase = 'begun'
            self.voice_gate, self.http_gate = asyncio.Event(), asyncio.Event()
            self.client._connection._voice_clients[1] = Voice(self.client, self.voice_gate)
            old = self.client._closing_task
            if what != 'waiting close again':
                self.spawn(self.close())
            for _ in range(20):
                if self.client._closing_task is not old:
                    return  # The closing task exists now, and runs in the next turn of the event loop
                await asyncio.sleep(0)
            raise AssertionError('no closing began')
        elif what == 'closing begins':
            self.phase = 'voice'
        elif what == 'closing never runs':
            self.phase = 'cancelled'
            self.client._closing_task.cancel()
            return  # The next close() can come in the same turn
        elif what in ('voice ends', 'voice is cancelled'):
            self.phase = 'unload'
            self.calls = self.closing = self.calls + 1
            if what == 'voice ends':
                self.voice_gate.set()
            else:
                self.client._closing_task.cancel()
        elif what == 'close ends':
            self.http_gate.set()
            await self.closing_done()
            return  # A close() that waited may begin again soon
        elif what == 'ready':
            self.client._connection.parse_ready({'user': payloads.user(99), 'guilds': []})
            if self.phase == 'begun':
                return  # The closing task hasn't run yet
        elif what == 'reopen':
            await self.closing_done()
            self.client.clear()
            await self.client._async_setup_hook()
            self.phase = 'open'
        elif what == 'sync':
            self.client._connection.application_id = 1
            self.spawn(self.sync(args[0]))
        elif what in ('translation', 'translation fails'):
            future = self.translations.pop(args[0])
            if what == 'translation':
                future.set_result(None)
            else:
                future.set_exception(ValueError())
        elif what == 'upload arrives':
            self.uploads.pop(args[0]).set_result(None)
        elif what == 'commands change':
            text = str(args[0])
            for command in (self.group, *self.group.commands):
                if command.name in ('all', *STRINGS):
                    command.description = text
                else:
                    self.group.remove_command(command.name)
            if args[0]:
                self.group.add_command(app_commands.Command(name=text, description=text, callback=nothing))
        else:
            raise ValueError(what)
        await settle()

    async def closing_done(self):
        while not self.client._closing_task.done():
            await asyncio.sleep(0)

    def state(self):
        if self.phase == 'rest' and self.client._closing_task.done():
            self.phase = 'closed'
        installed = self.tree.translator
        assert all(t.loaded in (0, 1) for t in self.translators.values())
        return {
            'installed': installed.name if installed else 'none',
            'loaded': ''.join(name for name, t in self.translators.items() if t.loaded),
            'client': self.phase,
            **self.seen,
        }


async def replay(line):
    first, steps = json.loads(line)
    world = World(first)
    await world.start()
    expected = {'installed': first, 'loaded': first if first != 'none' else '', 'client': 'open'}
    assert world.state() == expected
    for number, (*step, changed) in enumerate(steps, 1):
        await world.do(*step)
        expected = {key: value for key, value in {**expected, **changed}.items() if value is not None}
        assert world.state() == expected, f'step {number} of {first} {steps[:number]}'
    await settle()  # Those who called close() get its error
    for task in world.tasks:
        task.cancel()
    await asyncio.gather(*world.tasks, return_exceptions=True)


@pytest.mark.parametrize('part', range(12))
def test_library_does_what_the_model_does(part):
    for line in TRACES[part::12]:
        run(replay(line))
