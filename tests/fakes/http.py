"""Discord REST rules and three transports for tests. See specs/fakes-http for the contract."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import socket
import struct
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from decimal import Decimal, ROUND_CEILING
from http import HTTPStatus
from http.client import IncompleteRead, RemoteDisconnected
from typing import Any, Optional, Tuple, cast
from unittest.mock import patch

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, MultiDict
from yarl import URL

from . import payloads
from .forms import JSON, decode, encode, oversized
from .messages import ARRIVALS, SILENT, V2, Invalid, MessageStore, snowflake as _id, unix

AGENT = 'DiscordBot (https://example.invalid, 1.0)'
BOOLEAN = {'true': True, 'True': True, '1': True, 'false': False, 'False': False, '0': False}
MIB = 1024 * 1024
GATEWAY = 'wss://gateway.invalid/'


@dataclass(frozen=True)
class Bucket:
    """Seconds per request by default, or per window with fixed=True."""

    name: str
    limit: int
    seconds: float
    shared: Optional[tuple] = None  # (count, seconds)
    identity: Optional[str] = None  # Accounting key, defaults to the reported hash.
    fixed: bool = False


@dataclass
class Fault:
    """A one-shot plan. An Event gate holds the reply after work. A script can supply any response triple.

    It is for the next request, or for the next one that fits only=(method, full path regex), as in Rest.mount.

    'html' is a 429 from a proxy between the bot and the API. It has a Via header, which the library looks for, as
    every measured reply did. The ban for too many invalid requests, which Limits gives, doesn't have one.

    'cut' carries out the request, and sends the headers. Then the connection ends in the middle of the body, if it has one.

    errno is the number of a 'reset' in memory: 104 on Linux, 54 on macOS and 10054 on Windows, unless the test
    chooses one. The library repeats a POST without a nonce only after 54 and 10054, so without a choice such a
    test differs between systems. On loopback the operating system resets the connection, and gives its own number.
    """

    kind: Any = None  # status, exception, triple, 'drop', 'reset', 'hang', 'html', 'type', 'json', 'cut'
    after: bool = False
    gate: Any = None
    body_delay: float = 0
    delay: float = 0
    only: Optional[tuple] = None
    errno: int = errno.ECONNRESET

    def fits(self, method, path):
        return self.only is None or self.only[0] in (method, '*') and re.fullmatch(self.only[1], path) is not None


@dataclass
class Exchange:
    method: str
    path: str
    query: Any
    body: Any
    headers: Any
    files: dict
    at: float
    ip: str
    fault: Fault
    status: Optional[int] = None
    arrivals: list = field(default_factory=list)


def _error(status, code, message):
    return status, {}, {'code': code, 'message': message}


def _invalid(field, message='Invalid value', *, code='BASE_TYPE_BAD_VALUE'):
    errors = {'_errors': [{'code': code, 'message': message}]}
    for part in reversed(field.split('.') if field else []):
        errors = {part: errors}
    return 400, {}, {'code': 50035, 'message': 'Invalid Form Body', 'errors': errors}


def _invalid_id_list(values, field):
    if not isinstance(values, list):
        return _invalid(field, 'Expected a list')
    seen = set()
    for index, value in enumerate(values):
        if not _id(value):
            return _invalid(f'{field}.{index}')
        ident = int(value)
        if ident in seen:
            return _invalid(
                f'{field}.{index}', 'The set already contains this value', code='SET_TYPE_ALREADY_CONTAINS_VALUE'
            )
        seen.add(ident)
    return None


def _major(path, with_token):
    parts = path.split('/')
    if len(parts) < 3 or parts[1] not in ('channels', 'guilds', 'webhooks'):
        return ()
    if parts[1] == 'webhooks' and with_token:
        return tuple(parts[1:4])
    return tuple(parts[1:3])


def _html(via=None):
    headers = {'Content-Type': 'text/html'}
    if via is not None:
        headers['Via'] = via
    return 429, headers, b'<html>Too many requests</html>'


class Limits:
    """Step buckets, fixed windows and a rolling invalid request log per IP.

    They count on the clock of the transport, or on now(). If a test sets the transport's clock by
    hand, no limit ends until it does. Give the limits time.monotonic then.
    """

    def __init__(
        self,
        *,
        global_limit=50,
        invalid_limit=10000,
        invalid_seconds=600,
        with_token=True,
        rounding=ROUND_CEILING,
        grace=0,
        via: Optional[str] = '1.1 google',
        headers=True,
        charge_shared=True,
        aligned=False,
        code=None,
        now=None,
    ):
        self.now = now
        self.global_limit = global_limit
        self.invalid_limit = invalid_limit
        self.invalid_seconds = invalid_seconds
        self.with_token = with_token
        self.rounding = rounding
        self.grace = Decimal(str(grace))
        self.via = via
        self.headers = headers
        self.charge_shared = charge_shared
        self.aligned = aligned
        self.code = code
        self.routes = []
        self.windows = {}
        self.full = {}
        self.invalid = defaultdict(deque)
        self.global_until = 0.0

    @classmethod
    def measured(cls, *, scale=1, now=None):
        """API v10 samples in specs/discord-behaviour.md. Hash names are local.

        On a real loop the library really sleeps until a bucket has room again. scale=0.01 makes the buckets
        refill 100 times as fast. Those times are not measured, but the docs (Rate Limits) tell apps to read
        the limits from the headers, since they can change. The global limit and the least retry_after stay.
        In memory on fakes.clock no scale is needed, since sleeping takes no time there.
        """
        limits = cls(now=now)
        messages = r'/channels/\d+/messages'
        item = messages + r'/\d+'
        limits.bind(Bucket('send', 5, 1), ('POST', messages))
        limits.bind(Bucket('edit', 5, 1), ('PATCH', item))
        limits.bind(Bucket('message', 5, 1), ('GET', item))
        limits.bind(Bucket('messages', 5, 1), ('GET', messages))
        limits.bind(Bucket('delete', 1000, 0.001), ('DELETE', item))
        limits.bind(Bucket('reactions', 1, 0.25), ('PUT', item + '/reactions/.*'), ('DELETE', item + '/reactions.*'))
        limits.bind(Bucket('webhook', 5, 0.4), ('*', r'/webhooks/\d+/[^/]+(?:/.*)?'))
        commands = r'/applications/\d+/guilds/\d+/commands'
        limits.bind(Bucket('create-command', 5, 4), ('POST', commands))
        limits.bind(Bucket('edit-command', 5, 4), ('PATCH', commands + r'/\d+'))
        limits.bind(Bucket('delete-command', 5, 4), ('DELETE', commands + r'/\d+'))
        limits.bind(Bucket('replace-commands', 2, 30), ('PUT', commands))
        limits.bind(Bucket('gateway-bot', 2, 5, fixed=True), ('GET', '/gateway/bot'))
        limits.routes = [(m, p, replace(bucket, seconds=bucket.seconds * scale)) for m, p, bucket in limits.routes]
        return limits

    def bind(self, bucket, *routes):
        """Routes are (method, full path regex) pairs, without the API prefix. Last match wins."""
        for method, pattern in routes:
            self.routes.append((method, re.compile(pattern), bucket))

    def _time(self, req):
        return Decimal(str(req.at if self.now is None else unix(self.now())))

    def _ms(self, value):
        rounded = value.quantize(Decimal('0.001'), rounding=self.rounding)
        return max(Decimal('0.001'), rounded) if value > 0 else rounded

    def _limited(self, scope, left, headers, *, reset_after=None):
        delay = max(Decimal('0.3'), self._ms(left))
        reset = self._ms(left) if reset_after is None else reset_after
        headers['Retry-After'] = str(int(reset.to_integral_value(rounding=ROUND_CEILING)))
        headers['X-RateLimit-Scope'] = scope
        if scope == 'global':
            headers['X-RateLimit-Global'] = 'true'
        message = 'The resource is being rate limited.' if scope == 'shared' else 'You are being rate limited.'
        data = {'message': message, 'retry_after': float(delay), 'global': scope == 'global'}
        if self.code is not None:
            data['code'] = self.code
        return 429, headers, data

    def _window(self, key, seconds, now):
        used, end = self.windows.get(key, (0, now))
        if now >= end - self.grace:
            length = Decimal(str(seconds))
            start = now - now % length if self.aligned else now
            return 0, start + length
        return used, end

    def _admit(self, bucket, resource, now, retry):
        """Return the limiting scope, first available slot and whether to charge the public bucket."""
        if retry > self.grace:
            return 'user', retry, False
        if bucket.shared:
            count, window = bucket.shared
            shared = 'shared', resource
            consumed, reset = self._window(shared, window, now)
            if consumed >= count:
                return 'shared', reset - now, self.charge_shared
            self.windows[shared] = consumed + 1, reset
        return '', 0, True

    def check(self, req, interaction, bot, version='10'):
        now = self._time(req)
        invalid = self.invalid[req.ip]
        while invalid and invalid[0] <= now - Decimal(str(self.invalid_seconds)):
            invalid.popleft()
        if len(invalid) >= self.invalid_limit:
            return _html()

        user = ('bot', str(bot)) if bot is not None else ('ip', req.ip)
        headers = {} if self.via is None else {'Via': self.via}
        if not interaction:
            key = ('global', user)
            used, end = self._window(key, 1, now)
            if now < Decimal(str(self.global_until)) - self.grace:
                return self._limited('global', Decimal(str(self.global_until)) - now, headers)
            if used >= self.global_limit:
                return self._limited('global', end - now, headers)
            self.windows[key] = used + 1, end

        bucket = next((b for m, p, b in reversed(self.routes) if m in ('*', req.method) and p.fullmatch(req.path)), None)
        if bucket is None:
            return 0, headers, None
        identity = bucket.name if bucket.identity is None else bucket.identity
        resource = identity, _major(req.path, self.with_token)
        key = user, resource
        if bucket.fixed:
            used, end = self._window(key, bucket.seconds, now)
            retry = end - now if used >= bucket.limit else 0
            scope, retry, charge = self._admit(bucket, resource, now, retry)
            if charge:
                used += 1
                self.windows[key] = used, end
            remaining = max(0, bucket.limit - used)
        else:
            step = Decimal(str(bucket.seconds))
            end = max(self.full.get(key, now), now)
            capacity = now + bucket.limit * step
            scope, retry, charge = self._admit(bucket, resource, now, end + step - capacity)
            if charge:
                end += step
                self.full[key] = end
            remaining = max(0, (capacity - end) // step)
        reset_after = self._ms(end - now)
        reset = self._ms(end)
        if version in ('6', '7'):
            reset = reset.to_integral_value(rounding=ROUND_CEILING)
            reset_after = reset_after.to_integral_value(rounding=ROUND_CEILING)
        if self.headers:
            headers.update(
                {
                    'X-RateLimit-Bucket': bucket.name,
                    'X-RateLimit-Limit': str(bucket.limit),
                    'X-RateLimit-Remaining': str(remaining),
                    'X-RateLimit-Reset': str(reset),
                    'X-RateLimit-Reset-After': str(reset_after),
                }
            )
        if scope:
            return self._limited(scope, retry, headers, reset_after=reset_after)
        return 0, headers, None

    def count(self, req, status, headers):
        if status in (401, 403) or (status == 429 and headers.get('X-RateLimit-Scope') != 'shared'):
            if len(self.invalid[req.ip]) < self.invalid_limit:
                self.invalid[req.ip].append(self._time(req))


class Rest:
    """Use as a context manager for strict cleanup or call assert_clean yourself.

    Give it the Gateways of the bots to let them log in with their tokens. Get Gateway Bot then has the
    URL and the session start limit of the calling bot's gateway instead of an unreachable address.
    With delay each reply takes that many seconds after the work, unless a Fault says something else.
    """

    def __init__(
        self,
        *,
        limits=None,
        agent='allow',
        bots=None,
        file_size=20 * MIB,
        bad_token_status=401,
        clock_epoch=1700000000,
        require_thread=True,
        save_quiet=True,
        ids=None,
        gateways=(),
        delay=0,
    ):
        self.delay = delay
        self.limits = limits if limits is not None else Limits.measured()
        if agent not in ('strict', 'allow'):
            raise ValueError(agent)
        self.agent = agent
        self.gateways = {gateway.user['id']: gateway for gateway in gateways}
        if self.gateways:
            bots = {**{gateway.token: id for id, gateway in self.gateways.items()}, **(bots or {})}
        self.bots = {'bot': '1'} if bots is None else bots
        self.file_size = file_size
        self.bad_token_status = bad_token_status
        self.clock_epoch = clock_epoch
        self.require_thread = require_thread
        self.save_quiet = save_quiet
        self.session_start = dict(total=1000, remaining=1000, reset_after=86400000, max_concurrency=1)
        self.shards = 1
        self.hooks = {}
        self.forums = set()
        self.threads = {}
        self.members = {}
        self.emojis = {}
        self.store = MessageStore(ids=ids)
        self.ids = self.store.ids
        self.messages = self.store.messages
        self.replies = defaultdict(list)
        self.mounts = []
        self.requests = []
        self.violations = []
        self.expected = deque()
        self.plans = deque()
        self._lock = threading.Lock()

    def __enter__(self):
        return self

    def __exit__(self, kind, *args):
        if kind is None:
            self.assert_clean()

    def expect(self, *statuses):
        """Expect these client errors in order. Ordinary quota responses are not violations."""
        self.expected.extend(statuses)

    def assert_clean(self):
        assert not self.violations, '\n'.join(self.violations)
        assert not self.expected, f'Missing client errors {self.expected}'
        assert not self.plans, f'Unused plans {self.plans}'

    def webhook(self, id=1, token='hook', channel=2, **fields):
        hook = dict(id=str(id), token=token, channel_id=str(channel), type=1, name='hook', avatar=None, application_id=None)
        hook.update(fields)
        payloads.validate('webhook', hook)
        self.hooks[str(id)] = hook
        return hook

    def mount(self, handler, *routes, interaction=False, auth=False, caller=False):
        """Delegate (method, path regex) pairs. Mark followup routes interaction=True.

        With caller=True, the handler gets the ID of the calling bot as bot=. It is None without a valid bot token.
        """
        handle = handler.handle
        for method, pattern in routes:
            self.mounts.append((method, re.compile(pattern), handle, interaction, auth, caller))

    def handle(self, method, path, query, body, now, **kwargs) -> Tuple[Optional[int], CIMultiDict, Any]:
        return self.exchange(method, path, query, body, now, **kwargs)[1]

    def exchange(self, method, path, query, body, now, *, headers=None, files=None, ip='127.0.0.1', size=0, malformed=None):
        with self._lock:
            version = '10'
            prefix = re.match(r'^/api(?:/v([0-9]+))?(?=/|$)', path)
            if prefix:
                version = prefix[1] or '6'
                path = path[prefix.end() :]
            index = next((i for i, plan in enumerate(self.plans) if plan.fits(method, path)), None)
            if index is None:
                plan = Fault(delay=self.delay)
            else:
                plan = self.plans[index]
                del self.plans[index]
            req = Exchange(
                method,
                path,
                deepcopy(query),
                deepcopy(body),
                CIMultiDict(headers or {}),
                deepcopy(files or {}),
                now(),
                ip,
                plan,
            )
            if req.at < payloads.EPOCH.timestamp():
                req.at += self.clock_epoch
            self.requests.append(req)
            fault = plan.kind
            result = None
            if fault in ('json', 'type', 'cut', None) or plan.after:
                token = ARRIVALS.set(req.arrivals)
                try:
                    result = self._serve(req, version, size, malformed, now)
                finally:
                    ARRIVALS.reset(token)
                status, response_headers, data = result
                self.limits.count(req, status, CIMultiDict(response_headers))
                if 400 <= status < 500 and status != 429:
                    if self.expected and self.expected[0] == status:
                        self.expected.popleft()
                    else:
                        self.violations.append(f'{method} {path} returned {status} {data}')
            if isinstance(fault, int):
                result = _error(fault, 0, 'Server error')
            elif isinstance(fault, tuple):
                result = fault
            elif fault == 'html':
                result = _html(self.limits.via)
            elif fault in ('drop', 'reset', 'hang') or isinstance(fault, Exception):
                return req, (None, CIMultiDict(), None)
            elif fault == 'json':
                result = status, response_headers, b'{'
            elif fault == 'type':
                result = status, {**response_headers, 'Content-Type': 'text/plain'}, data
            if result is None:
                raise ValueError(f'Unknown fault {fault!r}')
            status, response_headers, data = result
            req.status = status
            response_headers = CIMultiDict(response_headers)
            if data is not None:
                response_headers.setdefault('Content-Type', JSON)
            return req, (status, response_headers, deepcopy(data))

    def _serve(self, req, version, size, malformed, now):
        m, path = req.method, req.path
        mount = next((r for r in self.mounts if r[0] in (m, '*') and r[1].fullmatch(path)), None)
        interaction = path.startswith('/interactions/') or bool(mount and mount[3])
        token = req.headers.get('Authorization', '')
        bot = self.bots.get(token[4:]) if token.startswith('Bot ') else None
        if not mount and re.fullmatch(r'/webhooks/\d+/[^/]+(?:/messages/\d+)?', path):
            for field in ('wait', 'with_components'):
                if field in req.query and req.query[field] not in BOOLEAN:
                    status, headers, data = _invalid(field)
                    if self.limits.via is not None:
                        headers['Via'] = self.limits.via
                    return status, headers, data
        status, headers, data = self.limits.check(req, interaction, bot, version)
        if status:
            return status, headers, data

        agent = req.headers.get('User-Agent', '')
        if version not in ('6', '7', '8', '9', '10'):
            result = _error(400, 50041, 'Invalid API version')
        elif self.agent == 'strict' and not re.match(r'DiscordBot \(https?://[^\s,]+, [^)\s]+\)', agent):
            result = _error(403, 40333, 'Expected DiscordBot (URL, version) User-Agent')
        elif malformed:
            result = _invalid('', malformed)
        elif not mount and oversized(m, path, size):
            result = _error(400, 40005, 'Request entity too large')
        else:
            result = self._dispatch(req, mount, now, bot)
        status, extra, data = result
        headers.update(extra)
        return status, headers, data

    def _dispatch(self, req, mount, now, bot):
        m, path = req.method, req.path
        hook = re.fullmatch(r'/webhooks/([0-9]+)(?:/([^/]+)(?:/messages/([0-9]+))?)?', path)
        channel = re.fullmatch(r'/channels/([0-9]+)/messages(?:/([0-9]+))?', path)
        public = path == '/gateway' or (hook and hook[2])
        if (mount[4] if mount else not public) and bot is None:
            return _error(401, 40001, 'Unauthorized')
        told = {'bot': bot} if mount and mount[5] else {}
        if mount:
            return mount[2](m, path, deepcopy(req.query), deepcopy(req.body), now, files=deepcopy(req.files), **told)
        if m == 'GET':
            gateway = self.gateways.get(str(bot))
            if path == '/gateway':
                # Discord has one URL for all bots. This route needs no token, so any of ours will do.
                for any_gateway in (gateway, *self.gateways.values()):
                    if any_gateway:
                        return 200, {}, dict(url=any_gateway.url)
                return 200, {}, dict(url=GATEWAY)
            if path == '/gateway/bot':
                for field in ('total', 'remaining', 'reset_after', 'max_concurrency'):
                    if type(self.session_start[field]) is not int:
                        raise ValueError(f'Expected integer session_start_limit.{field}')
                if type(self.shards) is not int:
                    raise ValueError('Invalid gateway metadata')
                if gateway:
                    return 200, {}, dict(url=gateway.url, shards=self.shards, session_start_limit=gateway.limit())
                return 200, {}, dict(url=GATEWAY, shards=self.shards, session_start_limit=self.session_start)
            if path == '/users/@me':
                return 200, {}, payloads.current_user(payloads.user(bot, bot=True))
            if path in ('/applications/@me', '/oauth2/applications/@me'):
                return 200, {}, payloads.current_application(payloads.user(bot, bot=True))

        if req.body is not None and not isinstance(req.body, dict):
            return _invalid('', 'Expected an object')
        if hook:
            return self._webhook(req, *hook.groups())
        if channel:
            if not _id(channel[1]):
                return _invalid('channel_id')
            return self._message(req, channel[1], channel[2], bot=str(bot))
        bulk = re.fullmatch(r'/channels/([0-9]+)/messages/bulk-delete', path)
        if bulk and m == 'POST':
            if not _id(bulk[1]):
                return _invalid('channel_id')
            return self._bulk_delete(req, bulk[1])
        member = re.fullmatch(r'/guilds/([0-9]+)/members/([0-9]+)', path)
        if member and m == 'PATCH' and 'roles' in (req.body or {}):
            return self._edit_member_roles(req.body['roles'], *member.groups())
        emoji = re.fullmatch(r'/guilds/([0-9]+)/emojis(?:/([0-9]+))?', path)
        if emoji and (m == 'PATCH' if emoji[2] else m == 'POST'):
            return self._write_emoji(req, *emoji.groups(), bot=str(bot))
        if path in ('/gateway', '/gateway/bot', '/users/@me', '/applications/@me'):
            return _error(405, 0, 'Method not allowed')
        return _error(404, 0, 'Unexpected route')

    def _bulk_delete(self, req, channel):
        ids = (req.body or {}).get('messages')
        invalid = _invalid_id_list(ids, 'messages')
        if invalid:
            return invalid
        if not 2 <= len(ids) <= 100:
            return _invalid('messages', 'Must be between 2 and 100 in length.', code='BASE_TYPE_BAD_LENGTH')
        self.store.delete_bulk(channel, [str(int(ident)) for ident in ids])
        return 204, {}, None

    def _edit_member_roles(self, roles, guild_id, user_id):
        member = self.members.get((guild_id, user_id))
        if member is None:
            return _error(404, 10007, 'Unknown Member')
        invalid = _invalid_id_list(roles, 'roles')
        if invalid:
            return invalid
        member['roles'] = [str(int(role)) for role in roles]
        return 200, {}, member

    def _write_emoji(self, req, guild_id, emoji_id, *, bot):
        body = req.body or {}
        if emoji_id is None:
            if not isinstance(body.get('name'), str):
                return _invalid('name')
            if not isinstance(body.get('image'), str):
                return _invalid('image')
            emoji = dict(roles=[], user=payloads.user(bot, bot=True))
        else:
            emoji = self.emojis.get((guild_id, emoji_id))
            if emoji is None:
                return _error(404, 10014, 'Unknown Emoji')
        if 'roles' in body:
            roles = body['roles']
            invalid = _invalid_id_list(roles, 'roles')
            if invalid:
                return invalid
            emoji['roles'] = [str(int(role)) for role in roles]
        if 'name' in body:
            emoji['name'] = body['name']
        if emoji_id is None:
            emoji_id = self.ids(req.at)
            emoji['id'] = emoji_id
            self.emojis[guild_id, emoji_id] = emoji
            return 201, {}, emoji
        return 200, {}, emoji

    def _webhook(self, req, id, token, message_id):
        hook = self.hooks.get(id)
        if not hook:
            return _error(404, 10015, 'Unknown Webhook')
        if token and hook['token'] != token:
            return _error(self.bad_token_status, 50027, 'Invalid webhook token')
        body = req.body or {}
        if message_id is None and req.method != 'POST':
            if req.method == 'DELETE':
                del self.hooks[id]
                return 204, {}, None
            if req.method == 'PATCH':
                if 'channel_id' in body:
                    if token or not _id(body['channel_id']):
                        return _invalid('channel_id')
                if 'name' in body and not (isinstance(body['name'], str) and 1 <= len(body['name']) <= 80):
                    return _invalid('name')
                if body.get('avatar') is not None and not isinstance(body['avatar'], str):
                    return _invalid('avatar')
                for field in ('channel_id', 'name', 'avatar'):
                    if field in body:
                        hook[field] = str(body[field]) if field == 'channel_id' else body[field]
            elif req.method != 'GET':
                return _error(405, 0, 'Method not allowed')
            payloads.validate('webhook', hook)
            result = hook.copy()
            if token:
                result.pop('user', None)
            return 200, {}, result
        if not token:
            return _error(405, 0, 'Method not allowed')
        channel = hook['channel_id']
        thread = req.query.get('thread_id')
        if thread is not None and not _id(thread):
            return _invalid('thread_id')
        name = body.get('thread_name')
        if req.method == 'POST':
            if channel in self.forums and not (thread or name):
                return _error(400, 220001, 'Thread required')
            if thread and name:
                return _error(400, 220002, 'Choose one thread')
            if name and channel not in self.forums:
                return _error(400, 220003, 'Not a forum')
            if name:
                if not isinstance(name, str):
                    return _invalid('thread_name')
                thread = self.ids(req.at)
        if thread and not (name and req.method == 'POST') and self.threads.get(thread, {}).get('parent_id') != channel:
            return _invalid('thread_id')
        if message_id and thread is None and not self.require_thread and message_id in self.messages:
            parent = self.messages[message_id]['channel_id']
            if self.threads.get(parent, {}).get('parent_id') == channel:
                thread = parent
        quiet = req.method == 'POST' and not BOOLEAN[req.query.get('wait', 'false')] and not req.files
        commit = not quiet or self.save_quiet
        result = self._message(req, thread or channel, message_id, hook=hook, commit=commit)
        if req.method == 'POST' and result[0] == 200:
            if thread and commit:
                if name:
                    self.threads[thread] = dict(parent_id=channel, name=name, archived=False)
                else:
                    self.threads[thread]['archived'] = False
            if quiet:
                return 204, {}, None
        return result

    def _message(self, req, channel, message_id, *, bot=None, hook=None, commit=True):
        m, body = req.method, req.body or {}
        old = self.messages.get(message_id)
        creating = message_id is None
        if m not in (('POST',) if creating else ('GET', 'PATCH', 'DELETE')):
            return _error(405, 0, 'Method not allowed')
        if not creating:
            if not old or old['channel_id'] != channel or (hook and old.get('webhook_id') != hook['id']):
                return _error(404, 10008, 'Unknown Message')
            if m == 'GET':
                return 200, {}, old
            if not hook and (old['author']['id'] != bot or 'webhook_id' in old):
                return _error(403, 50005 if m == 'PATCH' else 50013, 'Not the author')
            if m == 'DELETE':
                self.store.delete(old)
                return 204, {}, None

        fields = {}
        author = None
        interactive = not hook or hook['application_id'] is not None
        if not interactive and not BOOLEAN[req.query.get('with_components', 'false')]:
            body = {key: value for key, value in body.items() if key != 'components'}
        if creating and hook:
            username = body.get('username', hook['name'])
            if not (isinstance(username, str) and len(username) <= 80):
                return _invalid('username')
            avatar_url = body.get('avatar_url')
            if avatar_url is not None and not isinstance(avatar_url, str):
                return _invalid('avatar_url')
            if avatar_url:
                try:
                    url = URL(avatar_url)
                    if url.scheme not in ('http', 'https') or not url.host:
                        return _invalid('avatar_url')
                except ValueError:
                    return _invalid('avatar_url')
            avatar = None if avatar_url else hook['avatar']
            author = payloads.user(hook['id'], username=username or 'hook', avatar=avatar, bot=True)
            fields['webhook_id'] = hook['id']
            if interactive:
                fields['application_id'] = hook['application_id']
        elif creating:
            author = payloads.user(bot, bot=True)
        try:
            write_options = dict(
                author=author,
                fields=fields,
                files=req.files,
                limit=self.file_size,
                mask=4 | SILENT | V2 if hook and creating else None,
                allow_stickers=not hook,
                incoming=bool(hook),
                interactive=interactive,
                commit=commit,
            )
            if creating and not hook:
                message, fresh = self.store.send(body, req.at, channel, **write_options)
                if fresh:
                    self.replies[req.headers['Authorization'][4:]].append(message['content'])
            else:
                message = self.store.write(body, req.at, channel, previous=old, **write_options)
        except Invalid as exc:
            if exc.code != 50035:
                return _error(exc.status, exc.code, str(exc))
            return _invalid(exc.field, str(exc))
        return 200, {}, message


# All three adapters use the same byte parser. Only the adapters touch clocks, streams or sockets.
def _wire(rules, method, url, headers, raw, now, ip='127.0.0.1'):
    malformed = None
    try:
        body, files = decode(headers, raw)
    except (ValueError, RecursionError) as exc:
        malformed = str(exc)
        body, files = None, {}
    req, (status, headers, body) = rules.exchange(
        method,
        url.path,
        MultiDict(url.query),
        body,
        now,
        headers=headers,
        files=files,
        size=len(raw),
        malformed=malformed,
        ip=ip,
    )
    data = b'' if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
    return req, status, headers, data


async def _wait(req):
    for arrived in dict.fromkeys(req.arrivals):
        await arrived()
    plan = req.fault
    if plan.gate is not None:
        if not isinstance(plan.gate, asyncio.Event):
            raise TypeError('An async gate must be an asyncio.Event')
        await plan.gate.wait()
    if plan.kind == 'hang':
        await asyncio.Future()
    if plan.delay:
        await asyncio.sleep(plan.delay)


def _remaining(deadline, read_timeout):
    if deadline is None:
        return read_timeout
    remaining = deadline - asyncio.get_running_loop().time()
    return remaining if read_timeout is None else min(read_timeout, remaining)


class FakeResponse:
    def __init__(
        self,
        status,
        headers,
        data,
        body_delay=0,
        *,
        deadline=None,
        read_timeout=None,
        info=None,
        wait=asyncio.wait_for,
        is_cut=False,
    ):
        self.wait = wait
        self.is_cut = is_cut
        self.deadline = deadline
        self.read_timeout = read_timeout
        self.info = info
        self.status = status
        self.headers = CIMultiDict(headers)
        self.reason = HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else 'Unknown'
        self.body = data
        self.body_delay = body_delay

    async def read(self):
        if self.body_delay and self.body:
            await self.wait(asyncio.sleep(self.body_delay), _remaining(self.deadline, self.read_timeout))
            self.body_delay = 0
        if self.is_cut and self.body:
            raise aiohttp.ClientPayloadError('Response payload is not completed')
        return self.body

    async def text(self, encoding=None):
        return (await self.read()).decode(encoding or 'utf-8')

    async def json(self, *, encoding=None, loads=json.loads, content_type: Optional[str] = JSON) -> Any:
        raw = await self.read()
        mime = self.headers.get('Content-Type', '').split(';')[0].strip().lower()
        if content_type and content_type != mime and not (content_type == JSON and mime.endswith('+json')):
            raise aiohttp.ContentTypeError(
                cast(Any, self.info), (), status=self.status, headers=self.headers, message=f'Unexpected mimetype: {mime}'
            )
        return loads(raw.decode(encoding or 'utf-8')) if raw.strip() else None


class FakeSession:
    def __init__(self, rules, *, now=None, headers=None):
        self.rules = rules
        self.now = now or time.time
        self.headers = CIMultiDict(headers or {})
        self.timeout = aiohttp.ClientTimeout()  # Only what a request asks for counts
        self.closed = False
        self._pending = set()

    async def _during(self, operation, timeout):
        # Only cancel the simulated I/O. Cancellation of the calling task
        # must still propagate to the caller as CancelledError.
        if self.closed:
            operation.close()
            raise aiohttp.ServerDisconnectedError()
        task = asyncio.create_task(operation)
        self._pending.add(task)
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if not done:
                raise asyncio.TimeoutError()
            if task.cancelled() and self.closed:
                raise aiohttp.ServerDisconnectedError()
            return task.result()
        finally:
            self._pending.discard(task)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @asynccontextmanager
    async def request(self, method, url, *, headers=None, params=None, data=None, **kwargs):
        if self.closed:
            raise RuntimeError('Session is closed')
        h = self.headers.copy()
        h.update(headers or {})
        h.setdefault('User-Agent', aiohttp.http.SERVER_SOFTWARE)
        timeout = kwargs.get('timeout')
        if timeout is not None and not isinstance(timeout, (int, float, aiohttp.ClientTimeout)):
            raise TypeError('Use seconds or aiohttp.ClientTimeout')
        if not isinstance(timeout, aiohttp.ClientTimeout):
            timeout = aiohttp.ClientTimeout(total=timeout)
        deadline = asyncio.get_running_loop().time() + timeout.total if timeout.total else None
        read_timeout = timeout.sock_read or None
        if 'json' in kwargs:
            data = json.dumps(kwargs['json'])
            h.setdefault('Content-Type', JSON)
        if isinstance(data, aiohttp.FormData):
            raw = await self._during(encode(h, data), _remaining(deadline, None))
        else:
            raw = await encode(h, data)
        url = URL(url)
        if params:
            url = url.with_query([*url.query.items(), *URL().with_query(params).query.items()])
        req, status, response_headers, body = _wire(self.rules, method, url, h, raw, self.now)
        # Even an immediate reply gives other tasks a chance to cancel the request.
        await self._during(_wait(req), _remaining(deadline, read_timeout))
        if isinstance(req.fault.kind, Exception):
            raise req.fault.kind
        if req.fault.kind == 'drop':
            raise aiohttp.ServerDisconnectedError()
        if req.fault.kind == 'reset':
            raise ConnectionResetError(req.fault.errno, 'Reset by fake')
        info = aiohttp.RequestInfo(url, method, cast(Any, h), url)
        yield FakeResponse(
            status,
            response_headers,
            body,
            req.fault.body_delay,
            deadline=deadline,
            read_timeout=read_timeout,
            info=info,
            wait=self._during,
            is_cut=req.fault.kind == 'cut',
        )

    def get(self, url, **kwargs):
        return self.request('GET', url, **kwargs)

    async def close(self):
        self.closed = True
        pending = self._pending.copy()
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def __aenter__(self):
        return self

    async def __aexit__(self, kind, *args):
        await self.close()
        if kind is None:
            self.rules.assert_clean()


def FakeSyncSession(rules, *, now=None, sleep=None, headers=None):
    """requests is an optional dependency. Prepare real requests but never send them."""
    import requests
    from urllib3.exceptions import ProtocolError

    class Cut:
        def __init__(self, data):
            self.data = data

        def stream(self, *args, **kwargs):
            yield self.data[: len(self.data) // 2]
            raise ProtocolError('Connection broken: IncompleteRead', IncompleteRead(b'', len(self.data)))

        def close(self):
            pass

    class Session(requests.Session):
        def __init__(self):
            super().__init__()
            self.trust_env = False
            self.headers.update(headers or {})
            self.closed = threading.Event()
            self.gates = defaultdict(int)
            self.lock = threading.Lock()

        def wait(self, gate, timeout):
            if not isinstance(gate, threading.Event):
                raise TypeError('A sync gate must be a threading.Event')
            with self.lock:
                if self.closed.is_set():
                    raise requests.ConnectionError('Session is closed')
                self.gates[gate] += 1
            try:
                ready = gate.wait(timeout)
                if self.closed.is_set():
                    raise requests.ConnectionError('Session is closed')
                if not ready:
                    raise requests.ReadTimeout()
            finally:
                with self.lock:
                    self.gates[gate] -= 1
                    if not self.gates[gate]:
                        del self.gates[gate]

        def delay(self, duration, timeout):
            if not duration:
                return
            elapsed = duration if timeout is None else min(duration, max(0, timeout))
            if sleep is None:
                if self.closed.wait(elapsed):
                    raise requests.ConnectionError('Session is closed')
            else:
                sleep(elapsed)
            if timeout is not None and duration >= timeout:
                raise requests.ReadTimeout()

        def send(self, request, **kwargs):
            if self.closed.is_set():
                raise requests.ConnectionError('Session is closed')
            read_timeout = kwargs.get('timeout')
            if isinstance(read_timeout, tuple):
                _, read_timeout = read_timeout
            timeout = read_timeout
            raw = request.body or b''
            if isinstance(raw, str):
                raw = raw.encode()
            req, status, h, data = _wire(
                rules, request.method, URL(str(request.url)), CIMultiDict(request.headers), raw, now or time.time
            )
            plan = req.fault
            if plan.gate is not None:
                start = time.monotonic()
                self.wait(plan.gate, timeout)
                if timeout is not None:
                    timeout -= time.monotonic() - start
            if plan.kind == 'hang':
                if not self.closed.wait(timeout):
                    raise requests.ReadTimeout()
                raise requests.ConnectionError('Session is closed')
            self.delay(plan.delay, timeout)
            if isinstance(plan.kind, Exception):
                raise plan.kind
            if plan.kind in ('drop', 'reset'):
                cause = RemoteDisconnected('Remote end closed connection without response')
                if plan.kind == 'reset':
                    cause = ConnectionResetError(plan.errno, 'Reset by fake')
                raise requests.ConnectionError(ProtocolError('Connection aborted.', cause))
            if data:
                self.delay(plan.body_delay, read_timeout)
            response = requests.Response()
            response.status_code = status
            response.headers.update(h)
            response.reason = FakeResponse(status, h, data).reason
            if plan.kind == 'cut' and data:
                response.raw = Cut(data)  # type: ignore
                if not kwargs.get('stream'):
                    response.content
            else:
                response._content = data
                response._content_consumed = True
            response.encoding = 'utf-8'
            return response

        def close(self):
            with self.lock:
                self.closed.set()
                for gate in self.gates:
                    gate.set()
            super().close()

        def __exit__(self, kind, *args):
            self.close()
            if kind is None:
                rules.assert_clean()

    return Session()


@contextmanager
def memory(rules, *, now=None):
    """Clients that log in within this context get a FakeSession, so they can run on fakes.clock.

    For their websockets use fakes.gateway.Server.running(memory=True, login=False).
    """
    with patch.object(aiohttp, 'ClientSession', lambda **_: FakeSession(rules, now=now)):
        yield
    rules.assert_clean()


def _reset(transport):
    sock = transport.get_extra_info('socket')
    linger = struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
    transport.abort()
    if os.name == 'nt' and hasattr(transport, '_loop_reading'):
        # Proactor calls shutdown before close, turning an abortive close into FIN.
        # Pending reads are cancelled by abort. Let the scheduled cleanup close
        # the original socket through a view with no shutdown method.
        class CloseOnly:
            close = transport._sock.close
            fileno = transport._sock.fileno

        transport._sock = CloseOnly()


@asynccontextmanager
async def server(rules, *, now=None):
    """Bind only to loopback. Use sync clients in a worker thread when the server runs on this loop."""
    from discord.http import Route

    tasks = set()

    async def answer(request):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            try:
                raw = await request.read()
            except (ConnectionResetError, BrokenPipeError):
                return web.Response()
            req, status, headers, data = _wire(
                rules,
                request.method,
                request.rel_url,
                CIMultiDict(request.headers),
                raw,
                now or time.time,
                request.remote,
            )
            await _wait(req)
            if req.fault.kind in ('drop', 'reset') or isinstance(req.fault.kind, Exception):
                transport = request.transport
                if transport is None or transport.is_closing():
                    return web.Response()
                if req.fault.kind == 'reset' or isinstance(req.fault.kind, ConnectionResetError):
                    _reset(transport)
                else:
                    transport.close()
                return web.Response()
            if req.fault.kind == 'cut' and data:
                response = web.StreamResponse(status=status, headers=headers)
                response.content_length = len(data)
                await response.prepare(request)
                await response.write(data[: len(data) // 2])
                if request.transport is not None:
                    request.transport.close()
                return response
            if req.fault.body_delay and data:
                response = web.StreamResponse(status=status, headers=headers)
                response.content_length = len(data)
                try:
                    await response.prepare(request)
                    await asyncio.sleep(req.fault.body_delay)
                    await response.write_eof(data)
                except (ConnectionResetError, BrokenPipeError):
                    # The peer can time out after the headers arrive.
                    if request.transport is not None and not request.transport.is_closing():
                        raise
                return response
            return web.Response(status=status, headers=headers, body=data if data else None)
        except Exception as exc:
            rules.violations.append(f'Server error {exc!r}')
            raise
        finally:
            tasks.discard(task)

    app = web.Application(client_max_size=0)
    app.router.add_route('*', '/{path:.*}', answer)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        base = f'http://127.0.0.1:{runner.addresses[0][1]}/api/v10'
        with patch.object(Route, 'BASE', base):
            yield base
    finally:
        for task in tasks:
            task.cancel()
        await runner.cleanup()
    rules.assert_clean()
