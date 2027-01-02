"""
The MIT License (MIT)

Copyright (c) 2015-present Rapptz

Permission is hereby granted, free of charge, to any person obtaining a
copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations


import asyncio
import collections
import collections.abc
import contextlib
import contextvars
import inspect
import importlib.util
import itertools
import sys
import logging
import types
from typing import (
    Any,
    Callable,
    Iterator,
    Mapping,
    List,
    Dict,
    NoReturn,
    TYPE_CHECKING,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    Type,
    Union,
    Iterable,
    Collection,
    overload,
)

import discord
from discord import app_commands
from discord.utils import MISSING, _iscoroutinefunction, _is_submodule

from .core import Group, GroupMixin
from .view import StringView
from .context import Context
from . import errors
from .help import HelpCommand, DefaultHelpCommand
from .cog import Cog
from .hybrid import hybrid_command, hybrid_group, HybridCommand, HybridGroup

if TYPE_CHECKING:
    from typing_extensions import Self, Unpack

    import importlib.machinery

    from discord.message import Message
    from discord.interactions import Interaction
    from discord.abc import User, Snowflake
    from ._types import (
        _Bot,
        BotT,
        UserCheck,
        CoroFunc,
        ContextT,
        MaybeAwaitableFunc,
    )
    from .cog import _Limits
    from .cooldowns import CooldownMapping, MaxConcurrency
    from .core import Command
    from .hybrid import CommandCallback, ContextT, P, _HybridCommandDecoratorKwargs, _HybridGroupDecoratorKwargs
    from discord.client import _ClientOptions
    from discord.shard import _AutoShardedClientOptions

    _Prefix = Union[Iterable[str], str]
    _PrefixCallable = MaybeAwaitableFunc[[BotT, Message], _Prefix]
    PrefixType = Union[_Prefix, _PrefixCallable[BotT]]

    # The names that each text command is registered with, and the name, guild and object of its slash halves
    _Places = Dict[Command[Any, ..., Any], Tuple[List[str], List[Tuple[str, Optional[discord.Object], Any]]]]

    class _BotOptions(_ClientOptions, total=False):
        owner_id: Optional[int]
        owner_ids: Optional[Collection[int]]
        strip_after_prefix: bool
        case_insensitive: bool

    class _AutoShardedBotOptions(_AutoShardedClientOptions, _BotOptions): ...


__all__ = (
    'when_mentioned',
    'when_mentioned_or',
    'Bot',
    'AutoShardedBot',
)

T = TypeVar('T')
CFT = TypeVar('CFT', bound='CoroFunc')

_log = logging.getLogger(__name__)

# The extension that reload_extension is calling load_extension for, which may use the name although it is busy.
# A context variable, since subclasses can override load_extension and do other things before they call it.
_reloading: contextvars.ContextVar[Optional[Tuple[Any, str]]] = contextvars.ContextVar(
    'discord_ext_commands_reloading', default=None
)

# The task that runs a step of a _CleanUp, and how often it was cancelled before. For operations inside of the step.
_cancelled_before: contextvars.ContextVar[Tuple[Any, int]] = contextvars.ContextVar(
    'discord_ext_commands_cancelled_before', default=(None, 0)
)


# What BotBase.__busy_extensions has for the load or reload that this code runs in. Tasks that setup has started have a copy
_operation: contextvars.ContextVar[Any] = contextvars.ContextVar('discord_ext_commands_operation', default=None)


@contextlib.contextmanager
def _set_variable(variable: contextvars.ContextVar[Any], value: Any) -> Iterator[None]:
    token = variable.set(value)
    try:
        yield
    finally:
        # Not possible when Python closes a task that never ended, since that happens in another context
        with contextlib.suppress(ValueError):
            variable.reset(token)


# Some groups, each with its _get_tables and a copy of each
_Subcommands = List[Tuple[GroupMixin[Any], List[Tuple[Dict[str, Any], Dict[str, Any]]]]]


def _get_tables(group: GroupMixin[Any]) -> List[Dict[str, Any]]:
    # The dictionaries with the subcommands, also those of the slash half. Command.update can replace them.
    tables: List[Dict[str, Any]] = [group.all_commands]
    if isinstance(group, HybridGroup) and group.app_command:
        tables.append(group.app_command._children)
    return tables


def _copy_subcommands(group: GroupMixin[Any]) -> _Subcommands:
    # Includes the groups inside of the group
    copies: _Subcommands = [(group, [(table, dict(table)) for table in _get_tables(group)])]
    for command in group.commands:
        if isinstance(command, GroupMixin):
            copies.extend(_copy_subcommands(command))
    return copies


def _raise(error: BaseException) -> NoReturn:
    # Raises an error that was caught before. If something else is being handled, then Python would
    # replace the context, and with it the error that caused this one.
    context = error.__context__
    try:
        raise error
    finally:
        error.__context__ = context


class _CleanUp:
    """Runs steps of user code that all have to happen, although each of them can raise or be cancelled.

    A cancellation ends the step that is running, and the next ones still run. After a second one
    nobody wants to wait any more: each step that is left is cancelled where it first has to wait.
    """

    __slots__ = ('error', '_cancellations', '_before')

    def __init__(self) -> None:
        # What to raise in the end: a cancellation, or else the first error
        self.error: Optional[BaseException] = None
        current: Any = asyncio.current_task()
        task, cancellations = _cancelled_before.get()
        self._cancellations: int = cancellations if task is current else 0
        # The cancellations that asyncio counts too, but that the caller has caught before
        self._before: int = current.cancelling() - self._cancellations if hasattr(current, 'cancelling') else 0

    async def run(self, func: Callable[..., Any], *args: Any, ignore_errors: bool = False) -> bool:
        """Returns whether the step has ended without an error."""
        task: Any = asyncio.current_task()
        cancellations = self._cancellations
        if cancellations and hasattr(task, 'cancelling'):
            # More exact (Python 3.11+), since a step can also raise CancelledError without being cancelled
            cancellations = task.cancelling() - self._before
        interrupted = False

        def interrupt() -> None:
            nonlocal interrupted
            interrupted = True
            task.cancel()

        # This runs as soon as the step waits, and never if it doesn't
        handle = asyncio.get_running_loop().call_soon(interrupt) if cancellations > 1 else None
        try:
            with _set_variable(_cancelled_before, (task, cancellations)):
                await func(*args)
            return True
        except asyncio.CancelledError as e:
            self._cancellations += 1
            if not self.cancelled:
                self.error = e
        except Exception as e:
            if self.error is None and not ignore_errors:
                self.error = e
        finally:
            if handle is not None:
                handle.cancel()
            if interrupted and hasattr(task, 'uncancel'):
                task.uncancel()
        return False

    @contextlib.contextmanager
    def step(self) -> Iterator[None]:
        """For a step that never waits."""
        try:
            yield
        except Exception as e:
            if self.error is None:
                self.error = e

    @property
    def cancelled(self) -> bool:
        return isinstance(self.error, asyncio.CancelledError)

    def finish(self) -> None:
        if self.error is not None:
            _raise(self.error)


class _HelpEntry:
    """Somebody has set the help command of a bot, which can also be None. See BotBase._help_record."""

    __slots__ = ('help_command', 'extension', 'owners', 'away', 'hidden', 'number', 'names', 'home')

    def __init__(self, help_command: Optional[HelpCommand], extension: Optional[str], number: int) -> None:
        self.help_command: Optional[HelpCommand] = help_command
        # Whose load or reload has set it, unless that was the main program
        self.extension: Optional[str] = extension
        # The extensions that it goes with: that one, and those that had its class at that time
        self.owners: Set[str] = set() if extension is None else {extension}
        # Those of them whose version from then is unloaded by a reload, which can still fail and bring it back
        self.away: Set[str] = set()
        # From when such an old version has lost its cogs and commands
        self.hidden: bool = False
        self.number: int = number
        # Where the help command was when another one replaced it: the names that the bot had it under, and its cog.
        # The cog by name if the bot has it, since a roll-back adds a new one
        self.names: List[str] = []
        self.home: Union[Cog, str, None] = None


def when_mentioned(bot: _Bot, msg: Message, /) -> List[str]:
    """A callable that implements a command prefix equivalent to being mentioned.

    These are meant to be passed into the :attr:`.Bot.command_prefix` attribute.

        .. versionchanged:: 2.0

            ``bot`` and ``msg`` parameters are now positional-only.
    """
    # bot.user will never be None when this is called
    return [f'<@{bot.user.id}> ', f'<@!{bot.user.id}> ']  # type: ignore


def when_mentioned_or(*prefixes: str) -> Callable[[_Bot, Message], List[str]]:
    """A callable that implements when mentioned or other prefixes provided.

    These are meant to be passed into the :attr:`.Bot.command_prefix` attribute.

    Example
    --------

    .. code-block:: python3

        bot = commands.Bot(command_prefix=commands.when_mentioned_or('!'))


    .. note::

        This callable returns another callable, so if this is done inside a custom
        callable, you must call the returned callable, for example:

        .. code-block:: python3

            async def get_prefix(bot, message):
                extras = await prefixes_for(message.guild) # returns a list
                return commands.when_mentioned_or(*extras)(bot, message)


    See Also
    ----------
    :func:`.when_mentioned`
    """

    def inner(bot, msg):
        r = list(prefixes)
        r = when_mentioned(bot, msg) + r
        return r

    return inner


class _DefaultRepr:
    def __repr__(self):
        return '<default-help-command>'


_default: Any = _DefaultRepr()


class BotBase(GroupMixin[None]):
    def __init__(
        self,
        command_prefix: PrefixType[BotT],
        *,
        help_command: Optional[HelpCommand] = _default,
        tree_cls: Type[app_commands.CommandTree[Any]] = app_commands.CommandTree,
        description: Optional[str] = None,
        allowed_contexts: app_commands.AppCommandContext = MISSING,
        allowed_installs: app_commands.AppInstallationType = MISSING,
        intents: discord.Intents,
        **options: Unpack[_BotOptions],
    ) -> None:
        super().__init__(intents=intents, **options)
        self.command_prefix: PrefixType[BotT] = command_prefix  # type: ignore
        self.extra_events: Dict[str, List[CoroFunc]] = {}
        # Self doesn't have the ClientT bound, but since this is a mixin it technically does
        self.__tree: app_commands.CommandTree[Self] = tree_cls(self)  # type: ignore
        if allowed_contexts is not MISSING:
            self.__tree.allowed_contexts = allowed_contexts
        if allowed_installs is not MISSING:
            self.__tree.allowed_installs = allowed_installs

        self.__cogs: Dict[str, Cog] = {}
        self.__extensions: Dict[str, types.ModuleType] = {}
        self.__places: _Places = {}
        # The names that add_cog, or an extension operation, is busy with
        self.__busy_cogs: Set[str] = set()
        self.__busy_extensions: Dict[str, object] = {}
        # The limits of the cogs in extensions that are being rolled back, by class and name
        self.__old_limits: Dict[Tuple[Type[Cog], str], _Limits] = {}
        # Those of their help commands, by extension and class
        self.__old_help_limits: Dict[
            Tuple[Optional[str], Type[HelpCommand]], Tuple[CooldownMapping[Any], Optional[MaxConcurrency]]
        ] = {}
        # The bot has the help command that was set last, of those whose extensions are all still there. And a roll-back counts
        # as if the extension had never been away: what the old setup sets has the number that setup had the first time.
        # Which extensions these are is decided when it is set. A class that the main program has imported and used before its
        # extension was loaded is from another copy of the module, and stays
        self._help_record: List[_HelpEntry] = []
        self._help_numbers: Iterator[int] = itertools.count(1)
        # Those numbers by extension: when its setup has last set one, or else when it began
        self.__help_turns: Dict[str, int] = {}
        # What a reload is doing with the old version of an extension, if that is running: 'unload' or 'roll-back'
        self.__reload_steps: Dict[str, str] = {}
        self._checks: List[UserCheck] = []
        self._check_once: List[UserCheck] = []
        self._before_invoke: Optional[CoroFunc] = None
        self._after_invoke: Optional[CoroFunc] = None
        self._help_command: Optional[HelpCommand] = None
        self.description: str = inspect.cleandoc(description) if description else ''
        self.owner_id: Optional[int] = options.get('owner_id')
        self.owner_ids: Optional[Collection[int]] = options.get('owner_ids', set())
        self.strip_after_prefix: bool = options.get('strip_after_prefix', False)

        if self.owner_id and self.owner_ids:
            raise TypeError('Both owner_id and owner_ids are set.')

        if self.owner_ids and not isinstance(self.owner_ids, collections.abc.Collection):
            raise TypeError(f'owner_ids must be a collection not {self.owner_ids.__class__.__name__}')

        if help_command is _default:
            self.help_command = DefaultHelpCommand()
        else:
            self.help_command = help_command

    # internal helpers

    async def _async_setup_hook(self) -> None:
        # self/super() resolves to Client/AutoShardedClient
        await super()._async_setup_hook()  # type: ignore
        prefix = self.command_prefix

        # This has to be here because for the default logging set up to capture
        # the logging calls, they have to come after the `Client.run` call.
        # The best place to do this is in an async init scenario
        if not self.intents.message_content:  # type: ignore
            trigger_warning = (
                (callable(prefix) and prefix is not when_mentioned)
                or isinstance(prefix, str)
                or (isinstance(prefix, collections.abc.Iterable) and len(list(prefix)) >= 1)
            )
            if trigger_warning:
                _log.warning('Privileged message content intent is missing, commands may not work as expected.')

    def dispatch(self, event_name: str, /, *args: Any, **kwargs: Any) -> None:
        # super() will resolve to Client
        super().dispatch(event_name, *args, **kwargs)  # type: ignore
        ev = 'on_' + event_name
        if ev in self.extra_events:
            # With asyncio.eager_task_factory a listener starts here, and can remove itself
            for event in tuple(self.extra_events[ev]):
                self._schedule_event(event, ev, *args, **kwargs)  # type: ignore

    @discord.utils.copy_doc(discord.Client.close)
    async def close(self) -> None:
        # A second call doesn't wait for what this one unloads. So the bot can be closed, cleared and started again until
        # this goes on, and then the rest isn't ours any more.
        closing = self._closing  # type: ignore
        for extension in tuple(self.__extensions):
            if closing is not self._closing:  # type: ignore
                return
            try:
                await self.unload_extension(extension)
            except Exception:
                pass

        for cog in tuple(self.__cogs):
            if closing is not self._closing:  # type: ignore
                return
            try:
                await self.remove_cog(cog)
            except Exception:
                pass

        if closing is self._closing:  # type: ignore
            await super().close()  # type: ignore

    # GroupMixin overrides

    @discord.utils.copy_doc(GroupMixin.add_command)
    def add_command(self, command: Command[Any, ..., Any], /) -> None:
        super().add_command(command)
        if isinstance(command, (HybridCommand, HybridGroup)) and command.app_command:
            # If a cog is also inheriting from app_commands.Group then it'll also
            # add the hybrid commands as text commands, which would recursively add the
            # hybrid commands as slash commands. This check just terminates that recursion
            # from happening
            if command.cog is None or not command.cog.__cog_is_app_commands_group__:
                try:
                    self.tree.add_command(command.app_command)
                except Exception:
                    super().remove_command(command.name)
                    raise

    @discord.utils.copy_doc(GroupMixin.remove_command)
    def remove_command(self, name: str, /) -> Optional[Command[Any, ..., Any]]:
        cmd: Optional[Command[Any, ..., Any]] = super().remove_command(name)
        if isinstance(cmd, (HybridCommand, HybridGroup)):
            names, slash_halves = (self.__places if cmd in self.__places else self._find_places((cmd,)))[cmd]
            # If only an alias was removed then the command is still there, and keeps its slash half
            gone = all(self.all_commands.get(key) is not cmd for key in names)
            for key, guild, app_command in slash_halves:
                if (gone or key == name) and self.__tree.get_command(key, guild=guild) is app_command:
                    self.__tree.remove_command(key, guild=guild)

        return cmd

    def _find_places(self, commands: Collection[Command[Any, ..., Any]]) -> _Places:
        names: Dict[Command[Any, ..., Any], List[str]] = {command: [] for command in commands}
        for name, command in self.all_commands.items():
            if command in names:
                names[command].append(name)
        hybrids = self.__tree._find_hybrids(cmd for cmd in commands if isinstance(cmd, (HybridCommand, HybridGroup)))
        return {command: (names[command], hybrids.get(command, [])) for command in commands}

    def _remove_commands(self, commands: Collection[Command[Any, ..., Any]]) -> None:
        # Removes these commands, but no others with the same names. Command.update can have changed the name and
        # aliases of a command, but not the names that the bot knows it by.
        # A bot can have thousands of commands, so remove_command uses what was found here instead of looking again.
        # They are all removed, also if an override of remove_command fails. Its first error is raised after that.
        error: Optional[Exception] = None
        self.__places = self._find_places(commands)
        try:
            for command in commands:
                # The first remove_command is enough, unless the names have changed
                for name in (command.name, *self.__places[command][0]):
                    if self.all_commands.get(name) is command:
                        try:
                            self.remove_command(name)
                        except Exception as e:
                            if error is None:
                                error = e
                            if self.all_commands.get(name) is command:
                                # it has failed before it called this
                                BotBase.remove_command(self, name)
        finally:
            self.__places = {}
        if error is not None:
            _raise(error)

    def hybrid_command(
        self,
        name: Union[str, app_commands.locale_str] = MISSING,
        with_app_command: bool = True,
        *args: Any,
        **kwargs: Unpack[_HybridCommandDecoratorKwargs],  # type: ignore # name, with_app_command
    ) -> Callable[[CommandCallback[Any, ContextT, P, T]], HybridCommand[Any, P, T]]:
        """A shortcut decorator that invokes :func:`~discord.ext.commands.hybrid_command` and adds it to
        the internal command list via :meth:`add_command`.

        Returns
        --------
        Callable[..., :class:`HybridCommand`]
            A decorator that converts the provided method into a Command, adds it to the bot, then returns it.
        """

        def decorator(func: CommandCallback[Any, ContextT, P, T]):
            kwargs.setdefault('parent', self)  # type: ignore # parent is not for the user to set
            result = hybrid_command(name=name, *args, with_app_command=with_app_command, **kwargs)(func)  # type: ignore # name, with_app_command
            self.add_command(result)
            return result

        return decorator

    def hybrid_group(
        self,
        name: Union[str, app_commands.locale_str] = MISSING,
        with_app_command: bool = True,
        *args: Any,
        **kwargs: Unpack[_HybridGroupDecoratorKwargs],  # type: ignore # name, with_app_command
    ) -> Callable[[CommandCallback[Any, ContextT, P, T]], HybridGroup[Any, P, T]]:
        """A shortcut decorator that invokes :func:`~discord.ext.commands.hybrid_group` and adds it to
        the internal command list via :meth:`add_command`.

        Returns
        --------
        Callable[..., :class:`HybridGroup`]
            A decorator that converts the provided method into a Group, adds it to the bot, then returns it.
        """

        def decorator(func: CommandCallback[Any, ContextT, P, T]):
            kwargs.setdefault('parent', self)  # type: ignore # parent is not for the user to set
            result = hybrid_group(name=name, *args, with_app_command=with_app_command, **kwargs)(func)  # type: ignore # name, with_app_command
            self.add_command(result)
            return result

        return decorator

    # Error handler

    async def on_command_error(self, context: Context[BotT], exception: errors.CommandError, /) -> None:
        """|coro|

        The default command error handler provided by the bot.

        By default this logs to the library logger, however it could be
        overridden to have a different implementation.

        This only fires if you do not specify any listeners for command error.

        .. versionchanged:: 2.0

            ``context`` and ``exception`` parameters are now positional-only.
            Instead of writing to ``sys.stderr`` this now uses the library logger.
        """
        if self.extra_events.get('on_command_error', None):
            return

        command = context.command
        if command and command.has_error_handler():
            return

        cog = context.cog
        if cog and cog.has_error_handler():
            return

        _log.error('Ignoring exception in command %s', command, exc_info=exception)

    # global check registration

    def check(self, func: T, /) -> T:
        r"""A decorator that adds a global check to the bot.

        A global check is similar to a :func:`.check` that is applied
        on a per command basis except it is run before any command checks
        have been verified and applies to every command the bot has.

        .. note::

            This function can either be a regular function or a coroutine.

        Similar to a command :func:`.check`\, this takes a single parameter
        of type :class:`.Context` and can only raise exceptions inherited from
        :exc:`.CommandError`.

        Example
        ---------

        .. code-block:: python3

            @bot.check
            def check_commands(ctx):
                return ctx.command.qualified_name in allowed_commands

        .. versionchanged:: 2.0

            ``func`` parameter is now positional-only.
        """
        # T was used instead of Check to ensure the type matches on return
        self.add_check(func)  # type: ignore
        return func

    def add_check(self, func: UserCheck[ContextT], /, *, call_once: bool = False) -> None:
        """Adds a global check to the bot.

        This is the non-decorator interface to :meth:`.check`
        and :meth:`.check_once`.

        .. versionchanged:: 2.0

            ``func`` parameter is now positional-only.

        .. seealso:: The :func:`~discord.ext.commands.check` decorator

        Parameters
        -----------
        func
            The function that was used as a global check.
        call_once: :class:`bool`
            If the function should only be called once per
            :meth:`.invoke` call.
        """

        if call_once:
            self._check_once.append(func)
        else:
            self._checks.append(func)

    def remove_check(self, func: UserCheck[ContextT], /, *, call_once: bool = False) -> None:
        """Removes a global check from the bot.

        This function is idempotent and will not raise an exception
        if the function is not in the global checks.

        If a use of a command is going through these checks at the moment, then
        the removed one can still run for it.

        .. versionchanged:: 2.0

            ``func`` parameter is now positional-only.

        Parameters
        -----------
        func
            The function to remove from the global checks.
        call_once: :class:`bool`
            If the function was added with ``call_once=True`` in
            the :meth:`.Bot.add_check` call or using :meth:`.check_once`.
        """
        l = self._check_once if call_once else self._checks

        try:
            l.remove(func)
        except ValueError:
            pass

    def check_once(self, func: CFT, /) -> CFT:
        r"""A decorator that adds a "call once" global check to the bot.

        Unlike regular global checks, this one is called only once
        per :meth:`.invoke` call.

        Regular global checks are called whenever a command is called
        or :meth:`.Command.can_run` is called. This type of check
        bypasses that and ensures that it's called only once, even inside
        the default help command.

        .. note::

            When using this function the :class:`.Context` sent to a group subcommand
            may only parse the parent command and not the subcommands due to it
            being invoked once per :meth:`.Bot.invoke` call.

        .. note::

            This function can either be a regular function or a coroutine.

        Similar to a command :func:`.check`\, this takes a single parameter
        of type :class:`.Context` and can only raise exceptions inherited from
        :exc:`.CommandError`.

        Example
        ---------

        .. code-block:: python3

            @bot.check_once
            def whitelist(ctx):
                return ctx.message.author.id in my_whitelist

        .. versionchanged:: 2.0

            ``func`` parameter is now positional-only.

        """
        self.add_check(func, call_once=True)
        return func

    async def can_run(self, ctx: Context[BotT], /, *, call_once: bool = False) -> bool:
        data = self._check_once if call_once else self._checks

        if len(data) == 0:
            return True

        # A check can be removed while another one runs, for example with its cog, and none may be skipped because of that
        return await discord.utils.async_all(f(ctx) for f in tuple(data))  # type: ignore

    async def is_owner(self, user: User, /) -> bool:
        """|coro|

        Checks if a :class:`~discord.User` or :class:`~discord.Member` is the owner of
        this bot.

        If an :attr:`owner_id` is not set, it is fetched automatically
        through the use of :meth:`~.Bot.application_info`.

        .. versionchanged:: 1.3
            The function also checks if the application is team-owned if
            :attr:`owner_ids` is not set.

        .. versionchanged:: 2.0

            ``user`` parameter is now positional-only.

        .. versionchanged:: 2.4

            This function now respects the team member roles if the bot is team-owned.
            In order to be considered an owner, they must be either an admin or
            a developer.

        Parameters
        -----------
        user: :class:`.abc.User`
            The user to check for.

        Returns
        --------
        :class:`bool`
            Whether the user is the owner.
        """

        if self.owner_id:
            return user.id == self.owner_id
        elif self.owner_ids:
            return user.id in self.owner_ids
        else:
            app: discord.AppInfo = await self.application_info()  # type: ignore
            if app.team:
                self.owner_ids = ids = {
                    m.id
                    for m in app.team.members
                    if m.role in (discord.TeamMemberRole.admin, discord.TeamMemberRole.developer)
                }
                return user.id in ids
            else:
                self.owner_id = owner_id = app.owner.id
                return user.id == owner_id

    def before_invoke(self, coro: CFT, /) -> CFT:
        """A decorator that registers a coroutine as a pre-invoke hook.

        A pre-invoke hook is called directly before the command is
        called. This makes it a useful function to set up database
        connections or any type of set up required.

        This pre-invoke hook takes a sole parameter, a :class:`.Context`.

        .. note::

            The :meth:`~.Bot.before_invoke` and :meth:`~.Bot.after_invoke` hooks are
            only called if all checks and argument parsing procedures pass
            without error. If any check or argument parsing procedures fail
            then the hooks are not called.

        .. versionchanged:: 2.0

            ``coro`` parameter is now positional-only.

        Parameters
        -----------
        coro: :ref:`coroutine <coroutine>`
            The coroutine to register as the pre-invoke hook.

        Raises
        -------
        TypeError
            The coroutine passed is not actually a coroutine.
        """
        if not _iscoroutinefunction(coro):
            raise TypeError('The pre-invoke hook must be a coroutine.')

        self._before_invoke = coro
        return coro

    def after_invoke(self, coro: CFT, /) -> CFT:
        r"""A decorator that registers a coroutine as a post-invoke hook.

        A post-invoke hook is called directly after the command is
        called. This makes it a useful function to clean-up database
        connections or any type of clean up required.

        This post-invoke hook takes a sole parameter, a :class:`.Context`.

        .. note::

            Similar to :meth:`~.Bot.before_invoke`\, this is not called unless
            checks and argument parsing procedures succeed. This hook is,
            however, **always** called regardless of the internal command
            callback raising an error (i.e. :exc:`.CommandInvokeError`\).
            This makes it ideal for clean-up scenarios.

        .. versionchanged:: 2.0

            ``coro`` parameter is now positional-only.

        Parameters
        -----------
        coro: :ref:`coroutine <coroutine>`
            The coroutine to register as the post-invoke hook.

        Raises
        -------
        TypeError
            The coroutine passed is not actually a coroutine.
        """
        if not _iscoroutinefunction(coro):
            raise TypeError('The post-invoke hook must be a coroutine.')

        self._after_invoke = coro
        return coro

    # listener registration

    def add_listener(self, func: CoroFunc, /, name: str = MISSING) -> None:
        """The non decorator alternative to :meth:`.listen`.

        .. versionchanged:: 2.0

            ``func`` parameter is now positional-only.

        Parameters
        -----------
        func: :ref:`coroutine <coroutine>`
            The function to call.
        name: :class:`str`
            The name of the event to listen for. Defaults to ``func.__name__``.

        Example
        --------

        .. code-block:: python3

            async def on_ready(): pass
            async def my_message(message): pass

            bot.add_listener(on_ready)
            bot.add_listener(my_message, 'on_message')

        """
        name = func.__name__ if name is MISSING else name

        if not _iscoroutinefunction(func):
            raise TypeError('Listeners must be coroutines')

        if name in self.extra_events:
            self.extra_events[name].append(func)
        else:
            self.extra_events[name] = [func]

    def remove_listener(self, func: CoroFunc, /, name: str = MISSING) -> None:
        """Removes a listener from the pool of listeners.

        .. versionchanged:: 2.0

            ``func`` parameter is now positional-only.

        Parameters
        -----------
        func
            The function that was used as a listener to remove.
        name: :class:`str`
            The name of the event we want to remove. Defaults to
            ``func.__name__``.
        """

        name = func.__name__ if name is MISSING else name

        if name in self.extra_events:
            try:
                self.extra_events[name].remove(func)
            except ValueError:
                pass

    def listen(self, name: str = MISSING) -> Callable[[CFT], CFT]:
        """A decorator that registers another function as an external
        event listener. Basically this allows you to listen to multiple
        events from different places e.g. such as :func:`.on_ready`

        The functions being listened to must be a :ref:`coroutine <coroutine>`.

        Example
        --------

        .. code-block:: python3

            @bot.listen()
            async def on_message(message):
                print('one')

            # in some other file...

            @bot.listen('on_message')
            async def my_message(message):
                print('two')

        Would print one and two in an unspecified order.

        Raises
        -------
        TypeError
            The function being listened to is not a coroutine.
        """

        def decorator(func: CFT) -> CFT:
            self.add_listener(func, name)
            return func

        return decorator

    # cogs

    async def add_cog(
        self,
        cog: Cog,
        /,
        *,
        override: bool = False,
        guild: Optional[Snowflake] = MISSING,
        guilds: Sequence[Snowflake] = MISSING,
    ) -> None:
        """|coro|

        Adds a "cog" to the bot.

        A cog is a class that has its own event listeners and commands.

        If the cog is a :class:`.app_commands.Group` then it is added to
        the bot's :class:`~discord.app_commands.CommandTree` as well.

        .. note::

            Exceptions raised inside a :class:`.Cog`'s :meth:`~.Cog.cog_load` method will be
            propagated to the caller.

        .. versionchanged:: 2.0

            :exc:`.ClientException` is raised when a cog with the same name
            is already loaded.

        .. versionchanged:: 2.0

            ``cog`` parameter is now positional-only.

        .. versionchanged:: 2.0

            This method is now a :term:`coroutine`.

        Parameters
        -----------
        cog: :class:`.Cog`
            The cog to register to the bot.
        override: :class:`bool`
            If a previously loaded cog with the same name should be ejected
            instead of raising an error.

            .. versionadded:: 2.0
        guild: Optional[:class:`~discord.abc.Snowflake`]
            If the cog is an application command group, then this would be the
            guild where the cog group would be added to. If not given then
            it becomes a global command instead.

            .. versionadded:: 2.0
        guilds: List[:class:`~discord.abc.Snowflake`]
            If the cog is an application command group, then this would be the
            guilds where the cog group would be added to. If not given then
            it becomes a global command instead. Cannot be mixed with
            ``guild``.

            .. versionadded:: 2.0

        Raises
        -------
        TypeError
            The cog does not inherit from :class:`.Cog`.
        CommandError
            An error happened during loading.
        ClientException
            A cog with the same name is already loaded or is being loaded.
        """

        if not isinstance(cog, Cog):
            raise TypeError('cogs must derive from Cog')
        if guild is not MISSING and guilds is not MISSING:
            raise TypeError('cannot mix guild and guilds keyword arguments')

        cog_name = cog.__cog_name__
        existing = self.__cogs.get(cog_name)

        if cog_name in self.__busy_cogs:
            raise discord.ClientException(f'Cog named {cog_name!r} is already being loaded')
        if existing is not None and not override:
            raise discord.ClientException(f'Cog named {cog_name!r} already loaded')

        self.__busy_cogs.add(cog_name)
        try:
            if existing is not None:
                await self.remove_cog(cog_name, guild=guild, guilds=guilds)

            limits = self.__old_limits.get((type(cog), cog_name))
            if limits is not None:
                cog._set_limits(limits)

            cog = await cog._inject(self, override=override, guild=guild, guilds=guilds)
            self.__cogs[cog_name] = cog
        finally:
            self.__busy_cogs.discard(cog_name)

    def get_cog(self, name: str, /) -> Optional[Cog]:
        """Gets the cog instance requested.

        If the cog is not found, ``None`` is returned instead.

        .. versionchanged:: 2.0

            ``name`` parameter is now positional-only.

        Parameters
        -----------
        name: :class:`str`
            The name of the cog you are requesting.
            This is equivalent to the name passed via keyword
            argument in class creation or the class name if unspecified.

        Returns
        --------
        Optional[:class:`Cog`]
            The cog that was requested. If not found, returns ``None``.
        """
        return self.__cogs.get(name)

    async def remove_cog(
        self,
        name: str,
        /,
        *,
        guild: Optional[Snowflake] = MISSING,
        guilds: Sequence[Snowflake] = MISSING,
    ) -> Optional[Cog]:
        """|coro|

        Removes a cog from the bot and returns it.

        All registered commands and event listeners that the
        cog has registered will be removed as well.

        If no cog is found then this method has no effect.

        .. versionchanged:: 2.0

            ``name`` parameter is now positional-only.

        .. versionchanged:: 2.0

            This method is now a :term:`coroutine`.

        Parameters
        -----------
        name: :class:`str`
            The name of the cog to remove.
        guild: Optional[:class:`~discord.abc.Snowflake`]
            If the cog is an application command group, then this would be the
            guild where the cog group would be removed from. If not given then
            a global command is removed instead instead.

            .. versionadded:: 2.0
        guilds: List[:class:`~discord.abc.Snowflake`]
            If the cog is an application command group, then this would be the
            guilds where the cog group would be removed from. If not given then
            a global command is removed instead instead. Cannot be mixed with
            ``guild``.

            .. versionadded:: 2.0

        Returns
        -------
        Optional[:class:`.Cog`]
             The cog that was removed. ``None`` if not found.
        """

        if guild is not MISSING and guilds is not MISSING:
            raise TypeError('cannot mix guild and guilds keyword arguments')

        cog = self.__cogs.pop(name, None)
        if cog is None:
            return

        help_command = self._help_command
        if help_command and help_command.cog is cog:
            help_command.cog = None

        await cog._eject(self, guild=guild, guilds=guilds)

        return cog

    @property
    def cogs(self) -> Mapping[str, Cog]:
        """Mapping[:class:`str`, :class:`Cog`]: A read-only mapping of cog name to cog."""
        return types.MappingProxyType(self.__cogs)

    # extensions

    @contextlib.contextmanager
    def _reserve_extension(self, name: str, error: Type[errors.ExtensionError], *, can_fail: bool = False) -> Iterator[None]:
        # Two operations on one extension would undo each other's work. The second one is refused, since
        # waiting for the first can take forever: it runs user code, which can even be what called us.
        if name in self.__busy_extensions:
            exc = error(name=name)
            message = f'Extension {name!r} is still being loaded, unloaded or reloaded.'
            errors.ExtensionError.__init__(exc, message, name=name)
            raise exc

        operation = self.__busy_extensions[name] = object()
        try:
            # A help command that the operation sets goes away if it fails. But one from an unload is there to stay
            with _set_variable(_operation, operation if can_fail else _operation.get()):
                yield
        finally:
            self.__busy_extensions.pop(name, None)
            self._forget_help_entries(name)

    def _owns_module(self, name: str, module: Optional[str]) -> bool:
        # An extension owns its submodules, except those that belong to an extension nested in it
        if module is None or not _is_submodule(name, module):
            return False
        return not any(
            other != name and _is_submodule(name, other) and _is_submodule(other, module)
            for other in (*self.__extensions, *self.__busy_extensions)
        )

    def _get_modules(self, name: str) -> Dict[str, types.ModuleType]:
        return {key: module for key, module in list(sys.modules.items()) if self._owns_module(name, key)}

    def _restore_modules(
        self, name: str, modules: Dict[str, types.ModuleType], attributes: Mapping[str, Set[str]] = {}
    ) -> None:
        for key in self._get_modules(name):
            del sys.modules[key]
        sys.modules.update({key: module for key, module in modules.items() if self._owns_module(name, key)})

        # An import also makes a module an attribute of its package, and "from package import module" looks there first.
        # So packages that stay may not keep the modules that have just been removed.
        for key, before in attributes.items():
            package = vars(modules[key])
            for attribute in package.keys() - before:
                module, submodule = package[attribute], f'{key}.{attribute}'
                if getattr(module, '__name__', None) == submodule and sys.modules.get(submodule) is not module:
                    del package[attribute]

    async def _remove_module_references(self, name: str, clean_up: _CleanUp) -> _Subcommands:
        # find all references to the module
        # remove the cogs registered from the module
        for cogname, cog in self.__cogs.copy().items():
            # the name can belong to another cog by now
            if self._owns_module(name, cog.__module__) and self.__cogs.get(cogname) is cog:
                if not await clean_up.run(self.remove_cog, cogname) and self.__cogs.get(cogname) is cog:
                    # an override has failed before it called this
                    await clean_up.run(BotBase.remove_cog, self, cogname)

        # remove all the commands from the module
        subcommands: _Subcommands = []
        owned = {cmd: None for cmd in self.all_commands.values() if self._owns_module(name, cmd.module)}
        if self._help_command is not None:
            owned.pop(self._help_command._command_impl, None)
        with clean_up.step():
            self._remove_commands(owned)
        for cmd in owned:
            if isinstance(cmd, GroupMixin):
                # a roll-back adds the same group again. It has to be empty then, since setup may fill it
                with clean_up.step():
                    subcommands.extend(_copy_subcommands(cmd))
                    cmd.recursively_remove_all_commands()

        # The help command comes after the commands, since one of them can have the name of the one that comes back
        with clean_up.step():
            self._remove_help_entries(name)

        # remove all the listeners from the module
        for event_list in self.extra_events.copy().values():
            remove = []
            for index, event in enumerate(event_list):
                if self._owns_module(name, event.__module__):
                    remove.append(index)

            for index in reversed(remove):
                del event_list[index]

        # remove all relevant application commands from the tree
        self.__tree._remove_with_module(lambda module: self._owns_module(name, module))
        return subcommands

    def _add_help_entry(self, help_command: Optional[HelpCommand], extension: Optional[str]) -> None:
        entry = _HelpEntry(help_command, extension, next(self._help_numbers))
        # Only the class counts, and not the callback, which can be from a base class in the library or in another extension
        module = type(help_command).__module__
        for name in (*self.__extensions, *self.__busy_extensions):
            if self._owns_module(name, module):
                (entry.away if self.__reload_steps.get(name) == 'unload' else entry.owners).add(name)
        if extension is not None:
            self.__help_turns[extension] = entry.number
            if self.__reload_steps.get(extension) == 'roll-back':
                # The old setup runs again. What it sets now replaces what it had set before
                self._help_record = [e for e in self._help_record if e.extension != extension or extension not in e.away]
        self._help_record.append(entry)
        self._tidy_help_record()

    def _tidy_help_record(self) -> None:
        # Keeps only those that the bot can still need. An entry is never the last one again if a later one stays as long,
        # and isn't hidden before it. One from a roll-back isn't later in the end
        record: List[_HelpEntry] = []
        for entry in reversed(sorted(self._help_record, key=lambda e: e.number)):
            for later in record:
                if later.owners <= entry.owners and later.away <= entry.away and later.hidden <= entry.hidden:
                    if later.extension is None or self.__reload_steps.get(later.extension) != 'roll-back':
                        break
            else:
                record.append(entry)
        self._help_record = record[::-1]

    def _remove_help_entries(self, name: str) -> None:
        self._remember_help_place(*self._get_help_place())
        if self.__reload_steps.get(name) == 'unload':
            # What the extension sets meanwhile is for the time after that, so it stays
            for entry in self._help_record:
                entry.hidden = entry.hidden or name in entry.away
        else:
            self._help_record = [entry for entry in self._help_record if name not in entry.owners]
        for entry in self._help_record:
            if isinstance(entry.home, Cog) and self._owns_module(name, entry.home.__module__):
                entry.home = None
        self._use_last_help_entry()

    def _forget_help_entries(self, name: str) -> None:
        # An operation on this extension has ended. Nothing brings a version from before it back any more
        loaded = name in self.__extensions
        if not loaded:
            self.__help_turns.pop(name, None)
        if any(name in entry.away or not loaded and name in entry.owners for entry in self._help_record):
            self._help_record = [entry for entry in self._help_record if name not in entry.away]
            if loaded:
                self._use_last_help_entry()
            else:
                self._remove_help_entries(name)

    def _send_help_entries_away(self, name: str) -> Dict[_HelpEntry, str]:
        # Before a reload. Returns the name of the cog that the help command is in, if that is one of the extension
        last, (_, home) = self._get_last_help_entry(), self._get_help_place()
        for entry in self._help_record:
            if name in entry.owners:
                entry.owners.remove(name)
                entry.away.add(name)
        if last is not None and isinstance(home, str) and self._owns_module(name, self.__cogs[home].__module__):
            return {last: home}
        return {}

    def _put_back_help_entries(self, name: str, turn: int) -> None:
        # The old setup has run again, so its extension counts as if it had never been away
        self._remember_help_place(*self._get_help_place())
        self.__help_turns[name] = turn
        for entry in self._help_record:
            if name in entry.away:
                entry.away.remove(name)
                entry.owners.add(name)
                entry.hidden = bool(entry.away)
            elif entry.extension == name:
                entry.number = turn
        self._tidy_help_record()
        self._use_last_help_entry()

    def _get_last_help_entry(self) -> Optional[_HelpEntry]:
        return next((entry for entry in reversed(self._help_record) if not entry.hidden), None)

    def _get_help_place(self) -> Tuple[List[str], Union[Cog, str, None]]:
        if self._help_command is None:
            return [], None
        command, cog = self._help_command._command_impl, self._help_command.cog
        names = [name for name, other in self.all_commands.items() if other is command]
        return names, cog.qualified_name if cog is not None and self.__cogs.get(cog.qualified_name) is cog else cog

    def _remember_help_place(self, names: List[str], home: Union[Cog, str, None]) -> None:
        # For when the help command comes back. The same one can have several entries: an extension can have set it again,
        # and then it has left the cog of the first one
        for entry in self._help_record:
            if entry.help_command is self._help_command:
                entry.names, entry.home = names, entry.home if home is None else home

    def _use_last_help_entry(self) -> None:
        entry = self._get_last_help_entry()
        if entry is None:
            # A subclass has a property of its own, and never calls ours
            return
        old, new = self._help_command, entry.help_command
        try:
            if old is not None and old is not new:
                old._command_impl._eject_cog()
                self._remove_commands([old._command_impl])
        finally:
            self._help_command = new
            if new is not None:
                if old is not new:
                    for name in entry.names:
                        if name not in self.all_commands:
                            self._add_name(name, new._command_impl)
                # It can also have stayed in the bot, and lost its cog
                if new.cog is None and entry.home is not None:
                    new.cog = self.__cogs.get(entry.home) if isinstance(entry.home, str) else entry.home
                entry.home = None

    async def _call_module_finalizers(self, lib: types.ModuleType, key: str, clean_up: _CleanUp) -> None:
        try:
            func = getattr(lib, 'teardown')
        except AttributeError:
            pass
        else:
            await clean_up.run(func, self, ignore_errors=True)
        finally:
            self.__extensions.pop(key, None)
            sys.modules.pop(key, None)
            self._restore_modules(lib.__name__, {})

    async def _unload_module(self, lib: types.ModuleType, key: str, clean_up: _CleanUp) -> _Subcommands:
        # Always leaves nothing behind. The caller has to raise the error in clean_up.
        # Returns what was in the command groups, for a roll-back.
        subcommands = await self._remove_module_references(lib.__name__, clean_up)
        await self._call_module_finalizers(lib, key, clean_up)
        return subcommands

    async def _load_from_module_spec(self, spec: importlib.machinery.ModuleSpec, key: str) -> None:
        # precondition: key not in self.__extensions
        self.__help_turns[key] = next(self._help_numbers)
        modules = self._get_modules(key)
        attributes = {name: set(vars(module)) for name, module in modules.items() if isinstance(module, types.ModuleType)}
        lib = importlib.util.module_from_spec(spec)
        sys.modules[key] = lib
        try:
            spec.loader.exec_module(lib)  # type: ignore
        except Exception as e:
            self._restore_modules(key, modules, attributes)
            raise errors.ExtensionFailed(key, e) from e

        try:
            setup = getattr(lib, 'setup')
        except AttributeError:
            self._restore_modules(key, modules, attributes)
            raise errors.NoEntryPointError(key)

        clean_up = _CleanUp()
        await clean_up.run(setup, self)
        if clean_up.error is None:
            self.__extensions[key] = lib
            return

        await self._unload_module(lib, key, clean_up)
        self._restore_modules(key, modules, attributes)
        if isinstance(clean_up.error, Exception):
            raise errors.ExtensionFailed(key, clean_up.error) from clean_up.error
        clean_up.finish()

    def _resolve_name(self, name: str, package: Optional[str]) -> str:
        try:
            return importlib.util.resolve_name(name, package)
        except ImportError:
            raise errors.ExtensionNotFound(name)

    async def load_extension(self, name: str, *, package: Optional[str] = None) -> None:
        """|coro|

        Loads an extension.

        An extension is a python module that contains commands, cogs, or
        listeners.

        An extension must have a global function, ``setup`` defined as
        the entry point on what to do when the extension is loaded. This entry
        point must have a single argument, the ``bot``.

        .. versionchanged:: 2.0

            This method is now a :term:`coroutine`.

        Parameters
        ------------
        name: :class:`str`
            The extension name to load. It must be dot separated like
            regular Python imports if accessing a sub-module. e.g.
            ``foo.test`` if you want to import ``foo/test.py``.
        package: Optional[:class:`str`]
            The package name to resolve relative imports with.
            This is required when loading an extension using a relative path, e.g ``.foo.test``.
            Defaults to ``None``.

            .. versionadded:: 1.7

        Raises
        --------
        ExtensionNotFound
            The extension could not be imported.
            This is also raised if the name of the extension could not
            be resolved using the provided ``package`` parameter.
        ExtensionAlreadyLoaded
            The extension is already loaded, or is being loaded, unloaded or reloaded.
        NoEntryPointError
            The extension does not have a setup function.
        ExtensionFailed
            The extension or its setup function had an execution error.
        """

        name = self._resolve_name(name, package)
        if _reloading.get() == (self, name):
            # reload_extension has reserved the name for us, but not for what setup does
            with _set_variable(_reloading, None):
                await self._find_and_load(name)
        else:
            with self._reserve_extension(name, errors.ExtensionAlreadyLoaded, can_fail=True):
                await self._find_and_load(name)

    async def _find_and_load(self, name: str) -> None:
        if name in self.__extensions:
            raise errors.ExtensionAlreadyLoaded(name)

        spec = importlib.util.find_spec(name)
        if spec is None:
            raise errors.ExtensionNotFound(name)

        await self._load_from_module_spec(spec, name)

    async def unload_extension(self, name: str, *, package: Optional[str] = None) -> None:
        """|coro|

        Unloads an extension.

        When the extension is unloaded, all commands, listeners, and cogs are
        removed from the bot and the module is un-imported.

        If the extension has set :attr:`help_command` in its ``setup``, or if that was set while the
        extension was loaded and has a class of it, then the bot has the help command from before
        that again. If it should have another one, set that in ``teardown``, with a class that
        isn't from the extension.

        This includes the submodules of the extension, except for those that were loaded as
        extensions themselves. Unload these separately, for example in ``teardown``.

        The extension can provide an optional global function, ``teardown``,
        to do miscellaneous clean-up if necessary. This function takes a single
        parameter, the ``bot``, similar to ``setup`` from
        :meth:`~.Bot.load_extension`.

        .. versionchanged:: 2.0

            This method is now a :term:`coroutine`.

        Parameters
        ------------
        name: :class:`str`
            The extension name to unload. It must be dot separated like
            regular Python imports if accessing a sub-module. e.g.
            ``foo.test`` if you want to import ``foo/test.py``.
        package: Optional[:class:`str`]
            The package name to resolve relative imports with.
            This is required when unloading an extension using a relative path, e.g ``.foo.test``.
            Defaults to ``None``.

            .. versionadded:: 1.7

        Raises
        -------
        ExtensionNotFound
            The name of the extension could not
            be resolved using the provided ``package`` parameter.
        ExtensionNotLoaded
            The extension was not loaded, or is being loaded, unloaded or reloaded.
        """

        name = self._resolve_name(name, package)
        with self._reserve_extension(name, errors.ExtensionNotLoaded):
            lib = self.__extensions.get(name)
            if lib is None:
                raise errors.ExtensionNotLoaded(name)

            clean_up = _CleanUp()
            await self._unload_module(lib, name, clean_up)
            clean_up.finish()

    async def reload_extension(self, name: str, *, package: Optional[str] = None) -> None:
        """|coro|

        Atomically reloads an extension.

        This replaces the extension with the same extension, only refreshed. This is
        equivalent to a :meth:`unload_extension` followed by a :meth:`load_extension`
        except done in an atomic way. That is, if an operation fails mid-reload then
        the bot will roll-back to the prior working state.

        If the reload is cancelled, for example by a timeout, then there is no roll-back since that
        would run ``setup`` again. The extension is unloaded in this case.

        If :attr:`help_command` has a class of the extension, but something else than its ``setup``
        has set it while the extension was loaded, then a reload that worked removes it, like an
        unload. Set a new one then. After a roll-back the bot has the old one again.

        Parameters
        ------------
        name: :class:`str`
            The extension name to reload. It must be dot separated like
            regular Python imports if accessing a sub-module. e.g.
            ``foo.test`` if you want to import ``foo/test.py``.
        package: Optional[:class:`str`]
            The package name to resolve relative imports with.
            This is required when reloading an extension using a relative path, e.g ``.foo.test``.
            Defaults to ``None``.

            .. versionadded:: 1.7

        Raises
        -------
        ExtensionNotLoaded
            The extension was not loaded, or is being loaded, unloaded or reloaded.
        ExtensionNotFound
            The extension could not be imported.
            This is also raised if the name of the extension could not
            be resolved using the provided ``package`` parameter.
        NoEntryPointError
            The extension does not have a setup function.
        ExtensionFailed
            The extension setup function had an execution error.
        """

        name = self._resolve_name(name, package)
        with self._reserve_extension(name, errors.ExtensionNotLoaded, can_fail=True):
            lib = self.__extensions.get(name)
            if lib is None:
                raise errors.ExtensionNotLoaded(name)

            # get the previous module states from sys modules
            modules = self._get_modules(lib.__name__)
            # not the cogs, since an error that somebody keeps also keeps this
            limits = {
                (type(cog), cog_name): cog._get_limits()
                for cog_name, cog in self.__cogs.items()
                if self._owns_module(lib.__name__, cog.__module__)
            }
            help_limits: Dict[Tuple[Optional[str], Type[HelpCommand]], Any] = {
                (name, type(entry.help_command)): (
                    entry.help_command._command_impl._buckets,
                    entry.help_command._command_impl._max_concurrency,
                )
                for entry in self._help_record
                if entry.help_command is not None and name in entry.owners
            }
            help_turn = self.__help_turns.get(name, 0)

            # Unload and then load the module...
            clean_up = _CleanUp()
            help_homes = self._send_help_entries_away(name)
            self.__reload_steps[name] = 'unload'
            try:
                subcommands = await self._unload_module(lib, name, clean_up)
                with clean_up.step():
                    self._remove_help_entries(name)
            finally:
                del self.__reload_steps[name]
            if clean_up.error is None:
                with _set_variable(_reloading, (self, name)):
                    await clean_up.run(self.load_extension, name)
                if clean_up.error is None:
                    return

            # if the load failed, the remnants have been cleaned by the load_extension
            # call, unless it is overridden and failed after the extension was loaded
            loaded = self.__extensions.get(name)
            if loaded is not None:
                await self._unload_module(loaded, name, clean_up)
            # The old version can also have set one while it was unloaded
            with clean_up.step():
                self._remove_help_entries(name)

            try:
                clean_up.finish()
            except Exception:
                # if the old setup fails, then Python adds this error at the end of its context
                self.__old_limits.update(limits)
                self.__old_help_limits.update(help_limits)
                self.__reload_steps[name] = 'roll-back'
                try:
                    await self._roll_back(lib, name, modules, subcommands, help_homes, help_turn)
                finally:
                    del self.__reload_steps[name]
                    for key in limits:
                        self.__old_limits.pop(key, None)
                    for key in help_limits:
                        self.__old_help_limits.pop(key, None)
                raise
            finally:
                # An error that somebody keeps also keeps this
                help_homes.clear()
            # no roll-back after a cancellation: the task has to end, but setup could take forever

    async def _roll_back(
        self,
        lib: types.ModuleType,
        name: str,
        modules: Dict[str, types.ModuleType],
        subcommands: _Subcommands,
        help_homes: Dict[_HelpEntry, str],
        help_turn: int,
    ) -> None:
        # let's load it from our old compiled library.
        # its modules have to be back before that, since setup can import them
        self._restore_modules(lib.__name__, modules)

        async def setup() -> None:
            await lib.setup(self)
            for entry, home in help_homes.items():
                entry.home = entry.home or home
            self._put_back_help_entries(name, help_turn)
            # put back the subcommands that decorators had added, unless setup used their name for another one
            for group, copies in subcommands:
                # if setup has updated the group, then the group around it still has the old slash half
                now = [(table, copy) for table, (_, copy) in zip(_get_tables(group), copies)]
                for table, before in now + copies:
                    for key, command in before.items():
                        if key not in table and table.get(command.name, command) is command:
                            if table is group.all_commands:
                                # The group has to know all names, also for a removal after Command.update has changed them
                                group._add_name(key, command)
                            else:
                                table[key] = command

        clean_up = _CleanUp()
        await clean_up.run(setup)
        if clean_up.error is None:
            self.__extensions[name] = lib
            return

        # neither version works, so nothing may stay
        await self._unload_module(lib, name, clean_up)
        clean_up.finish()

    @property
    def extensions(self) -> Mapping[str, types.ModuleType]:
        """Mapping[:class:`str`, :class:`py:types.ModuleType`]: A read-only mapping of extension name to extension."""
        return types.MappingProxyType(self.__extensions)

    # help command stuff

    @property
    def help_command(self) -> Optional[HelpCommand]:
        return self._help_command

    @help_command.setter
    def help_command(self, value: Optional[HelpCommand]) -> None:
        if value is not None and not isinstance(value, HelpCommand):
            raise TypeError('help_command must be a subclass of HelpCommand')

        old, place = self._help_command, self._get_help_place()
        operation = _operation.get()
        extension = next((name for name, other in self.__busy_extensions.items() if other is operation), None)
        # It makes room for the new one, but leaves its cog only when nothing can fail any more
        names = [] if old is None else old._unregister(self)
        if value is not None:
            try:
                value._add_to_bot(self)
            except Exception:
                # Not with add_command, which would use the name that Command.update gave it since.
                # In the same order, since remove_command takes the first one for the name and the others for aliases
                for name in names:
                    self._add_name(name, old._command_impl)  # type: ignore # old is not None
                raise
            limits = self.__old_help_limits.get((extension, type(value)))
            if limits is not None:
                # setup makes the old one again, in a roll-back. Its uses count on, as in Cog._set_limits
                value._command_impl._buckets, value._command_impl._max_concurrency = limits
        if old is not None:
            old._command_impl._eject_cog()
        self._remember_help_place(*place)
        self._help_command = value
        self._add_help_entry(value, extension)

    # application command interop

    # As mentioned above, this is a mixin so the Self type hint fails here.
    # However, since the only classes that can use this are subclasses of Client
    # anyway, then this is sound.
    @property
    def tree(self) -> app_commands.CommandTree[Self]:  # type: ignore
        """:class:`~discord.app_commands.CommandTree`: The command tree responsible for handling the application commands
        in this bot.

        .. versionadded:: 2.0
        """
        return self.__tree

    # command processing

    async def get_prefix(self, message: Message, /) -> Union[List[str], str]:
        """|coro|

        Retrieves the prefix the bot is listening to
        with the message as a context.

        .. versionchanged:: 2.0

            ``message`` parameter is now positional-only.

        Parameters
        -----------
        message: :class:`discord.Message`
            The message context to get the prefix of.

        Returns
        --------
        Union[List[:class:`str`], :class:`str`]
            A list of prefixes or a single prefix that the bot is
            listening for.
        """
        prefix = ret = self.command_prefix

        if callable(prefix):
            # self will be a Bot or AutoShardedBot
            ret = await discord.utils.maybe_coroutine(prefix, self, message)  # type: ignore

        if not isinstance(ret, str):
            try:
                ret = list(ret)  # type: ignore
            except TypeError:
                # It's possible that a generator raised this exception.  Don't
                # replace it with our own error if that's the case.
                if isinstance(ret, collections.abc.Iterable):
                    raise

                raise TypeError(
                    'command_prefix must be plain string, iterable of strings, or callable '
                    f'returning either of these, not {ret.__class__.__name__}'
                )

        return ret

    @overload
    async def get_context(
        self,
        origin: Union[Message, Interaction],
        /,
    ) -> Context[Self]:  # type: ignore
        ...

    @overload
    async def get_context(
        self,
        origin: Union[Message, Interaction],
        /,
        *,
        cls: Type[ContextT],
    ) -> ContextT: ...

    async def get_context(
        self,
        origin: Union[Message, Interaction],
        /,
        *,
        cls: Type[ContextT] = MISSING,
    ) -> Any:
        r"""|coro|

        Returns the invocation context from the message or interaction.

        This is a more low-level counter-part for :meth:`.process_commands`
        to allow users more fine grained control over the processing.

        The returned context is not guaranteed to be a valid invocation
        context, :attr:`.Context.valid` must be checked to make sure it is.
        If the context is not valid then it is not a valid candidate to be
        invoked under :meth:`~.Bot.invoke`.

        .. note::

            In order for the custom context to be used inside an interaction-based
            context (such as :class:`HybridCommand`) then this method must be
            overridden to return that class.

        .. versionchanged:: 2.0

            ``message`` parameter is now positional-only and renamed to ``origin``.

        Parameters
        -----------
        origin: Union[:class:`discord.Message`, :class:`discord.Interaction`]
            The message or interaction to get the invocation context from.
        cls
            The factory class that will be used to create the context.
            By default, this is :class:`.Context`. Should a custom
            class be provided, it must be similar enough to :class:`.Context`\'s
            interface.

        Returns
        --------
        :class:`.Context`
            The invocation context. The type of this can change via the
            ``cls`` parameter.
        """
        if cls is MISSING:
            cls = Context  # type: ignore

        if isinstance(origin, discord.Interaction):
            return await cls.from_interaction(origin)

        view = StringView(origin.content)
        ctx = cls(prefix=None, view=view, bot=self, message=origin)

        if origin.author.id == self.user.id:  # type: ignore
            return ctx

        prefix = await self.get_prefix(origin)
        invoked_prefix = prefix

        if isinstance(prefix, str):
            if not view.skip_string(prefix):
                return ctx
        else:
            try:
                # if the context class' __init__ consumes something from the view this
                # will be wrong.  That seems unreasonable though.
                if origin.content.startswith(tuple(prefix)):
                    invoked_prefix = discord.utils.find(view.skip_string, prefix)
                else:
                    return ctx

            except TypeError:
                if not isinstance(prefix, list):
                    raise TypeError(
                        f'get_prefix must return either a string or a list of string, not {prefix.__class__.__name__}'
                    )

                # It's possible a bad command_prefix got us here.
                for value in prefix:
                    if not isinstance(value, str):
                        raise TypeError(
                            'Iterable command_prefix or list returned from get_prefix must '
                            f'contain only strings, not {value.__class__.__name__}'
                        )

                # Getting here shouldn't happen
                raise

        if self.strip_after_prefix:
            view.skip_ws()

        invoker = view.get_word()
        ctx.invoked_with = invoker
        # type-checker fails to narrow invoked_prefix type.
        ctx.prefix = invoked_prefix  # type: ignore
        ctx.command = self.all_commands.get(invoker)
        if isinstance(ctx.command, Group):
            ctx.command._remember_subcommands(ctx)
        return ctx

    async def invoke(self, ctx: Context[BotT], /) -> None:
        """|coro|

        Invokes the command given under the invocation context and
        handles all the internal event dispatch mechanisms.

        An error of the command goes to :func:`.on_command_error` and is not raised here.
        If the command is cancelled, or waits for something else that is cancelled and
        doesn't handle that, this raises :exc:`asyncio.CancelledError` after the
        ``after_invoke`` hooks.

        .. versionchanged:: 2.0

            ``ctx`` parameter is now positional-only.

        Parameters
        -----------
        ctx: :class:`.Context`
            The invocation context to invoke.
        """
        if ctx.command is not None:
            if isinstance(ctx.command, Group):
                ctx.command._remember_subcommands(ctx)  # get_context can be overridden
            self.dispatch('command', ctx)
            try:
                if await self.can_run(ctx, call_once=True):
                    await ctx.command.invoke(ctx)
                else:
                    raise errors.CheckFailure('The global check once functions failed.')
            except errors.CommandError as exc:
                await ctx.command.dispatch_error(ctx, exc)
            else:
                self.dispatch('command_completion', ctx)
        elif ctx.invoked_with:
            exc = errors.CommandNotFound(f'Command "{ctx.invoked_with}" is not found')
            self.dispatch('command_error', ctx, exc)

    async def process_commands(self, message: Message, /) -> None:
        """|coro|

        This function processes the commands that have been registered
        to the bot and other groups. Without this coroutine, none of the
        commands will be triggered.

        By default, this coroutine is called inside the :func:`.on_message`
        event. If you choose to override the :func:`.on_message` event, then
        you should invoke this coroutine as well.

        This is built using other low level tools, and is equivalent to a
        call to :meth:`~.Bot.get_context` followed by a call to :meth:`~.Bot.invoke`.

        This also checks if the message's author is a bot and doesn't
        call :meth:`~.Bot.get_context` or :meth:`~.Bot.invoke` if so.

        If the command is cancelled, this raises :exc:`asyncio.CancelledError`,
        like :meth:`~.Bot.invoke`.

        .. versionchanged:: 2.0

            ``message`` parameter is now positional-only.

        Parameters
        -----------
        message: :class:`discord.Message`
            The message to process commands for.
        """
        if message.author.bot:
            return

        ctx = await self.get_context(message)
        # the type of the invocation context's bot attribute will be correct
        await self.invoke(ctx)  # type: ignore

    async def on_message(self, message: Message, /) -> None:
        await self.process_commands(message)


class Bot(BotBase, discord.Client):
    """Represents a Discord bot.

    This class is a subclass of :class:`discord.Client` and as a result
    anything that you can do with a :class:`discord.Client` you can do with
    this bot.

    This class also subclasses :class:`.GroupMixin` to provide the functionality
    to manage commands.

    Unlike :class:`discord.Client`, this class does not require manually setting
    a :class:`~discord.app_commands.CommandTree` and is automatically set upon
    instantiating the class.

    .. container:: operations

        .. describe:: async with x

            Asynchronously initialises the bot and automatically cleans up.

            .. versionadded:: 2.0

    Attributes
    -----------
    command_prefix
        The command prefix is what the message content must contain initially
        to have a command invoked. This prefix could either be a string to
        indicate what the prefix should be, or a callable that takes in the bot
        as its first parameter and :class:`discord.Message` as its second
        parameter and returns the prefix. This is to facilitate "dynamic"
        command prefixes. This callable can be either a regular function or
        a coroutine.

        An empty string as the prefix always matches, enabling prefix-less
        command invocation. While this may be useful in DMs it should be avoided
        in servers, as it's likely to cause performance issues and unintended
        command invocations.

        The command prefix could also be an iterable of strings indicating that
        multiple checks for the prefix should be used and the first one to
        match will be the invocation prefix. You can get this prefix via
        :attr:`.Context.prefix`.

        .. note::

            When passing multiple prefixes be careful to not pass a prefix
            that matches a longer prefix occurring later in the sequence.  For
            example, if the command prefix is ``('!', '!?')``  the ``'!?'``
            prefix will never be matched to any message as the previous one
            matches messages starting with ``!?``. This is especially important
            when passing an empty string, it should always be last as no prefix
            after it will be matched.
    case_insensitive: :class:`bool`
        Whether the commands should be case insensitive. Defaults to ``False``. This
        attribute does not carry over to groups. You must set it to every group if
        you require group commands to be case insensitive as well.
    description: :class:`str`
        The content prefixed into the default help message.
    help_command: Optional[:class:`.HelpCommand`]
        The help command implementation to use. This can be dynamically
        set at runtime. To remove the help command pass ``None``. For more
        information on implementing a help command, see :ref:`ext_commands_help_command`.
    owner_id: Optional[:class:`int`]
        The user ID that owns the bot. If this is not set and is then queried via
        :meth:`.is_owner` then it is fetched automatically using
        :meth:`~.Bot.application_info`.
    owner_ids: Optional[Collection[:class:`int`]]
        The user IDs that owns the bot. This is similar to :attr:`owner_id`.
        If this is not set and the application is team based, then it is
        fetched automatically using :meth:`~.Bot.application_info`.
        For performance reasons it is recommended to use a :class:`set`
        for the collection. You cannot set both ``owner_id`` and ``owner_ids``.

        .. versionadded:: 1.3
    strip_after_prefix: :class:`bool`
        Whether to strip whitespace characters after encountering the command
        prefix. This allows for ``!   hello`` and ``!hello`` to both work if
        the ``command_prefix`` is set to ``!``. Defaults to ``False``.

        .. versionadded:: 1.7
    tree_cls: Type[:class:`~discord.app_commands.CommandTree`]
        The type of application command tree to use. Defaults to :class:`~discord.app_commands.CommandTree`.

        .. versionadded:: 2.0
    allowed_contexts: :class:`~discord.app_commands.AppCommandContext`
        The default allowed contexts that applies to all application commands
        in the application command tree.

        Note that you can override this on a per command basis.

        .. versionadded:: 2.4
    allowed_installs: :class:`~discord.app_commands.AppInstallationType`
        The default allowed install locations that apply to all application commands
        in the application command tree.

        Note that you can override this on a per command basis.

        .. versionadded:: 2.4
    """

    pass


class AutoShardedBot(BotBase, discord.AutoShardedClient):
    """This is similar to :class:`.Bot` except that it is inherited from
    :class:`discord.AutoShardedClient` instead.

    .. container:: operations

        .. describe:: async with x

            Asynchronously initialises the bot and automatically cleans.

            .. versionadded:: 2.0
    """

    if TYPE_CHECKING:

        def __init__(
            self,
            command_prefix: PrefixType[BotT],
            *,
            help_command: Optional[HelpCommand] = _default,
            tree_cls: Type[app_commands.CommandTree[Any]] = app_commands.CommandTree,
            description: Optional[str] = None,
            allowed_contexts: app_commands.AppCommandContext = MISSING,
            allowed_installs: app_commands.AppInstallationType = MISSING,
            intents: discord.Intents,
            **kwargs: Unpack[_AutoShardedBotOptions],
        ) -> None: ...
