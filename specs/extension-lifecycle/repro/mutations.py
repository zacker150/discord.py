"""Checks that the tests notice when a part of ../fixes.patch is missing.

Run: python specs/extension-lifecycle/repro/mutations.py CHECKOUT SCRATCH

CHECKOUT is a copy of the repository with the patch applied. SCRATCH is a folder for temporary copies.
Each mutation undoes one part of the patch. The bug scripts have to fail then. Prints those that nobody noticed.
Some parts only matter before Python 3.11 or from there on, so run it with an old and a new version.
"""

import concurrent.futures
import pathlib
import shutil
import subprocess
import sys

BOT, COG, TREE = 'discord/ext/commands/bot.py', 'discord/ext/commands/cog.py', 'discord/app_commands/tree.py'
TESTS = [str(pathlib.Path(__file__).resolve().with_name(n)) for n in ('repro_lifecycle.py', 'after_fixes.py')]

MUTATIONS = {
    # clean-up runs to the end
    'a cancellation ends the clean-up': (BOT, 'except asyncio.CancelledError as e:\n            self._c', 'except ZeroDivisionError as e:\n            self._c'),
    'an error ends the clean-up': (BOT, 'except Exception as e:\n            if self.error is None', 'except ZeroDivisionError as e:\n            if self.error is None'),
    'an error hides a cancellation': (BOT, 'if not self.cancelled:\n                self.error = e', 'if self.error is None:\n                self.error = e'),
    'a second cancellation ends one hook': (BOT, 'if cancellations > 1 else None', 'if False else None'),
    'the first cancellation ends all hooks': (BOT, 'if cancellations > 1 else None', 'if cancellations > 0 else None'),
    'old cancellations count': (BOT, "if cancellations and hasattr(task, 'cancelling')", "if hasattr(task, 'cancelling')"),
    'hooks that raise CancelledError count': (BOT, 'cancellations = task.cancelling()', 'pass'),
    'outer cancellations do not count': (BOT, 'cancellations if task is asyncio.current_task() else 0', '0'),
    'cancellations of another task count': (BOT, 'cancellations if task is asyncio.current_task() else 0', 'cancellations'),
    'the interruption stays counted': (BOT, 'task.uncancel()', 'pass'),
    'the interruption is not withdrawn': (BOT, 'handle.cancel()', 'pass'),
    'errors of teardown are raised': (BOT, 'self, ignore_errors=True)', 'self)'),
    # reload
    'a cancelled reload rolls back': (BOT, 'if not clean_up.cancelled:\n                await', 'if True:\n                await'),
    'no roll-back': (BOT, 'await self._roll_back(lib, name, modules, subcommands, clean_up.error)', 'pass'),
    'a version loaded by an override stays': (BOT, 'if loaded is not None:', 'if False:'),
    'a failed roll-back leaves its remnants': (BOT, 'clean_up.error.__context__ = error\n        await self._unload_module(lib, name, clean_up)', 'clean_up.error.__context__ = error'),
    'a failed roll-back hides the first error': (BOT, 'clean_up.error.__context__ = error', 'pass'),
    'the roll-back uses the new modules': (BOT, 'self._restore_modules(lib.__name__, modules)', 'pass'),
    # command groups
    'groups keep their subcommands': (BOT, 'cmd.recursively_remove_all_commands()', 'pass'),
    'subcommands are not put back': (BOT, 'subcommands.extend(_copy_subcommands(cmd))', 'pass'),
    'nested groups are not put back': (BOT, 'tables.extend(_copy_subcommands(command))', 'pass'),
    'the slash half is not put back': (BOT, 'tables.append((children, dict(children)))', 'pass'),
    'a name that setup used is taken back': (BOT, 'if key not in current and ', 'if '),
    'aliases of a replaced subcommand come back': (BOT, 'if key not in current and current.get(command.name, command) is command:', 'if key not in current:'),
    'an error in the put-back escapes': (BOT, '            await lib.setup(self)\n            # put', '            await lib.setup(self)\n\n        def put_back() -> None:\n            # put', '        await clean_up.run(setup)\n        if clean_up.error is None:\n', '        await clean_up.run(setup)\n        if clean_up.error is None:\n            put_back()\n'),
    'a group is emptied before it is removed': (BOT, '                self.remove_command(cmd.name)\n                if isinstance(cmd, GroupMixin):', '                if isinstance(cmd, GroupMixin):', '                    cmd.recursively_remove_all_commands()\n', '                    cmd.recursively_remove_all_commands()\n                self.remove_command(cmd.name)\n'),
    # modules
    'modules stay after a failed import': (BOT, 'self._restore_modules(key, modules)\n            raise errors.ExtensionFailed(key, e)', 'del sys.modules[key]\n            raise errors.ExtensionFailed(key, e)'),
    'modules stay without a setup': (BOT, 'self._restore_modules(key, modules)\n            raise errors.NoEntry', 'del sys.modules[key]\n            raise errors.NoEntry'),
    'modules are lost after a failed setup': (BOT, 'await self._unload_module(lib, key, clean_up)\n        self._restore_modules(key, modules)', 'await self._unload_module(lib, key, clean_up)'),
    'submodules stay after an unload': (BOT, 'self._restore_modules(lib.__name__, {})', 'pass'),
    # names have an owner
    'extension names are never busy': (BOT, 'self.__busy_extensions.add(name)', 'pass'),
    'extension names stay busy': (BOT, 'self.__busy_extensions.discard(name)', 'pass'),
    'a refusal gives no reason': (BOT, 'errors.ExtensionError.__init__(exc, message, name=name)', 'pass'),
    'a refusal can mention everyone': (BOT, 'errors.ExtensionError.__init__(exc, message, name=name)', 'exc.args = (message,)'),
    'setup of a reload may load its own name': (BOT, 'token = _reloading.set(None)', 'token = _reloading.set(_reloading.get())'),
    'a reload does not hand its name over': (BOT, 'token = _reloading.set((self, name))', 'token = _reloading.set(None)'),
    'nested extensions are not owners': (BOT, 'return not any(', 'return True or not any('),
    'nested extensions that are loading are not owners': (BOT, '(*self.__extensions, *self.__busy_extensions)', 'self.__extensions'),
    'cogs are removed by name': (BOT, ' and self.__cogs.get(cogname) is cog', ''),
    'cog names are never busy': (BOT, 'self.__busy_cogs.add(cog_name)', 'pass'),
    'cog names stay busy': (BOT, 'self.__busy_cogs.discard(cog_name)', 'pass'),
    # one undo for a cog
    'a failed hybrid command leaves its text half': (BOT, 'super().remove_command(command.name)\n                    raise', 'raise'),
    'an alias takes the slash command': (BOT, 'if name in cmd.aliases:', 'if False:'),
    'a hybrid command is removed by name': (BOT, 'self.__tree._remove_exact(cmd.app_command)', 'self.__tree.remove_command(name)'),
    'add_cog takes both guild arguments': (BOT, "raise TypeError('cogs must derive from Cog')\n        if guild is not MISSING and guilds is not MISSING:", "raise TypeError('cogs must derive from Cog')\n        if False:"),
    'remove_cog takes both guild arguments': (BOT, '        """\n\n        if guild is not MISSING and guilds is not MISSING:', '        """\n\n        if False:'),
    'cog_unload without a finished cog_load': (COG, 'if loaded:', 'if True:'),
    'no cog_unload after a failure': (COG, 'if loaded:', 'if False:'),
    'no undo after a cancellation': (COG, 'except (Exception, asyncio.CancelledError):', 'except Exception:'),
    'no undo': (COG, 'self._remove_from_bot(bot, guild=guild, guilds=guilds)\n            if loaded', 'if loaded'),
    'text commands are removed by name': (COG, ' and bot.all_commands.get(command.name) is command', ''),
    'the group stays': (COG, 'bot.tree._remove_exact(self.__cog_app_commands_group__, guild=guild, guilds=guilds)', 'pass'),
    'the group is removed globally': (COG, '_remove_exact(self.__cog_app_commands_group__, guild=guild, guilds=guilds)', '_remove_exact(self.__cog_app_commands_group__)'),
    'slash commands are removed globally': (COG, '_remove_exact(command, guild=guild, guilds=guilds)', '_remove_exact(command)'),
    'slash commands are removed by name': (TREE, 'if self.get_command(command.name, guild=target) is command:', 'if True:'),
}  # fmt: skip

# asyncio counts the cancellations of a task from Python 3.11 on
if sys.version_info < (3, 11):
    IRRELEVANT = {'old cancellations count', 'hooks that raise CancelledError count', 'the interruption stays counted'}
else:
    IRRELEVANT = {'outer cancellations do not count', 'cancellations of another task count'}
MUTATIONS = {name: mutation for name, mutation in MUTATIONS.items() if name not in IRRELEVANT}


def run(index, checkout, scratch):
    name, (file, *changes) = list(MUTATIONS.items())[index]
    source = (checkout / file).read_bytes().decode().replace('\r\n', '\n')
    for old, new in zip(changes[::2], changes[1::2]):
        assert source.count(old) == 1, f'{name}: found {source.count(old)} times'
        source = source.replace(old, new)
    copy = scratch / f'mutation{index}'
    shutil.copytree(checkout / 'discord', copy / 'discord', ignore=shutil.ignore_patterns('__pycache__'))
    (copy / file).write_text(source, encoding='utf-8', newline='\n')
    command = [sys.executable, '-W', 'ignore', '-m', 'pytest', '-q', '-x', '-p', 'no:cacheprovider', '--tb=no']
    command += ['--show-capture=no', '--rootdir=.', f'--basetemp={copy / "tmp"}', '-o', 'asyncio_mode=strict', *TESTS]
    result = subprocess.run(command, cwd=copy, capture_output=True, text=True)
    failed = [line for line in result.stdout.splitlines() if line.startswith(('FAILED', 'ERROR'))]
    shutil.rmtree(copy)
    return name, result.returncode, failed[0].split('::')[-1].split(' - ')[0] if failed else result.stdout[-300:]


def main():
    checkout, scratch = (pathlib.Path(a).resolve() for a in sys.argv[1:])
    missed = 0
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        for name, code, test in pool.map(lambda i: run(i, checkout, scratch), range(len(MUTATIONS))):
            missed += code != 1
            print(f'{"noticed" if code == 1 else "MISSED "}  {name}: {test}', flush=True)
    print(f'{len(MUTATIONS) - missed} of {len(MUTATIONS)} mutations noticed')
    return missed > 0


if __name__ == '__main__':
    sys.exit(main())
