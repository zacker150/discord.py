"""The test server: a small HTTP client that doesn't use the library, and the channels that the program creates."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, TypeVar

import aiohttp

import discord
from discord.http import Route
from record import Privacy

T = TypeVar('T')

TEXT, VOICE, CATEGORY = 0, 2, 4
VIEW_CHANNEL = 1 << 10
CONNECT = 1 << 20
ADMINISTRATOR = 1 << 3


class RestError(Exception):
    def __init__(self, method: str, path: str, status: int, data: Any) -> None:
        self.status = status
        self.code = data.get('code') if isinstance(data, dict) else None
        message = data.get('message') if isinstance(data, dict) else None
        super().__init__(f'{method} {path}: HTTP {status}, code {self.code}, {message}')


class Rest:
    """Discord's HTTP API with the token of one bot. It works the same whatever is wrong with the library."""

    def __init__(self, token: str) -> None:
        self._headers = {
            'Authorization': f'Bot {token}',
            'User-Agent': f'DiscordBot (https://github.com/Rapptz/discord.py {discord.__version__})',
            'Content-Type': 'application/json',
        }
        self._used_up: Dict[Any, float] = {}  # until when there are no requests left, so that we don't cause a 429

    async def __call__(self, method: str, path: str, body: Any = None) -> Any:
        await asyncio.sleep(max(0.0, self._used_up.get((method, path), 0.0) - time.monotonic()))
        data = None if body is None else json.dumps(body)
        failures = 0
        # The connection isn't kept, because the scenarios count the sockets that are left
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True)) as session:
            while True:
                async with session.request(method, Route.BASE + path, data=data, headers=self._headers) as response:
                    text = await response.text()
                    status = response.status
                    if response.headers.get('X-RateLimit-Remaining') == '0':
                        wait = float(response.headers.get('X-RateLimit-Reset-After', 0))
                        self._used_up[method, path] = time.monotonic() + wait
                    content = json.loads(text) if response.content_type == 'application/json' and text else text
                if status < 300:
                    return content
                if status == 429 and isinstance(content, dict):
                    await asyncio.sleep(content['retry_after'])
                elif status >= 500 and failures < 5:
                    failures += 1
                    await asyncio.sleep(2 * failures)
                else:
                    raise RestError(method, path, status, content)


async def finished(coro: Awaitable[T], then: Callable[[T], None]) -> T:
    """Await something that creates a thing. Even if we are cancelled meanwhile, `then` hears what was created."""
    task = asyncio.ensure_future(coro)
    try:
        await asyncio.shield(task)
    finally:
        if not task.done():
            await asyncio.wait([task])
        if not task.cancelled() and task.exception() is None:
            then(task.result())
    return task.result()


class Place:
    """The program's own category in the test server, with its channels."""

    def __init__(self, rest: Rest, server: int, privacy: Privacy) -> None:
        self._rest = rest
        self._server = server
        self._privacy = privacy
        self._created: List[str] = []  # IDs, in the order in which they were created
        self.ids: Dict[str, int] = {}  # name -> ID
        self.watched: Dict[str, str] = {}  # the same the other way round, with the IDs as text

    def __getitem__(self, name: str) -> int:
        return self.ids[name]

    async def create(self) -> None:
        category = await self._create('category', CATEGORY, None)
        for name, type in {'text-1': TEXT, 'text-2': TEXT, 'voice-1': VOICE, 'voice-2': VOICE}.items():
            await self._create(name, type, category)

    async def _create(self, name: str, type: int, parent: Optional[str]) -> str:
        # Nobody else should be in the calls or see the messages, least of all other bots, which could react to them. Our own
        # bots may do both because they are administrators
        hidden = {'id': str(self._server), 'type': 0, 'allow': '0', 'deny': str(VIEW_CHANNEL | CONNECT)}
        body: Dict[str, Any] = {'name': name, 'type': type, 'permission_overwrites': [hidden]}
        if type == CATEGORY:
            body['name'] = f'live-tests-{secrets.token_hex(3)}'
        else:
            body['parent_id'] = parent

        def created(channel: Dict[str, Any]) -> None:
            self._created.append(channel['id'])
            self._privacy.name(channel['id'], name)
            self.ids[name] = int(channel['id'])
            self.watched[channel['id']] = name

        return (await finished(self._rest('POST', f'/guilds/{self._server}/channels', body), created))['id']

    async def remove(self) -> List[str]:
        """Delete what was created, the category last. Returns what couldn't be deleted, and why."""
        problems = []
        for id in reversed(self._created):
            try:
                await self._rest('DELETE', f'/channels/{id}')
            except RestError as exc:
                if exc.status != 404:
                    problems.append(f'{self.watched[id]}: {exc}')
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                problems.append(f'{self.watched[id]}: {type(exc).__name__}')
        return problems
