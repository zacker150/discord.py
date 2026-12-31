"""Runs scenarios: starts the bots, waits, collects what went wrong, and looks for what is left behind."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime
import gc
import logging
import math
import socket
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, NamedTuple, Optional, Set, Tuple, Type

import discord
from discord.ext import commands
from assumptions import ASSUMPTIONS
from proxy import Message, Proxy, connect_through
from record import Privacy, Trace
from server import Place, Rest

PREFIX = 'live!'


class Times:
    """All in seconds. The program's own tests make them shorter."""

    patience = 60.0  # how long something that should happen may take
    between_logins = 5.5  # Discord allows one IDENTIFY in 5 s
    quiet = 3.0  # how long to look whether nothing happens
    heartbeat = 60.0  # the library's heartbeat_timeout. Must be longer than Discord's heartbeat interval of about 41 s


class Failed(Exception):
    """The scenario can't go on."""


class Account(NamedTuple):
    name: str
    id: int
    token: str
    rest: Rest


class Scenario(NamedTuple):
    name: str
    expects: str
    run: Callable[[Any], Awaitable[None]]
    logins: Callable[[], Tuple[int, int]]  # how often bot-a and bot-b send IDENTIFY
    seconds: Callable[[], float]  # about how long it takes with the real Discord


SCENARIOS: Dict[str, Scenario] = {}


def scenario(name: str, expects: str, *, logins: Any, seconds: Any) -> Callable[[Any], Any]:
    def add(run: Any) -> Any:
        count: Any = logins if callable(logins) else lambda: logins
        length: Any = seconds if callable(seconds) else lambda: seconds
        SCENARIOS[name] = Scenario(name, expects, run, count, length)
        return run

    return add


class Result:
    """What came out of one scenario."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.status = 'passed'
        self.failures: List[str] = []
        self.differences: List[str] = []
        self.notes: List[str] = []
        self.seconds = 0.0

    def finish(self) -> None:
        if self.failures:
            self.status = 'failed'
        elif self.differences:
            self.status = 'differs'

    def lines(self) -> List[str]:
        head = f'{self.name:<26} {self.status:<8} {self.seconds:>5.0f} s'
        return [
            head,
            *(f'    failed: {text}' for text in self.failures),
            *(f'    Discord behaved differently than expected: {text}' for text in self.differences),
            *(f'    {text}' for text in self.notes),
        ]


class _Client:
    """What both kinds of bot have in common. It remembers what the scenarios ask for."""

    run: Run
    account: Account

    def _prepare(self, run: Run, account: Account) -> None:
        self.run = run
        self.account = account
        self.seen: collections.Counter[str] = collections.Counter()
        self.messages: List[discord.Message] = []
        self.command_errors: List[Exception] = []
        self.ended = False  # start() has returned or raised, as the scenario wanted
        # The library would ask for the members of every server that the bot is in. Only the test server is our business
        state = self._connection  # type: ignore
        needs_chunking = state._guild_needs_chunking
        state._guild_needs_chunking = lambda guild: guild.id == run.server and needs_chunking(guild)
        connect_through(run.proxy, self.http, account.name)  # type: ignore

    def dispatch(self, event: str, /, *args: Any, **kwargs: Any) -> None:
        self.seen[event] += 1
        if event == 'message' and self._ours(args[0]):
            self.messages.append(args[0])
        super().dispatch(event, *args, **kwargs)  # type: ignore

    def _ours(self, message: discord.Message) -> bool:
        """Whether a bot or a webhook of this program sent it, in one of its channels."""
        ours = message.webhook_id is not None or str(message.author.id) in self.run.bot_names
        return ours and str(message.channel.id) in self.run.place.watched

    async def on_message(self, message: discord.Message) -> None:
        # process_commands ignores bots, but here the other bot is the one who uses commands
        if self._ours(message) and message.author.id != self.account.id:
            await self.invoke(await self.get_context(message))  # type: ignore

    async def on_command_error(self, context: Any, error: Exception) -> None:
        self.command_errors.append(error)

    async def on_error(self, event: str, /, *args: Any, **kwargs: Any) -> None:
        self.run.fail(f'error in the event {event}: {self.run.describe(sys.exc_info()[1])}')

    @property
    def server(self) -> discord.Guild:
        guild = self.get_guild(self.run.server)  # type: ignore
        if guild is None:
            raise Failed(f'{self.account.name} does not see the test server')
        return guild

    def channel(self, name: str) -> Any:
        channel = self.server.get_channel(self.run.place[name])
        if channel is None:
            raise Failed(f'{self.account.name} does not see {name}')
        return channel

    def has_message(self, content: str) -> bool:
        return any(message.content == content for message in self.messages)


class Bot(_Client, commands.Bot):
    def __init__(self, run: Run, account: Account, **options: Any) -> None:
        options.setdefault('intents', discord.Intents.all())
        super().__init__(PREFIX, help_command=None, heartbeat_timeout=Times.heartbeat, **options)
        self._prepare(run, account)


class ShardedBot(_Client, commands.AutoShardedBot):
    def __init__(self, run: Run, account: Account, **options: Any) -> None:
        options.setdefault('intents', discord.Intents.all())
        super().__init__(PREFIX, help_command=None, heartbeat_timeout=Times.heartbeat, **options)
        self._prepare(run, account)


class _Logs(logging.Handler):
    def __init__(self, run: Run) -> None:
        super().__init__(logging.INFO)
        self._run = run

    def emit(self, record: logging.LogRecord) -> None:
        self._run.logged.append(record)
        error = self._run.describe(record.exc_info[1]) if record.exc_info and record.exc_info[1] else None
        self._run.trace.write('log', level=record.levelname, text=record.getMessage(), error=error)


class Run:
    """Everything that a scenario works with."""

    def __init__(
        self, accounts: Dict[str, Account], server: int, place: Place, proxy: Proxy, privacy: Privacy, folder: Path
    ) -> None:
        self.accounts = accounts
        self.bot_names = {str(account.id): account.name for account in accounts.values()}
        self.server = server
        self.place = place
        self.proxy = proxy
        self.privacy = privacy
        self.folder = folder
        self.minutes = 10.0
        self.seed = 0
        self.left: Dict[str, int] = {}  # how many logins Discord allowed when the program started
        self.logged: List[logging.LogRecord] = []
        self.result: Result = Result('')
        self.trace: Trace = None  # type: ignore
        self._number = 0
        proxy._written = self.write

    # What a scenario reports

    def write(self, message: Message) -> None:
        if self.trace is None or 'heartbeat' in message.what:
            return
        where = {'bot': message.bot, 'connection': message.link.number, 'kind': message.kind, 'way': message.way}
        self.trace.write(message.what, **where, **{'shard': message.link.shard, **message.info})

    def describe(self, error: Optional[BaseException]) -> str:
        if error is None:
            return 'no error'
        lines = traceback.format_exception_only(type(error), error)
        return self.privacy.text(''.join(lines).strip().replace('\n', ' '))

    def fail(self, text: str) -> None:
        self.result.failures.append(self.privacy.text(text))
        self.trace.write('failed', text=text)

    def expect(self, condition: Any, text: str) -> bool:
        """The library should do this. If it doesn't, the scenario goes on and has failed."""
        if condition:
            self.trace.write('as expected', text=text)
        else:
            self.fail(f'not true: {text}')
        return bool(condition)

    def note(self, text: str) -> None:
        """Something about Discord that nothing depends on."""
        self.result.notes.append(self.privacy.text(text))
        self.trace.write('note', text=text)

    def assume(self, key: str, holds: Any, observed: str) -> None:
        """Compare what Discord did with what is known about it."""
        assumption = ASSUMPTIONS[key]
        self.trace.write('assumption', key=key, holds=bool(holds), observed=observed)
        if not holds:
            text = f'{assumption.text} (models: {assumption.models}) Observed: {observed}'
            self.result.differences.append(self.privacy.text(text))

    async def until(self, condition: Callable[[], Any], what: str, limit: Optional[float] = None) -> Any:
        """Wait for something that has to happen. Returns what the condition returned."""
        limit = Times.patience if limit is None else limit
        end = time.perf_counter() + limit
        while True:
            value = condition()
            if value:
                return value
            if time.perf_counter() > end:
                raise Failed(f'waited {limit:.0f} s for {what}')
            await asyncio.sleep(0.01)

    async def soon(self, coro: Awaitable[Any], what: str, limit: Optional[float] = None) -> Any:
        """Await something that has to end."""
        limit = Times.patience if limit is None else limit
        try:
            return await asyncio.wait_for(coro, limit)
        except asyncio.TimeoutError:
            raise Failed(f'waited {limit:.0f} s for {what}') from None

    # What went over the connections

    def mark(self) -> int:
        """Now, for `messages`."""
        return len(self.proxy.log)

    def messages(self, what: Any = None, *, bot: Optional[str] = None, since: int = 0, **info: Any) -> List[Message]:
        """The logged messages with this name (or one of these names), and with these things in them."""
        names = (what,) if isinstance(what, str) else what
        return [
            message
            for message in self.proxy.log[since:]
            if (names is None or message.what in names)
            and (bot is None or message.bot == bot)
            and all(message.info.get(key) == value for key, value in info.items())
        ]

    def note_overtaken(self, bot: str) -> None:
        """How many messages arrived after a newer one in the same channel, and by how much they are older."""
        newest: Dict[Any, datetime.datetime] = {}  # for each channel, and for each author in it
        late: List[float] = []
        of_one_author = 0
        messages = self.messages('MESSAGE_CREATE', bot=bot)
        for message in messages:
            sent = datetime.datetime.fromisoformat(message.info['timestamp'])
            channel, author = message.info['channel'], message.info['user']
            for key in (channel, (channel, author)):
                before = newest.setdefault(key, sent)
                newest[key] = max(before, sent)
                if sent < before and key == channel:
                    late.append((before - sent).total_seconds() * 1000)
                elif sent < before:
                    of_one_author += 1
        text = f'{len(late)} of {len(messages)} messages arrived after a newer one'
        if late:
            text += (
                f', which is {min(late):.0f} to {max(late):.0f} ms newer. For {of_one_author} of them it has the same author'
            )
        self.note(f'{text}.')

    async def message(self, what: Any, text: str, *, limit: Optional[float] = None, **match: Any) -> Message:
        """Wait for a message."""
        return (await self.until(lambda: self.messages(what, **match), text, limit))[0]

    # The bots

    async def pause_before_login(self, name: str) -> None:
        """Discord allows one IDENTIFY per bot in 5 s."""
        logins = self.proxy.logins.get(name)
        if logins:
            await asyncio.sleep(max(0.0, logins[-1] + Times.between_logins - time.perf_counter()))

    @contextlib.asynccontextmanager
    async def bot(self, name: str, cls: Type[Any] = Bot, **options: Any) -> AsyncIterator[Any]:
        """A bot that is logged in and ready. Afterwards it is closed."""
        account = self.accounts[name]
        await self.pause_before_login(name)
        client = cls(self, account, **options)
        client.running = self.start(client)
        try:
            await self.ready(client)
            yield client
        finally:
            await self.finish(client)

    def start(self, client: Any) -> asyncio.Task[None]:
        return asyncio.ensure_future(client.start(client.account.token))

    async def ready(self, client: Any) -> None:
        await self.until(lambda: client.is_ready() or client.running.done(), f'{client.account.name} to be ready')
        if client.running.done():
            client.running.result()
            raise Failed(f'start() of {client.account.name} returned before it was ready')

    async def finish(self, client: Any) -> None:
        """Close a bot, and wait until start() has returned."""
        name = client.account.name
        closing = asyncio.ensure_future(client.close())
        done, _ = await asyncio.wait([closing, client.running], timeout=Times.patience, return_when=asyncio.ALL_COMPLETED)
        for task, call in ((closing, 'close()'), (client.running, 'start()')):
            if task not in done:
                self.fail(f'{call} of {name} did not end within {Times.patience:.0f} s of closing')
                task.cancel()
                await asyncio.wait([task], timeout=5.0)
        for task, call in ((closing, 'close()'), (client.running, 'start()')):
            error = task.exception() if task.done() and not task.cancelled() else None
            if error is not None and not (client.ended and task is client.running):
                self.fail(f'{call} of {name} raised {self.describe(error)}')

    async def end(self, client: Any) -> Optional[BaseException]:
        """Wait until start() ends by itself. Returns what it raised."""
        await self.until(client.running.done, f'start() of {client.account.name} to end')
        client.ended = True
        return client.running.exception()

    async def post(self, name: str, channel: str, content: str) -> None:
        """Send a message without the library."""
        await self.accounts[name].rest('POST', f'/channels/{self.place[channel]}/messages', {'content': content})

    # Running

    def _things(self) -> Dict[str, Set[Any]]:
        """What a bot could leave behind."""
        sockets = [thing for thing in gc.get_objects() if isinstance(thing, socket.socket) and _in_use(thing)]
        # Threads of asyncio's own pool, which looks up addresses, stay for the next use
        threads = [thread for thread in threading.enumerate() if not thread.name.startswith('asyncio_')]
        # On Windows asyncio has a task and an unused socket for the next connection to the proxy
        tasks = {task for task in asyncio.all_tasks() if not _where(task).startswith('IocpProactor.')}
        return {'task': tasks, 'thread': set(threads), 'socket': set(sockets)}

    async def leftovers(self, before: Dict[str, Set[Any]]) -> List[str]:
        """What is there now and wasn't before."""
        end = time.perf_counter() + 10.0
        while True:
            gc.collect()
            await asyncio.sleep(0.05)
            now = self._things()
            new = {kind: now[kind] - before[kind] for kind in now}
            if not any(new.values()) or time.perf_counter() > end:
                break
            await asyncio.sleep(0.2)
        names = [f'the task {task.get_name()} in {_where(task)}' for task in new['task']]
        names += [f'the thread {thread.name}' for thread in new['thread']]
        return names + [f'the socket {_ends(thing)}' for thing in new['socket']]

    async def execute(self, scenario: Scenario) -> Result:
        self.result = result = Result(scenario.name)
        self._number += 1
        path = self.folder / f'{self._number:02}-{scenario.name}.jsonl'
        self.trace = Trace(open(path, 'w', encoding='utf-8', newline='\n'), self.privacy)
        self.trace.write('scenario', name=scenario.name, expects=scenario.expects)
        self.proxy.forget()
        self.logged.clear()
        handler = _Logs(self)
        logger = logging.getLogger('discord')
        loop = asyncio.get_running_loop()
        thread_hook, threading.excepthook = threading.excepthook, self._thread_failed
        loop.set_exception_handler(self._loop_failed)
        logger.addHandler(handler)
        gc.collect()
        before = self._things()
        started = time.perf_counter()
        try:
            try:
                await scenario.run(self)
            except Failed as exc:
                self.fail(str(exc))
            except Exception as exc:
                self.trace.write('traceback', text=''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
                self.fail(self.describe(exc))
            result.seconds = time.perf_counter() - started
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.proxy.idle(), 15.0)
            for thing in await self.leftovers(before):
                self.fail(f'left behind: {thing}')
        finally:
            logger.removeHandler(handler)
            loop.set_exception_handler(None)
            threading.excepthook = thread_hook
            result.finish()
            self.trace.write('result', status=result.status, seconds=round(result.seconds, 1))
            self.trace.close()
        return result

    def _loop_failed(self, loop: Any, context: Dict[str, Any]) -> None:
        self.trace.write('event loop', **{key: repr(value) for key, value in context.items() if key != 'message'})
        self.fail(f'in the event loop: {context["message"]}: {self.describe(context.get("exception"))}')

    def _thread_failed(self, args: Any) -> None:
        self.fail(f'in a thread: {self.describe(args.exc_value)}')


def _ends(thing: socket.socket) -> str:
    kind = 'UDP' if thing.type == socket.SOCK_DGRAM else 'TCP'
    try:
        return f'{kind} {thing.getsockname()} to {thing.getpeername()}'
    except OSError:
        return f'{kind}, not connected'


def _in_use(thing: socket.socket) -> bool:
    try:
        return thing.fileno() != -1 and thing.getsockname() is not None
    except OSError:
        return False


def _where(task: asyncio.Task[Any]) -> str:
    return getattr(task.get_coro(), '__qualname__', 'unknown')


def limits(session_start_limit: Dict[str, Any]) -> str:
    hours = math.ceil(session_start_limit['reset_after'] / 3_600_000)
    return f'{session_start_limit["remaining"]} of {session_start_limit["total"]} left, new ones in {hours} h'


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d-%H%M%S')
