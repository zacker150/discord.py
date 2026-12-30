"""Discord REST rules and three transports for tests. See specs/fakes-http for the contract."""

from __future__ import annotations

import asyncio
import datetime
import errno
import io
import json
import os
import re
import socket
import struct
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from typing import Any, Optional, Tuple, cast
from urllib.parse import parse_qsl, quote, urlencode
from unittest.mock import patch

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, MultiDict
from yarl import URL

from . import payloads

JSON = 'application/json'
AGENT = 'DiscordBot (https://example.invalid, 1.0)'
BOOLEAN = {'true': True, 'True': True, '1': True, 'false': False, 'False': False, '0': False}
MIB = 1024 * 1024


@dataclass(frozen=True)
class Bucket:
    name: str
    limit: int
    seconds: float
    shared: Optional[tuple] = None  # (count, seconds)


@dataclass
class Fault:
    """A one-shot plan. An Event gate holds the reply after work. A script can supply any response triple."""

    kind: Any = None  # status, exception, triple, 'drop', 'reset', 'hang', 'html', 'type', 'json'
    after: bool = False
    gate: Any = None
    body_delay: float = 0
    delay: float = 0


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


def _suppressed(data):
    return data.get('flags', 0) & 4


def _error(status, code, message):
    return status, {}, {'code': code, 'message': message}


def _invalid(field, message='Invalid value'):
    errors = {'_errors': [{'code': 'BASE_TYPE_BAD_VALUE', 'message': message}]}
    for part in reversed(field.split('.') if field else []):
        errors = {part: errors}
    return 400, {}, {'code': 50035, 'message': 'Invalid Form Body', 'errors': errors}


def _id(value):
    return bool(re.fullmatch(r'[0-9]{1,20}', str(value))) and int(value) < 2**64


def _major(path, with_token):
    parts = path.split('/')
    if len(parts) < 3 or parts[1] not in ('channels', 'guilds', 'webhooks'):
        return ()
    if parts[1] == 'webhooks' and with_token:
        return tuple(parts[1:4])
    return tuple(parts[1:3])


def _html():
    return 429, {'Content-Type': 'text/html'}, b'<html>Too many requests</html>'


class Limits:
    """Fixed quota windows starting at first use, plus a rolling invalid request log per IP."""

    def __init__(
        self,
        *,
        global_limit=50,
        invalid_limit=10000,
        invalid_seconds=600,
        with_token=True,
        rounding=ROUND_CEILING,
        via: Optional[str] = '1.1 google',
        headers=True,
        charge_shared=True,
        aligned=False,
        restricted=_html,
        code=None,
    ):
        self.global_limit = global_limit
        self.invalid_limit = invalid_limit
        self.invalid_seconds = invalid_seconds
        self.with_token = with_token
        self.rounding = rounding
        self.via = via
        self.headers = headers
        self.charge_shared = charge_shared
        self.aligned = aligned
        self.restricted = restricted
        self.code = code
        self.routes = []
        self.windows = {}
        self.invalid = defaultdict(deque)
        self.global_until = 0.0

    def bind(self, bucket, *routes):
        """Routes are (method, full path regex) pairs, without the API prefix. Last match wins."""
        for method, pattern in routes:
            self.routes.append((method, re.compile(pattern), bucket))

    def _ms(self, value):
        return value.quantize(Decimal('0.001'), rounding=self.rounding)

    def _limited(self, scope, left, headers):
        delay = self._ms(left)
        headers['Retry-After'] = str(int(left.to_integral_value(rounding=ROUND_CEILING)))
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
        if now >= end:
            length = Decimal(str(seconds))
            start = now - now % length if self.aligned else now
            return 0, start + length
        return used, end

    def check(self, req, interaction):
        now = Decimal(str(req.at))
        invalid = self.invalid[req.ip]
        while invalid and invalid[0] <= now - Decimal(str(self.invalid_seconds)):
            invalid.popleft()
        if len(invalid) >= self.invalid_limit:
            return self.restricted()

        user = ('auth', req.headers['Authorization']) if 'Authorization' in req.headers else ('ip', req.ip)
        headers = {} if self.via is None else {'Via': self.via}
        if not interaction:
            key = ('global', user)
            used, end = self._window(key, 1, now)
            if now < Decimal(str(self.global_until)):
                return self._limited('global', Decimal(str(self.global_until)) - now, headers)
            if used >= self.global_limit:
                return self._limited('global', end - now, headers)
            self.windows[key] = used + 1, end

        bucket = next((b for m, p, b in reversed(self.routes) if m in ('*', req.method) and p.fullmatch(req.path)), None)
        if bucket is None:
            return 0, headers, None
        resource = bucket.name, _major(req.path, self.with_token)
        key = user, resource
        used, end = self._window(key, bucket.seconds, now)
        scope = ''
        retry = end - now
        if used >= bucket.limit:
            scope = 'user'
        elif bucket.shared:
            count, window = bucket.shared
            shared = 'shared', resource
            consumed, reset = self._window(shared, window, now)
            if consumed >= count:
                scope = 'shared'
                retry = reset - now
            else:
                self.windows[shared] = consumed + 1, reset
        if not scope or (scope == 'shared' and self.charge_shared):
            used += 1
            self.windows[key] = used, end
        if self.headers:
            headers.update(
                {
                    'X-RateLimit-Bucket': bucket.name,
                    'X-RateLimit-Limit': str(bucket.limit),
                    'X-RateLimit-Remaining': str(bucket.limit - used),
                    'X-RateLimit-Reset': str(self._ms(end)),
                    'X-RateLimit-Reset-After': str(self._ms(end - now)),
                }
            )
        if scope:
            return self._limited(scope, retry, headers)
        return 0, headers, None

    def count(self, req, status, headers):
        if status in (401, 403) or (status == 429 and headers.get('X-RateLimit-Scope') != 'shared'):
            if len(self.invalid[req.ip]) < self.invalid_limit:
                self.invalid[req.ip].append(Decimal(str(req.at)))


class Rest:
    """Use as a context manager for strict cleanup or call assert_clean yourself."""

    def __init__(
        self,
        *,
        limits=None,
        agent='strict',
        default_version=10,
        gateway='wss://gateway.invalid/',
        bots=None,
        nonce_seconds=180,
        file_size=20 * MIB,
        bad_token_status=401,
        legacy_application=True,
        clock_epoch=1700000000,
        require_thread=True,
        save_quiet=True,
    ):
        self.limits = limits or Limits()
        if agent not in ('strict', 'allow'):
            raise ValueError(agent)
        self.agent = agent
        self.default_version = default_version
        self.gateway = gateway
        self.bots = {'bot': '1'} if bots is None else bots
        self.nonce_seconds = nonce_seconds
        self.file_size = file_size
        self.bad_token_status = bad_token_status
        self.legacy_application = legacy_application
        self.clock_epoch = clock_epoch
        self.require_thread = require_thread
        self.save_quiet = save_quiet
        self.session_start = dict(total=1000, remaining=1000, reset_after=86400000, max_concurrency=1)
        self.shards = 1
        self.hooks = {}
        self.forums = set()
        self.threads = {}
        self.messages = {}
        self.nonces = {}
        self.replies = defaultdict(list)
        self.mounts = []
        self.requests = []
        self.violations = []
        self.expected = deque()
        self.plans = deque()
        self._last_id = 0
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

    def mount(self, handler, *routes, interaction=False, auth=False):
        """Delegate (method, path regex) pairs. Mark followup routes interaction=True."""
        handle = getattr(handler, 'handle', None) or handler.request
        for method, pattern in routes:
            self.mounts.append((method, re.compile(pattern), handle, interaction, auth))

    def _new_id(self, at):
        self._last_id = max(self._last_id + 1, int(payloads.snowflake(at)))
        return str(self._last_id)

    def handle(self, method, path, query, body, now, **kwargs) -> Tuple[Optional[int], CIMultiDict, Any]:
        return self.exchange(method, path, query, body, now, **kwargs)[1]

    def exchange(self, method, path, query, body, now, *, headers=None, files=None, ip='127.0.0.1', size=0, malformed=None):
        with self._lock:
            version = str(self.default_version)
            prefix = re.match(r'^/api(?:/v([0-9]+))?(?=/|$)', path)
            if prefix:
                version = prefix[1] or version
                path = path[prefix.end() :]
            plan = self.plans.popleft() if self.plans else Fault()
            req = Exchange(method, path, query, body, CIMultiDict(headers or {}), files or {}, now(), ip, plan)
            if req.at < payloads.EPOCH.timestamp():
                req.at += self.clock_epoch
            self.requests.append(req)
            fault = plan.kind
            result = None
            if fault in ('json', 'type', None) or plan.after:
                result = self._serve(req, version, size, malformed, now)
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
                result = _html()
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
        status, headers, data = self.limits.check(req, interaction)
        if status:
            return status, headers, data

        agent = req.headers.get('User-Agent', '')
        if version not in ('6', '7', '8', '9', '10'):
            result = _error(400, 50041, 'Invalid API version')
        elif self.agent == 'strict' and not re.match(r'DiscordBot \(https?://[^\s,]+, [^)\s]+\)', agent):
            result = _error(403, 40333, 'Expected DiscordBot (URL, version) User-Agent')
        elif malformed:
            result = _invalid('', malformed)
        elif size > 25 * MIB and m == 'POST' and re.fullmatch(r'/channels/\d+/messages', path):
            result = _error(400, 40005, 'Request entity too large')
        elif any(len(data) > self.file_size for _, data in req.files.values()):
            result = _error(400, 50045, 'File too large')
        else:
            result = self._dispatch(req, mount, now)
        status, extra, data = result
        if not mount and status == 200 and isinstance(data, dict) and _suppressed(data) and 'embeds' in data:
            data = {**data, 'embeds': []}
        headers.update(extra)
        return status, headers, data

    def _dispatch(self, req, mount, now):
        m, path = req.method, req.path
        hook = re.fullmatch(r'/webhooks/([0-9]+)(?:/([^/]+)(?:/messages/([0-9]+))?)?', path)
        channel = re.fullmatch(r'/channels/([0-9]+)/messages(?:/([0-9]+))?', path)
        token = req.headers.get('Authorization', '')
        bot = self.bots.get(token[4:]) if token.startswith('Bot ') else None
        public = path == '/gateway' or (hook and hook[2])
        if (mount[4] if mount else not public) and bot is None:
            return _error(401, 40001, 'Unauthorized')
        if mount:
            return mount[2](m, path, req.query, req.body, now)
        if m == 'GET':
            if path == '/gateway':
                return 200, {}, dict(url=self.gateway)
            if path == '/gateway/bot':
                for field in ('total', 'remaining', 'reset_after', 'max_concurrency'):
                    if type(self.session_start[field]) is not int:
                        raise ValueError(f'Expected integer session_start_limit.{field}')
                if type(self.shards) is not int or not isinstance(self.gateway, str):
                    raise ValueError('Invalid gateway metadata')
                return 200, {}, dict(url=self.gateway, shards=self.shards, session_start_limit=self.session_start)
            if path == '/users/@me':
                return 200, {}, payloads.user(bot, bot=True)
            if path == '/applications/@me' or (path == '/oauth2/applications/@me' and self.legacy_application):
                return 200, {}, payloads.application(bot)

        if req.body is not None and not isinstance(req.body, dict):
            return _invalid('', 'Expected an object')
        if hook:
            return self._webhook(req, *hook.groups())
        if channel:
            if not _id(channel[1]):
                return _invalid('channel_id')
            return self._message(req, channel[1], channel[2], bot=str(bot))
        if path in ('/gateway', '/gateway/bot', '/users/@me', '/applications/@me'):
            return _error(405, 0, 'Method not allowed')
        return _error(404, 0, 'Unexpected route')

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
                if 'name' in body and not isinstance(body['name'], str):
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
        for field in ('wait', 'with_components'):
            if field in req.query and req.query[field] not in BOOLEAN:
                return _invalid(field)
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
                thread = self._new_id(req.at)
        if message_id and thread is None and not self.require_thread and message_id in self.messages:
            thread = self.messages[message_id]['channel_id']
        if req.method == 'POST' and not self.save_quiet and not BOOLEAN[req.query.get('wait', 'false')] and not req.files:
            return 204, {}, None
        result = self._message(req, thread or channel, message_id, hook=hook)
        if req.method == 'POST' and result[0] == 200:
            if thread:
                self.threads[thread] = dict(
                    parent_id=channel, archived=False, name=name or self.threads.get(thread, {}).get('name')
                )
            if not BOOLEAN[req.query.get('wait', 'false')] and not req.files:
                return 204, {}, None
        return result

    def _message(self, req, channel, message_id, *, bot=None, hook=None):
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
                del self.messages[message_id]
                return 204, {}, None
        for field, kind in (
            ('content', str),
            ('tts', bool),
            ('embeds', list),
            ('components', list),
            ('flags', int),
            ('allowed_mentions', dict),
            ('attachments', list),
            ('username', str),
            ('enforce_nonce', bool),
        ):
            if field in body and type(body[field]) is not kind and (creating or body[field] is not None):
                return _invalid(field)
        if len(body.get('content') or '') > 2000:
            return _invalid('content', 'Must be 2000 characters or fewer')
        if 'nonce' in body and (type(body['nonce']) not in (str, int) or len(str(body['nonce'])) > 25):
            return _invalid('nonce')
        if not hook and creating and 'nonce' in body:
            key = bot, str(body['nonce'])
            at, existing = self.nonces.get(key, (0, None))
            if body.get('enforce_nonce') and req.at - at < self.nonce_seconds and existing in self.messages:
                return 200, {}, self.messages[existing]

        if creating:
            if hook:
                author = payloads.user(
                    hook['id'], username=body.get('username', hook['name']) or 'hook', avatar=hook['avatar'], bot=True
                )
            else:
                author = payloads.user(bot, bot=True)
            message: dict = payloads.message(
                self._new_id(req.at), channel_id=channel, author=author, tts=body.get('tts', False)
            )
            if hook:
                message['webhook_id'] = hook['id']
                if hook['application_id']:
                    message['application_id'] = hook['application_id']
        else:
            assert old is not None
            message = deepcopy(old)
            message['edited_timestamp'] = datetime.datetime.fromtimestamp(req.at, datetime.timezone.utc).isoformat()
        if 'content' in body:
            message['content'] = body['content'] or ''
        if 'embeds' in body:
            embeds = deepcopy(body['embeds'] or [])
            if not _embeds(embeds):
                return _invalid('embeds')
            message['embeds'] = embeds
        if 'components' in body and (
            not hook or hook['application_id'] or BOOLEAN[req.query.get('with_components', 'false')]
        ):
            message['components'] = body['components'] or []
        if 'poll' in body and body['poll'] is not None:
            if not creating:
                return _error(400, 520003, 'Cannot edit a poll')
            if not isinstance(body['poll'], dict):
                return _invalid('poll')
            message['poll'] = body['poll']
        if 'flags' in body:
            flags = body['flags'] or 0
            if creating and flags & ~(4 | 4096 | 32768 | (0 if hook else 8192)):
                return _invalid('flags')
            message['flags'] = flags if creating else (message.get('flags', 0) & ~4) | (flags & (4 | 32768))
        if message.get('flags', 0) & 32768 and (
            message['content'] or message['embeds'] or body.get('poll') or (hook and req.files)
        ):
            return _invalid('flags')
        if creating or 'content' in body:
            if not _mentions(message, body.get('allowed_mentions')):
                return _invalid('allowed_mentions')
        if req.files or 'attachments' in body:
            error = self._attachments(req, message, creating)
            if error:
                return error
        if (
            creating
            and not any(message.get(k) for k in ('content', 'embeds', 'attachments', 'components'))
            and not body.get('poll')
        ):
            return _error(400, 50006, 'Cannot send an empty message')
        try:
            payloads.validate('message', message)
        except ValueError as exc:
            return _invalid('', str(exc))
        if creating and not hook:
            self.replies[req.headers['Authorization'][4:]].append(message['content'])
            if 'nonce' in body:
                self.nonces[key] = req.at, message['id']
                message['nonce'] = body['nonce']
        self.messages[message['id']] = message
        return 200, {}, message

    def _attachments(self, req, message, creating):
        body = req.body or {}
        meta = body.get('attachments', [{'id': index} for index in req.files] if creating else []) or []
        kept = {item['id']: item for item in message['attachments']}
        items = []
        pending = dict(req.files)
        if len(meta) > 10:
            return _error(400, 30015, 'Too many attachments')
        for i, field in enumerate(meta):
            if not isinstance(field, dict) or not _id(field.get('id')):
                return _invalid(f'attachments.{i}.id')
            index = str(field['id'])
            if index in pending:
                filename, data = pending.pop(index)
                id = self._new_id(req.at)
                url = f'https://cdn.invalid/{id}/{quote(filename)}'
                item = dict(id=id, filename=filename, size=len(data), url=url, proxy_url=url)
            elif index in kept:
                item = kept.pop(index)
            else:
                return _invalid(f'attachments.{i}.id')
            if 'description' in field:
                desc = field['description']
                if not isinstance(desc, str) or len(desc) > 1024:
                    return _invalid(f'attachments.{i}.description')
                item['description'] = desc
            if 'is_spoiler' in field:
                if type(field['is_spoiler']) is not bool:
                    return _invalid(f'attachments.{i}.is_spoiler')
                item['flags'] = 8 if field['is_spoiler'] else 0
            items.append(item)
        if pending:
            return _invalid('attachments', 'Missing upload IDs')
        message['attachments'] = items


def _mentions(message, allowed):
    allowed = {'parse': ['users', 'roles', 'everyone']} if allowed is None else allowed
    parse = allowed.get('parse', [])
    if not isinstance(parse, list) or any(k not in ('users', 'roles', 'everyone') for k in parse):
        return False
    content = message['content']
    message['mention_everyone'] = 'everyone' in parse and bool(re.search(r'@(?:everyone|here)\b', content))
    for key, pattern in (('users', r'<@!?([0-9]+)>'), ('roles', r'<@&([0-9]+)>')):
        ids = allowed.get(key) or []
        if not isinstance(ids, list) or len(ids) > 100 or (ids and key in parse) or not all(map(_id, ids)):
            return False
        visible = [v for v in dict.fromkeys(re.findall(pattern, content)) if _id(v) and (key in parse or v in map(str, ids))]
        if key == 'users':
            message['mentions'] = [payloads.user(v) for v in visible]
        else:
            message['mention_roles'] = visible
    return True


def _embeds(embeds):
    total = 0
    if len(embeds) > 10:
        return False
    for embed in embeds:
        if not isinstance(embed, dict):
            return False
        fields = embed.get('fields', [])
        if not isinstance(fields, list) or len(fields) > 25:
            return False
        texts = [(embed, 'title', 256), (embed, 'description', 4096)]
        for key, field, limit in [('author', 'name', 256), ('footer', 'text', 2048)]:
            if key in embed:
                if not isinstance(embed[key], dict) or field not in embed[key]:
                    return False
                texts.append((embed[key], field, limit))
        for field in fields:
            if not isinstance(field, dict) or not {'name', 'value'} <= field.keys():
                return False
            texts.extend([(field, 'name', 256), (field, 'value', 1024)])
        for obj, key, limit in texts:
            if key in obj:
                if not isinstance(obj[key], str) or len(obj[key].strip()) > limit:
                    return False
                obj[key] = obj[key].strip()
                total += len(obj[key])
        embed['type'] = 'rich'
        for key in ('provider', 'video'):
            embed.pop(key, None)
        for key in ('image', 'thumbnail'):
            if key in embed:
                if not isinstance(embed[key], dict) or not isinstance(embed[key].get('url'), str):
                    return False
                for ignored in ('height', 'width', 'proxy_url'):
                    embed[key].pop(ignored, None)
    return total <= 6000


# All three adapters use the same byte parser. Only the adapters touch clocks, streams or sockets.
def _decode(headers, raw):
    if not raw:
        return None, {}
    content_type = headers.get('Content-Type', '')
    mime = content_type.split(';')[0].strip().lower()
    if mime == JSON:
        return json.loads(raw.decode()), {}
    if mime == 'application/x-www-form-urlencoded':
        fields = dict(parse_qsl(raw.decode(), keep_blank_values=True))
        files = {}
    elif mime == 'multipart/form-data':
        envelope = b'Content-Type: ' + content_type.encode() + b'\r\n\r\n' + raw
        parts: Any = BytesParser(policy=cast(Any, policy.default)).parsebytes(envelope)
        if not parts.is_multipart() or parts.defects:
            raise ValueError('Invalid multipart body')
        fields, files = {}, {}
        for part in parts.iter_parts():
            name = part.get_param('name', header='Content-Disposition')
            filename = part.get_filename()
            if not name or part.get_content_disposition() != 'form-data' or part.is_multipart():
                raise ValueError('Invalid Content-Disposition')
            value = part.get_payload(decode=True)
            match = re.fullmatch(r'files\[([0-9]+)\]', name)
            if match:
                if not filename or match[1] in files:
                    raise ValueError('Missing filename or duplicate field')
                files[match[1]] = (filename, value)
            elif name.startswith('files') or filename is not None or name in fields:
                raise ValueError('Invalid form field')
            else:
                fields[name] = value.decode()
        if 'payload_json' in fields:
            if len(fields) != 1:
                raise ValueError('Conflicting payload_json and fields')
            return json.loads(fields['payload_json']), files
    else:
        raise ValueError('Invalid Content-Type')
    for key in ('tts', 'flags', 'embeds', 'attachments', 'allowed_mentions', 'components', 'enforce_nonce'):
        if key in fields:
            fields[key] = json.loads(fields[key])
    return fields, files


def _wire(rules, method, url, headers, raw, now, ip):
    malformed = None
    try:
        body, files = _decode(headers, raw)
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
    if isinstance(req.fault.kind, Exception):
        raise req.fault.kind
    data = b'' if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
    return req, status, headers, data


async def _encode(headers, data):
    if data is None:
        return b''
    if isinstance(data, str):
        return data.encode()
    if isinstance(data, bytes):
        return data
    if not isinstance(data, aiohttp.FormData):
        return urlencode(data, doseq=True).encode()
    payload = data()
    headers.setdefault('Content-Type', payload.headers['Content-Type'])
    buffer = io.BytesIO()

    class Writer:
        async def write(self, data):
            buffer.write(data)

    await payload.write(cast(Any, Writer()))
    return buffer.getvalue()


async def _wait(plan):
    if plan.gate is not None:
        await plan.gate.wait()
    if plan.kind == 'hang':
        await asyncio.Future()
    await asyncio.sleep(plan.delay)


class FakeResponse:
    def __init__(self, status, headers, data, body_delay=0):
        self.status = status
        self.headers = CIMultiDict(headers)
        self.reason = HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else 'Unknown'
        self.body = data
        self.body_delay = body_delay

    async def read(self):
        if self.body_delay:
            await asyncio.sleep(self.body_delay)
            self.body_delay = 0
        return self.body

    async def text(self, encoding=None):
        return (await self.read()).decode(encoding or 'utf-8')

    async def json(self):
        return json.loads(await self.read())


class FakeSession:
    def __init__(self, rules, *, now=None, headers=None, ip='127.0.0.1'):
        self.rules = rules
        self.now = now or time.time
        self.headers = CIMultiDict(headers or {})
        self.ip = ip
        self.closed = False

    @asynccontextmanager
    async def request(self, method, url, *, headers=None, params=None, data=None, **kwargs):
        if self.closed:
            raise RuntimeError('Session is closed')
        h = self.headers.copy()
        h.update(headers or {})
        if 'json' in kwargs:
            data = json.dumps(kwargs['json'])
            h.setdefault('Content-Type', JSON)
        elif isinstance(data, dict):
            h.setdefault('Content-Type', 'application/x-www-form-urlencoded')
        raw = await _encode(h, data)
        url = URL(url).extend_query(params or {})
        req, status, response_headers, body = _wire(self.rules, method, url, h, raw, self.now, self.ip)
        await _wait(req.fault)
        if req.fault.kind == 'drop':
            raise aiohttp.ServerDisconnectedError()
        if req.fault.kind == 'reset':
            raise ConnectionResetError(errno.ECONNRESET, 'Reset by fake')
        yield FakeResponse(status, response_headers, body, req.fault.body_delay)

    async def close(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, kind, *args):
        await self.close()
        if kind is None:
            self.rules.assert_clean()


def FakeSyncSession(rules, *, now=None, sleep=None, headers=None, ip='127.0.0.1'):
    """requests is an optional dependency. Prepare real requests but never send them."""
    import requests

    class Session(requests.Session):
        def __init__(self):
            super().__init__()
            self.trust_env = False
            self.headers.update(headers or {})
            self.hung = threading.Event()

        def send(self, request, **kwargs):
            raw = request.body or b''
            if isinstance(raw, str):
                raw = raw.encode()
            req, status, h, data = _wire(
                rules, request.method, URL(str(request.url)), CIMultiDict(request.headers), raw, now or time.time, ip
            )
            plan = req.fault
            if plan.gate is not None:
                plan.gate.wait()
            if plan.kind == 'hang':
                self.hung.wait(kwargs.get('timeout'))
                raise requests.Timeout()
            if plan.delay:
                (sleep or time.sleep)(plan.delay)
            if plan.kind in ('drop', 'reset'):
                cause = ConnectionResetError(errno.ECONNRESET, 'Reset by fake') if plan.kind == 'reset' else EOFError()
                raise requests.ConnectionError(cause)
            if plan.body_delay:
                (sleep or time.sleep)(plan.body_delay)
            response = requests.Response()
            response.status_code = status
            response.headers.update(h)
            response.reason = FakeResponse(status, h, data).reason
            response._content = data
            response._content_consumed = True
            response.encoding = 'utf-8'
            return response

        def close(self):
            self.hung.set()
            super().close()

        def __exit__(self, kind, *args):
            self.close()
            if kind is None:
                rules.assert_clean()

    return Session()


@asynccontextmanager
async def server(rules, *, now=None, patch_route=True):
    """Bind only to loopback. Use sync clients in a worker thread when the server runs on this loop."""
    from discord.http import Route

    tasks = set()

    async def answer(request):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            req, status, headers, data = _wire(
                rules,
                request.method,
                request.rel_url,
                CIMultiDict(request.headers),
                await request.read(),
                now or time.time,
                request.remote,
            )
            await _wait(req.fault)
            if req.fault.kind in ('drop', 'reset'):
                transport = request.transport
                if req.fault.kind == 'reset':
                    linger = struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0)
                    transport.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    transport.abort()
                else:
                    transport.close()
                return web.Response()
            if req.fault.body_delay and data:
                response = web.StreamResponse(status=status, headers=headers)
                response.content_length = len(data)
                await response.prepare(request)
                await asyncio.sleep(req.fault.body_delay)
                await response.write_eof(data)
                return response
            return web.Response(status=status, headers=headers, body=data if data else None)
        except Exception as exc:
            rules.violations.append(f'Server error {exc!r}')
            raise
        finally:
            tasks.discard(task)

    app = web.Application(client_max_size=0)
    app.router.add_route('*', '/{path:.*}', answer)
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        base = f'http://127.0.0.1:{runner.addresses[0][1]}/api/v10'
        if patch_route:
            with patch.object(Route, 'BASE', base):
                yield base
        else:
            yield base
    finally:
        for task in tasks:
            task.cancel()
        await runner.cleanup()
    rules.assert_clean()
