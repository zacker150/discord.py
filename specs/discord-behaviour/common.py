"""Shared by the measuring scripts: a REST client that keeps every reply's headers, a bare gateway connection, and temporary
channels that are always deleted. Nothing here prints a token."""

import argparse
import asyncio
import contextlib
import json
import pathlib
import time
import zlib

import aiohttp

API = 'https://discord.com/api/v10'
AGENT = 'DiscordBot (https://github.com/Rapptz/discord.py, 2.8)'
GATEWAY = 'wss://gateway.discord.gg/?v=10&encoding=json'


def arguments(description, second_bot=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('token', type=pathlib.Path, help='file with the token of the bot')
    if second_bot:
        parser.add_argument('token_b', type=pathlib.Path, help='file with the token of a second bot')
    parser.add_argument('server', help='ID of a test server where the bots are administrators')
    parser.add_argument('--out', type=pathlib.Path, help='folder for the raw data')
    parser.add_argument('--only', nargs='*', help='names of the parts to run')
    return parser


class Rest:
    """Sends requests and records status, body and limit headers. It never retries.

    After a 429 it refuses to use that route until the wait is over. After a second one it refuses everything but
    deletions, so that a mistake in a script can't turn into a series of 429s."""

    most_429s = 1

    def __init__(self, http, token_file, out=None, name='rest'):
        self.blocked, self.refused = {}, 0
        self.http, self.records, self.secrets = http, [], []
        self._auth = 'Bot ' + token_file.read_text('utf8').strip()
        self._out = None
        if out:
            out.mkdir(parents=True, exist_ok=True)
            self._out = (out / f'{name}.jsonl').open('a', encoding='utf8')

    async def __call__(self, method, path, body=None, *, auth=True, agent=AGENT, label=None, base=API, data=None):
        headers = {'User-Agent': agent}
        if auth:
            headers['Authorization'] = self._auth
        if body is not None:
            data, headers['Content-Type'] = json.dumps(body), 'application/json'
        route = method, path.split('?')[0]
        if time.time() < self.blocked.get(route, 0) or (self.refused > self.most_429s and method != 'DELETE'):
            raise RuntimeError(f'not sent, because of an earlier 429: {label or method}')
        sent = time.time()
        async with self.http.request(
            method, base + path, data=data, headers=headers, skip_auto_headers=['User-Agent']
        ) as reply:
            text = await reply.text()
        h = reply.headers
        try:
            content = json.loads(text) if text else None
        except ValueError:
            content = text[:200]
        number = lambda key: float(h[key]) if key in h else None  # noqa: E731
        record = {
            'label': label or f'{method} {path}',
            'sent': sent,
            'took': time.time() - sent,
            'status': reply.status,
            'limit': number('X-RateLimit-Limit'),
            'remaining': number('X-RateLimit-Remaining'),
            'reset': number('X-RateLimit-Reset'),
            'after': number('X-RateLimit-Reset-After'),
            'bucket': h.get('X-RateLimit-Bucket'),
            'scope': h.get('X-RateLimit-Scope'),
            'retry_header': h.get('Retry-After'),
            'retry_body': content.get('retry_after') if reply.status == 429 and isinstance(content, dict) else None,
            'date': h.get('Date'),
            'via': h.get('Via'),
        }
        if reply.status == 429:
            self.refused += 1
            self.blocked[route] = time.time() + (record['retry_body'] or 1)
        self.records.append(record)
        if self._out:
            line = json.dumps(record | ({'error': content} if reply.status >= 400 else {}))
            for secret in self.secrets:
                line = line.replace(secret, '<token>')
            print(line, file=self._out, flush=True)
        return Reply(record, content)


class Reply:
    def __init__(self, record, body):
        self.record, self.body, self.status = record, body, record['status']

    def __repr__(self):
        r = self.record
        text = f'{self.status}'
        if r['limit'] is not None:
            text += f' {r["remaining"]:.0f}/{r["limit"]:.0f} after {r["after"]:.3f}'
        if self.status == 429:
            text += f' retry_after {r["retry_body"]} Retry-After {r["retry_header"]} scope {r["scope"]}'
        elif self.status >= 400 and isinstance(self.body, dict):
            text += (
                f' code {self.body.get("code")}: {self.body.get("message")} {json.dumps(self.body.get("errors", ""))[:200]}'
            )
        return text


async def paced(rest, method, path, body=None, **options):
    """Like `rest`, but wait first if the last reply of this route said that nothing is left."""
    label = options.setdefault('label', f'{method} {path}')
    last = next((r for r in reversed(rest.records) if r['label'] == label), None)
    if last and last['remaining'] == 0:
        await asyncio.sleep(max(last['reset'] - time.time() + 0.1, 0))
    return await rest(method, path, body, **options)


@contextlib.asynccontextmanager
async def channels(rest, server, *names, kind=0):
    """Create a hidden category with one channel per name, and delete exactly these at the end."""
    made = []
    everyone = [{'id': server, 'type': 0, 'deny': str(1 << 10 | 1 << 20)}]
    try:
        body = {'name': 'behaviour-test', 'type': 4, 'permission_overwrites': everyone}
        category = (await rest('POST', f'/guilds/{server}/channels', body)).body
        made.append(category['id'])
        for name in names:
            body = {'name': name, 'type': kind, 'parent_id': category['id'], 'permission_overwrites': everyone}
            made.append((await rest('POST', f'/guilds/{server}/channels', body)).body['id'])
        yield made[1:]
    finally:
        for channel in reversed(made):
            for _ in range(3):
                reply = await rest('DELETE', f'/channels/{channel}')
                if reply.status in (200, 404):
                    break
                await asyncio.sleep((reply.record['retry_body'] or 1) + 0.1)
            else:
                print('NOT DELETED: channel', channel, reply)


class Gateway:
    """One websocket to the gateway. `log` has (time, op, event name, data) of everything received.

    `sizes` has (event name or op, bytes of JSON, bytes of the message if it was compressed)."""

    identified = {}

    def __init__(self, http, token_file, intents=1):
        self.http, self.intents = http, intents
        self.token = token_file.read_text('utf8').strip()
        self.file = token_file
        self.sizes = []
        self.log, self.seq, self.session, self.resume_url, self.me, self.close_code = [], None, None, None, None, None

    async def open(self, url=None):
        self.ws = await self.http.ws_connect(url or GATEWAY, max_msg_size=0, autoclose=False)
        self.closed = asyncio.Event()
        self.close_code = None
        self._news = asyncio.Event()
        self._tasks = [asyncio.create_task(self._read())]
        await self.until(lambda e: e[1] == 10)
        return self

    async def _read(self):
        while True:
            message = await self.ws.receive()
            if message.type is aiohttp.WSMsgType.CLOSE:
                self.close_code = message.data  # `ws.close_code` turns into 1006 if the server is quick to hang up
                break
            if message.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                break
            packed = message.data if message.type is aiohttp.WSMsgType.BINARY else None
            text = zlib.decompress(packed) if packed else message.data.encode()
            x = json.loads(text)
            self.sizes.append((x['t'] or x['op'], len(text), packed and len(packed)))
            if x['op'] == 0:
                self.seq = x['s']
                if x['t'] == 'READY':
                    d = x['d']
                    self.session, self.resume_url, self.me = d['session_id'], d['resume_gateway_url'], d['user']['id']
            elif x['op'] == 10:
                self._tasks.append(asyncio.create_task(self._beat(x['d']['heartbeat_interval'] / 1000)))
            elif x['op'] == 1:
                await self.send(1, self.seq)
            self.log.append((time.monotonic(), x['op'], x['t'], x['d']))
            self._news.set()
        self.closed.set()
        self._news.set()

    beating = True

    async def _beat(self, interval):
        while self.beating:
            await asyncio.sleep(interval * 0.9)
            with contextlib.suppress(ConnectionError):
                await self.send(1, self.seq)

    async def send(self, op, d):
        await self.ws.send_str(json.dumps({'op': op, 'd': d}))

    async def until(self, wanted, since=None, timeout=10):
        """The first entry of the log that is wanted, or None after the timeout or a close."""
        since = since or self.log and self.log[-1][0] + 1e-9 or 0
        end = time.monotonic() + timeout
        while True:
            self._news.clear()
            for entry in self.log:
                if entry[0] >= since and wanted(entry):
                    return entry
            if self.closed.is_set() or time.monotonic() > end:
                return None
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._news.wait(), max(end - time.monotonic(), 0.01))

    async def identify(self, **extra):
        """Log in, at least 5.5 s after the last login of this bot."""
        wait = self.identified.get(self.file, 0) + 5.5 - time.monotonic()
        self.identified[self.file] = time.monotonic() + max(wait, 0)
        await asyncio.sleep(max(wait, 0))
        properties = {'os': 'windows', 'browser': 'discord.py', 'device': 'discord.py'}
        start = time.monotonic()
        await self.send(2, {'token': self.token, 'intents': self.intents, 'properties': properties} | extra)
        return await self.until(lambda e: e[2] == 'READY' or e[1] == 9, start)

    async def answer(self, since, timeout=5):
        """What came back after `since`: an op, an event or a close code. Heartbeat ACKs are left out."""
        entry = await self.until(lambda e: e[1] in (7, 9) or e[2] in ('READY', 'RESUMED'), since, timeout)
        if entry:
            return 'INVALID_SESSION d=' + json.dumps(entry[3]) if entry[1] == 9 else entry[2] or f'op {entry[1]}'
        return f'closed with {self.close_code}' if self.closed.is_set() else 'no answer'

    async def close(self, code=1000):
        for task in self._tasks[1:]:
            task.cancel()
        await self.ws.close(code=code)
        await asyncio.wait(self._tasks, timeout=5)


async def logins_left(rest):
    limit = (await rest('GET', '/gateway/bot')).body['session_start_limit']
    return limit['remaining'], limit['total']
