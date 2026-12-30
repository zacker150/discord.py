"""Helpers to test webhooks without Discord: fake sessions with a fake clock, and a webhook API on 127.0.0.1."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import http.server
import itertools
import json
import math
import os
import socket
import struct
import threading
import time
import types
from unittest import mock

import requests
from multidict import CIMultiDict

import discord
from discord.http import Route
from discord.webhook import async_ as async_module, sync as sync_module
from discord.webhook.async_ import AsyncWebhookAdapter, async_context

TOKEN = 'a' * 68
JSON = {'Content-Type': 'application/json'}
# All sync webhooks share their limits, and so do async ones that use the default adapter. So each test has its own.
webhook_ids = itertools.count(1000)


def quota(remaining, reset_after=0.0):
    return {**JSON, 'X-Ratelimit-Remaining': str(remaining), 'X-Ratelimit-Reset-After': str(reset_after)}


def limited(retry_after, headers=JSON):
    return 429, {**headers, 'Via': '1.1 google'}, json.dumps({'retry_after': retry_after, 'message': 'slow down'})


# Replies: status, headers and body
BODY = json.dumps({'id': '1', 'type': 1, 'token': TOKEN})
OK = (200, quota(4), BODY)
HTML_429 = (429, {'Content-Type': 'text/html', 'Via': '1.1 google'}, '<html>slow down</html>')


# -- async


class Hang(Exception):
    """The event loop has nothing left to run and no timer to wait for."""


class VirtualLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock jumps to the next timer. Runs instantly and detects a hang exactly."""

    def __init__(self):
        super().__init__()
        self.now = 0.0
        select = self._selector.select

        def virtual_select(timeout=None):
            events = select(0)
            if not events:
                if timeout is None:
                    raise Hang
                self.now += timeout
            return events

        self._selector.select = virtual_select

    def time(self):
        return self.now


def run(main):
    """Runs an async test on a fresh adapter and a virtual clock."""

    @functools.wraps(main)
    def wrapper():
        loop = VirtualLoop()

        def body():
            async_context.set(AsyncWebhookAdapter())
            loop.run_until_complete(main())

        try:
            with mock.patch.object(async_module, 'time', types.SimpleNamespace(monotonic=loop.time), create=True):
                contextvars.Context().run(body)
        finally:
            loop.close()

    return wrapper


class FakeResponse:
    reason = 'fake'

    def __init__(self, status, headers, body, body_delay=0.0):
        self.status, self.body, self.body_delay = status, body, body_delay
        self.headers = CIMultiDict(headers)

    async def text(self, encoding=None):
        await asyncio.sleep(self.body_delay)
        return self.body

    async def __aenter__(self):
        await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *args):
        pass


class FakeSession:
    """Answers the n-th request with the n-th reply, and records when each request was sent."""

    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []

    def request(self, method, url, **kwargs):
        self.sent.append(asyncio.get_running_loop().time())
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return FakeResponse(*reply)


def fetch(session, webhook_id=1, token=TOKEN):
    # A plain GET on the webhook: the shortest path into AsyncWebhookAdapter.request.
    return async_context.get().fetch_webhook_with_token(webhook_id, token, session=session)


# -- sync


class FakeSyncSession(requests.Session):
    """Answers the n-th request with the n-th reply, and records when each request was sent."""

    def __init__(self, *replies):
        super().__init__()
        self.replies, self.sent = list(replies), []

    def request(self, method, url, **kwargs):
        self.sent.append(sync_module.time.monotonic())
        return sync_response(*self.replies.pop(0))


def sync_response(status, headers, body):
    response = requests.Response()  # the real class: its truth value matters
    response.status_code = status
    response.headers.update(headers)
    response._content = body.encode()
    return response


def sync_webhook(session, webhook_id=None, token=TOKEN):
    return discord.SyncWebhook.partial(webhook_id or next(webhook_ids), token, session=session)


def in_thread(func, timeout=30.0):
    """Runs func in a fresh thread. Returns its result or exception, or 'HANG'. The machine may be busy."""
    box = ['HANG']

    def run():
        try:
            box[0] = func()
        except BaseException as exc:
            box[0] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    return box[0]


def fake_time(monkeypatch, sleep=lambda delay: None):
    """Replaces the clock of the sync adapter, which starts at 0. A sleep moves it forward, unless `sleep` raises."""
    now = [0.0]

    def fake_sleep(delay):
        if delay < 0:
            raise ValueError('sleep length must be non-negative')
        if delay:
            sleep(delay)
        now[0] += delay

    monkeypatch.setattr(sync_module, 'time', types.SimpleNamespace(sleep=fake_sleep, monotonic=lambda: now[0]))
    return now


def interrupt_once(kind):
    """A `sleep` for fake_time: the first one is interrupted."""
    interrupts = [kind]

    def sleep(delay):
        if interrupts:
            raise interrupts.pop()

    return sleep


# -- a local server


class WebhookHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def answer(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        time.sleep(self.server.latency / 2)
        reply = self.server.reply(self.command, body)
        time.sleep(self.server.latency / 2)
        if reply is None:
            linger = struct.pack('HH' if os.name == 'nt' else 'ii', 1, 0)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            self.close_connection = True
            return
        status, headers, text = reply
        self.send_response(status)
        for name, value in {**headers, 'Content-Length': str(len(text.encode()))}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(text.encode())

    do_GET = do_POST = do_PATCH = do_DELETE = answer

    def log_message(self, *args):
        pass


class WebhookServer(http.server.ThreadingHTTPServer):
    """One webhook on 127.0.0.1. Like Discord, it accepts `limit` requests per `window` seconds, and tells how many are left.

    The first requests get the given `replies` instead. `None` resets the connection after the request was read.
    """

    daemon_threads = True
    request_queue_size = 128
    # asyncio may fire a timer one tick of the clock early. The way to the real Discord takes longer than a tick, but here
    # the request would arrive before the reset. A tick is 15.6 ms on Windows before Python 3.13, and tiny elsewhere.
    LATENCY = 2.5 * time.get_clock_info('monotonic').resolution

    def __init__(self, *replies, limit=1, window=0.5, latency=LATENCY):
        super().__init__(('127.0.0.1', 0), WebhookHandler)
        self.replies, self.limit, self.window, self.latency = list(replies), limit, window, latency
        self.webhook_id = next(webhook_ids)
        self.lock = threading.Lock()
        self.reset, self.used = 0.0, 0
        self.requests = []  # the method, status and time of each request
        self.messages = []  # the text of each accepted message

    def reply(self, method, body):
        with self.lock:
            now = time.monotonic()
            reply = self.replies.pop(0) if self.replies else self.count(now)
            status = reply[0] if reply else None
            self.requests.append((method, status, now))
            if method == 'POST' and status == 200:
                self.messages.append(json.loads(body)['content'])
            return reply

    def count(self, now):
        if now >= self.reset:
            self.reset, self.used = now + self.window, 0
        self.used += 1
        left = math.ceil((self.reset - now) * 1000) / 1000
        if self.used > self.limit:
            return limited(left, quota(0, left))
        return 200, quota(self.limit - self.used, left), BODY

    @property
    def statuses(self):
        return [status for _, status, _ in self.requests]

    def shutdown_request(self, request):
        self.close_request(request)  # without a shutdown first, or a reset would be a normal end

    def __enter__(self):
        self.patch = mock.patch.object(Route, 'BASE', f'http://127.0.0.1:{self.server_port}')
        self.patch.start()
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *args):
        self.shutdown()
        self.server_close()
        self.patch.stop()
