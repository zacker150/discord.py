"""Who has set the help command of a bot, if extensions load, reload and unload at once and the main program sets it meanwhile.

The rule is: the bot has the help command that was set last, of those whose extensions are all still there. And a roll-back
counts as if the extension had never been away. `World.expected` is this rule, with a log of everything that has happened.

Each case is random, but the same in each run. To run others: python tests/test_ext_commands_help_orders.py FIRST COUNT
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.machinery
import random
import sys

import pytest

from discord.ext import commands

from extension_files import make_bot

PARTS, CASES = 16, 100
# What can be set: one with a class of the extension itself, of another extension, or of the library
KINDS = ['own', 'own', 'other', 'library', None]


class Version:
    """An extension as it was loaded once. Its module has a class for a help command."""

    def __init__(self, name):
        self.name = name
        self.there = True
        self.module = self.begin = None
        # While it is unloaded, somebody can still use its class. What they set is there until the unload is over, and then
        # only if the version comes back. Each unload has an object for that here
        self.leaving = []

    def set_there(self, there):
        for version in (self, *self.leaving):
            version.there = there


class Entry:
    def __init__(self, value, needs, setup_of=None):
        self.value, self.needs, self.setup_of = value, needs, setup_of


class World:
    def __init__(self, case):
        self.random = random.Random(case)
        self.bot = make_bot()
        self.log = [Entry(self.bot.help_command, [])]
        self.current = {}  # the version that has the name of the extension
        self.coming = {}  # the version that a load or reload is about to make
        self.waiting = {}  # by task
        self.rolling_back = set()
        self.plans = {}
        self.story = []
        self.imported = {}  # classes that the main program has imported itself, before the extension was loaded

    # ---- the rule

    def expected(self):
        return [entry.value for entry in self.log if all(version.there for version in entry.needs)][-1]

    def check(self):
        if self.rolling_back:
            return  # the old setup sees what it has set, and the end decides
        expected, bot = self.expected(), self.bot
        self.story.append(f'-> {bot.help_command and id(bot.help_command)}, right: {expected and id(expected)}')
        assert bot.help_command is expected, '\n'.join(self.story)
        assert bot.all_commands == ({} if expected is None else {'help': expected._command_impl}), '\n'.join(self.story)

    def set(self, kind, by=None, name=None, again=None):
        """`by` is the version whose load or reload this is. `name` is the extension that the code is in."""
        cls, needs = commands.MinimalHelpCommand, [] if by is None else [by]
        if kind == 'imported' and name in self.imported:
            cls = self.imported[name]
        elif kind == 'other':
            name = {'ext_a': 'ext_b', 'ext_b': 'ext_a', 'ext_c': 'ext_a'}[name]
        if kind in ('own', 'other') and name in self.current:
            cls = self.current[name].module.Help
        if cls is not commands.MinimalHelpCommand and name in self.current:
            needs.append(self.current[name])
        value = None if kind is None else cls()
        self.story.append(f'  {by and by.name or "main program"} sets {kind} ({name}) {value and id(value)}')
        self.bot.help_command = value
        entry = Entry(value, needs if kind is not None else needs[:1] if by else [], by)
        (self.log if again is None else again).append(entry)

    # ---- an extension

    def find_spec(self, name, path=None, target=None):
        return importlib.machinery.ModuleSpec(name, self) if name.startswith('ext_') else None

    def create_module(self, spec): ...

    def exec_module(self, module):
        name = module.__name__
        module.Help = type('Help', (commands.MinimalHelpCommand,), {'__module__': name})
        if name not in self.coming:
            return  # the main program imports it
        self.has_left(name)
        version = self.coming[name]
        version.module, self.current[name] = module, version
        version.begin = Entry(None, [Version('a mark')])
        version.begin.needs[0].there = False
        self.log.append(version.begin)
        plan = self.plans[name]
        again = []
        runs = 0

        async def setup(bot):
            nonlocal runs, again
            runs += 1
            self.story.append(f'{name}: setup, run {runs}')
            again = None if runs == 1 else []
            if runs > 1:
                self.has_left(name)
                self.current[name] = version
                version.set_there(True)
                self.rolling_back.add(name)
            fails = plan['end'] == 'raise' if runs == 1 else plan['end again'] == 'raise'
            try:
                if plan['in cog_unload'] != 'nothing':
                    await bot.add_cog(self.make_cog(version, plan))
                for kind in plan['sets']:
                    await self.wait(runs == 1 or plan['waits again'])
                    if kind == 'load':
                        if 'ext_c' not in self.coming and 'ext_c' not in bot.extensions:
                            await self.start('load', 'ext_c')
                    else:
                        self.set(kind, version, name, again)
                await self.wait(runs == 1 or plan['waits again'])
                if fails:
                    raise RuntimeError
            except BaseException:
                version.set_there(False)
                raise
            finally:
                self.rolling_back.discard(name)
            if again:
                # It counts from when it has last set one the first time, or else from when it began
                before = [entry for entry in self.log if entry.setup_of is version]
                place = self.log.index([version.begin, *before][-1]) + 1
                self.log[place:place] = again
                self.log = [entry for entry in self.log if entry not in before]

        async def teardown(bot):
            # The bot has given the help command back before this
            self.story.append(f'{name}: teardown')
            version.set_there(False)
            self.current[name] = leaving = Version(name)
            leaving.module = version.module
            version.leaving.append(leaving)
            await self.wait(plan['teardown waits'])
            if plan['in teardown'] != 'nothing':
                self.set(plan['in teardown'], self.get_actor(version), name)

        if plan['end'] == 'import error':
            version.there = False
            raise RuntimeError
        module.setup, module.teardown = setup, teardown

    def has_left(self, name):
        if name in self.current:
            self.current[name].set_there(False)

    def get_actor(self, version):
        # What an unload sets is there to stay, unlike that of an extension that has failed. A reload does it for the new one
        coming = self.coming.get(version.name)
        return version if coming is version else coming

    def make_cog(self, version, plan):
        async def cog_unload(cog):
            if version.there and self.bot.get_cog(version.name) is None:
                self.set(plan['in cog_unload'], self.get_actor(version), version.name)

        return type(version.name, (commands.Cog,), {'__module__': version.name, 'cog_unload': cog_unload})()

    # ---- what happens

    async def wait(self, really=True):
        if really:
            task = asyncio.current_task()
            self.waiting[task] = asyncio.get_running_loop().create_future()
            try:
                await self.waiting[task]
            finally:
                del self.waiting[task]

    def make_plan(self):
        choice = self.random.choice
        nothing = ['nothing'] * 4
        return {
            'sets': [choice([*KINDS, 'load']) for _ in range(choice([0, 1, 1, 2]))],
            'end': choice(['ok', 'ok', 'raise', 'raise', 'raise', 'import error']),
            'end again': choice(['ok'] * 5 + ['raise']),
            'waits again': choice([True, False]),
            'teardown waits': choice([True, False, False]),
            'in teardown': choice([*nothing, 'own', 'library', None]),
            'in cog_unload': choice([*nothing, 'own', 'library', None]),
        }

    async def start(self, operation, name, plan=None):
        self.story.append(f'{operation} {name} {plan or ""}')
        old = self.current.get(name)
        plan = self.plans[name] = plan or {**self.make_plan(), 'sets': ['own'], 'end': 'ok'}
        new = self.coming[name] = None if operation == 'unload' else Version(name)
        try:
            await getattr(self.bot, f'{operation}_extension')(name)
        except commands.ExtensionFailed:
            if new is not None:
                new.there = False
        except asyncio.CancelledError:
            if new is not None:
                new.there = False
            raise
        except RuntimeError:
            new.there = False  # from the second run of the old setup
        finally:
            del self.coming[name]
            # This is the one place that looks which version the bot has. The tests of extensions check that
            bot = self.bot
            loaded = name in bot.extensions
            self.has_left(name)
            self.current.pop(name, None)
            for version in (old, new):
                if version is not None:
                    version.set_there(loaded and version.module is bot.extensions[name])
                    if version.there:
                        self.current[name] = version
            self.story.append(f'{operation} {name} has ended, loaded: {loaded}')

    async def settle(self, task):
        while not task.done() and task not in self.waiting:
            await asyncio.sleep(0)
        if task.done() and not task.cancelled():
            task.result()

    async def run(self):
        choice, bot = self.random.choice, self.bot
        names = ['ext_a', 'ext_b']
        for name in names:
            if choice([True, False]):
                self.imported[name] = importlib.import_module(name).Help
        # What is there before. Some of it is the main program's
        self.main_sets()
        for name in self.random.sample(names, choice([0, 1, 2, 2])):
            plan = {**self.make_plan(), 'end': 'ok'}
            task = asyncio.ensure_future(self.start('load', name, plan))
            await self.finish(task)
            self.check()
        self.main_sets()
        tasks = []
        left = choice([2, 2, 3])
        while left or tasks:
            what = choice(['start', 'step', 'step', 'step', 'main', 'cancel'])
            free = [name for name in names if name not in self.coming]
            if what == 'start' and left and free:
                left -= 1
                name = choice(free)
                operation = choice(['reload', 'reload', 'unload']) if name in bot.extensions else 'load'
                plan = self.plans[name] if operation == 'unload' else self.make_plan()
                tasks.append(asyncio.ensure_future(self.start(operation, name, plan)))
                await self.settle(tasks[-1])
            elif what == 'step' and tasks:
                task = choice(tasks)
                self.waiting[task].set_result(None)
                await asyncio.sleep(0)
                await self.settle(task)
            elif what == 'cancel' and tasks and self.random.random() < 0.2:
                task = choice(tasks)
                self.story.append('cancel')
                task.cancel()
                await asyncio.sleep(0)
                await self.settle(task)
            elif what == 'main':
                self.main_sets()
            else:
                continue
            tasks = [task for task in tasks if not task.done()]
            self.check()
        # Later, each takes its own ones with it
        for name in self.random.sample(list(bot.extensions), len(bot.extensions)):
            await self.finish(asyncio.ensure_future(self.start('unload', name, self.plans[name])))
            self.check()

    def main_sets(self):
        kind = self.random.choice(['library', None, 'own', 'imported', 'nothing', 'nothing'])
        if kind != 'nothing':
            self.set(kind, name=self.random.choice(['ext_a', 'ext_b']))

    async def finish(self, task):
        await self.settle(task)
        while not task.done():
            self.waiting[task].set_result(None)
            await asyncio.sleep(0)
            await self.settle(task)


@contextlib.contextmanager
def importing(world):
    sys.meta_path.insert(0, world)
    try:
        yield
    finally:
        sys.meta_path.remove(world)
        for name in ('ext_a', 'ext_b', 'ext_c'):
            sys.modules.pop(name, None)


async def run(case):
    world = World(case)
    with importing(world):
        try:
            await world.run()
        finally:
            # After a failure. A cancelled operation can wait again, for its clean-up
            while world.waiting:
                for task in list(world.waiting):
                    task.cancel()
                await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize('part', range(PARTS))
async def test_bot_has_the_last_help_command_that_is_still_there(part):
    for case in range(part, PARTS * CASES, PARTS):
        await run(case)


async def main(first, count):
    wrong = 0
    for case in range(first, first + count):
        try:
            await run(case)
        except Exception as error:
            wrong += 1
            if wrong <= 3:
                print(f'case {case}: {type(error).__name__} {error}')
    print(f'{wrong} of {count} cases are wrong')


if __name__ == '__main__':
    asyncio.run(main(*map(int, sys.argv[1:])))
