"""Run each source mutation in a fresh module namespace. No worktree edits."""

import asyncio
from contextlib import closing
import importlib
import inspect
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
SOURCES = {name: (ROOT / f'tests/fakes/{name}.py').read_text() for name in ('forms', 'messages', 'http')}

# Rule, test, old text, replacement. Each edit must identify exactly one site.
CASES = [
    ('R2', 'measured_messages', 'max(self.full.get(key, now), now)', 'self.full.get(key, now)'),
    ('R2', 'measured_messages', 'end += step', 'end += step * 2'),
    ('R2', 'measured_messages', 'if retry > self.grace:', 'if retry >= self.grace:'),
    ('R2', 'measured_messages', 'end + step - capacity', 'end - capacity'),
    ('R2', 'measured_messages', 'self.full[key] = end', 'self.full[key] = now + step'),
    ('R2', 'measured_messages', '(capacity - end) // step', '(capacity - end) / step'),
    ('R2', 'rebind', 'max(0, (capacity - end) // step)', '(capacity - end) // step'),
    ('R2', 'measured_messages', 'if charge:\n                end += step', 'if True:\n                end += step'),
    ('R3', 'measured_messages', 'reset_after=reset_after', 'reset_after=retry'),
    ('R3', 'measured_retries', "max(Decimal('0.3'), self._ms(left))", 'self._ms(left)'),
    ('R3', 'measured_shared', 'reset - now, self.charge_shared', 'reset - now, False'),
    ('F3', 'channel_file_replacement', 'for i in pending]  # Discord', 'for i in (*existing, *pending)]  # Discord'),
    ('M3', 'message_boundaries', 'NONCE_SECONDS = 300', 'NONCE_SECONDS = 180'),
    ('R2', 'policies', 'if self.aligned else now', 'if False else now'),
    ('R3', 'policies', "data['code'] = self.code", "data['code'] = 0"),
    ('W2', 'policies', 'not quiet or self.save_quiet', 'True'),
    ('W3', 'policies', 'and not self.require_thread', 'and False'),
    ('M6', 'policies', "if msg['flags'] & 4:", 'if False:'),
    ('M6', 'policies', "'Cannot edit a poll', 520003", "'Cannot edit a poll', 520004"),
    ('R1', 'webhook_major', 'and with_token:', 'and False:'),
    ('R1', 'shared', "('channels', 'guilds', 'webhooks')", "('channels', 'webhooks')"),
    ('R1', 'concurrent_sessions', 'identity, _major(req.path, self.with_token)', 'identity, req.path'),
    ('R2', 'fractional_windows', 'rounding=self.rounding', 'rounding="ROUND_FLOOR"'),
    ('R2', 'shared', 'str(remaining)', 'str(bucket.limit)'),
    ('R2', 'shared', 'str(reset)', 'str(self._ms(now))'),
    ('R2', 'shared', 'str(reset_after)', 'str(self._ms(end))'),
    ('R3', 'shared', "headers['Retry-After']", "headers['Too-Late']"),
    ('R3', 'shared', "'retry_after': float(delay)", "'retry_after': float(delay) * 1000"),
    ('R3', 'shared', 'if consumed >= count:', 'if consumed > count:'),
    ('R3', 'shared', "return 'shared', reset - now", "return 'user', reset - now"),
    ('R3', 'every_rest_transition', 'if used >= bucket.limit else', 'if used > bucket.limit else'),
    ('R4', 'global_and_mounts', 'global_limit=50', 'global_limit=51'),
    ('R4', 'global_and_mounts', "('ip', req.ip)", "('ip', 'all')"),
    ('R4', 'global_and_mounts', 'if not interaction:', 'if True:'),
    ('R4', 'global_and_mounts', "headers['X-RateLimit-Global'] = 'true'", "headers['X-RateLimit-Global'] = 'false'"),
    ('R4', 'global_and_mounts', 'if now >= end - self.grace:', 'if now > end or not used:'),
    ('R5', 'real_invalid_window', 'invalid_limit=10000', 'invalid_limit=10001'),
    ('R5', 'real_invalid_window', 'invalid_seconds=600', 'invalid_seconds=601'),
    ('R5', 'every_rest_transition', 'status in (401, 403)', 'status == 401'),
    ('R5', 'every_rest_transition', 'status == 429 and headers.get', 'status == 430 and headers.get'),
    ('R6', 'shared', "!= 'shared'", "!= 'user'"),
    ('A1', 'login', "'6', '7', '8', '9', '10'", "'5', '6', '7', '8', '9', '10'"),
    ('A2', 'login', "if token.startswith('Bot ') else None", "if token.startswith('Bot ') else '1'"),
    ('A3', 'login', "self.agent == 'strict'", 'False'),
    ('A4', 'bad_wire', "raise ValueError('Invalid Content-Type')", 'return {}, {}'),
    ('A5', 'webhook_thread', 'req.query[field] not in BOOLEAN', 'False'),
    ('A6', 'history', 'int(payloads.snowflake(at))', 'int(payloads.snowflake(at+1))'),
    ('A7', 'validation', "'code': 50035", "'code': 0"),
    ('A7', 'validation', 'errors = {part: errors}', "errors = {'x': errors}"),
    (
        'A8',
        'login',
        "return _error(405, 0, 'Method not allowed')\n        return _error(404",
        "return _error(406, 0, 'Method not allowed')\n        return _error(404",
    ),
    (
        'L1',
        'login',
        'payloads.current_user(payloads.user(bot, bot=True))',
        'payloads.current_user(payloads.user(1, bot=True))',
    ),
    (
        'L2',
        'login',
        'payloads.current_application(payloads.user(bot, bot=True))',
        'payloads.current_application(payloads.user(1, bot=True))',
    ),
    ('L3', 'login', 'return 200, {}, dict(url=GATEWAY)', 'return 200, {}, dict(url="")'),
    ('L4', 'login', 'reset_after=86400000', 'reset_after=86400'),
    ('W1', 'webhook_thread', "result.pop('user', None)", 'pass'),
    ('W1', 'webhook_thread', "if token or not _id(body['channel_id']):", 'if False:'),
    ('W1', 'every_rest_transition', 'del self.hooks[id]', 'pass'),
    ('W2', 'every_rest_transition', 'if quiet:', 'if False:'),
    ('W2', 'attachments', 'and not req.files', 'and True'),
    ('W3', 'webhook_thread', 'archived=False', 'archived=True'),
    ('W3', 'webhook_thread', 'thread or channel, message_id', 'channel, message_id'),
    ('W3', 'webhook_thread', '220002', '220003'),
    ('W4', 'every_rest_transition', '10015', '10014'),
    ('W4', 'webhook_thread', '50027', '50026'),
    ('W5', 'every_rest_transition', 'self.store.delete(old)', 'pass'),
    ('W5', 'webhook_thread', "old['channel_id'] != channel", 'False'),
    ('M1', 'every_rest_transition', '50006', '50007'),
    ('M1', 'validation', "string(msg['content'], 2000)", "string(msg['content'], 2001)"),
    ('M1', 'validation', '> (25 << 20)', '> (26 << 20)'),
    ('M2', 'channel_lifecycle', "old['author']['id'] != bot", 'False'),
    ('M2', 'channel_lifecycle', "msg['edited_timestamp'] =", "msg['other'] ="),
    ('M3', 'channel_lifecycle', 'at - sent_at <= NONCE_SECONDS', 'False'),
    ('M3', 'validation', 'len(value) <= 25', 'len(value) <= 26'),
    ('M4', 'channel_lifecycle', "'everyone' in parse", 'False'),
    ('M4', 'validation', 'array(allowed.get(key, []), 100)', 'array(allowed.get(key, []), 101)'),
    ('M5', 'validation', 'for item in array(items, 10):', 'for item in array(items, 11):'),
    ('M5', 'validation', 'total <= 6000', 'total <= 6002'),
    ('M5', 'validation', "item['type'] = 'rich'", "item['type'] = 'video'"),
    ('M6', 'validation', "msg['flags'] & V2", 'False'),
    ('F1', 'form_fields', 'if not filename or match[1] in files:', 'if not filename:'),
    (
        'F1',
        'form_fields',
        'if not filename or match[1] in files:',
        "filename = filename or 'f'\n                if match[1] in files:",
    ),
    ('F1', 'form_fields', "json.loads(fields['payload_json'])", '{}'),
    ('F2', 'validation', 'file_size=20 * MIB', 'file_size=21 * MIB'),
    ('F2', 'message_boundaries', 'len(pending)) <= 10', 'len(pending)) <= 11'),
    (
        'F3',
        'attachments',
        "attachment['description'] = string(item['description'], 1024)",
        "attachment['description'] = 'wrong'",
    ),
    ('F3', 'attachments', "existing = {a['id']: deepcopy(a) for a in previous}", 'existing = {}'),
    ('F3', 'attachments', "8 if item['is_spoiler']", "4 if item['is_spoiler']"),
    ('D1', 'faults', 'or plan.after:', 'or False:'),
    ('D2', 'delays_and_retry', 'asyncio.sleep(self.body_delay)', 'asyncio.sleep(0)'),
    ('D3', 'login', "self.violations.append(f'{method} {path} returned {status} {data}')", 'pass'),
    (
        'D4',
        'global_and_mounts',
        'deepcopy(req.body), now, files=',
        'None, now, files=',
    ),
    # Independent review cases, including shared message rules.
    ('D3', 'mutable_inputs', 'status, response_headers, deepcopy(data)', 'status, response_headers, data'),
    ('W5', 'every_rest_transition', "_error(404, 10008, 'Unknown Message')", "_error(404, 10008, 'wrong')"),
    ('R5', 'every_rest_transition', "b'<html>Too many requests</html>'", "b'<html>'"),
    ('R3', 'rebind', 'if self.code is not None:', 'if self.code:'),
    ('R1', 'rebind', 'reversed(self.routes)', 'self.routes'),
    (
        'F3',
        'field_limits',
        "attachment['description'] = string(item['description'], 1024)",
        "attachment['description'] = string(item['description'], 512)",
    ),
    ('M5', 'field_limits', "('footer', 'text', 2048)", "('footer', 'text', 2049)"),
    ('M5', 'field_limits', "('author', 'name', 256)", "('author', 'name', 257)"),
    ('M5', 'field_limits', "(entry, 'value', 1024)", "(entry, 'value', 1025)"),
    ('M5', 'field_limits', "('provider', 'video')", "('provider',)"),
    ('M3', 'field_limits', "or 'nonce' not in data", "or not data.get('nonce')"),
    ('D2', 'sync_waits', 'self.closed.set()', 'pass'),
    ('D3', 'session_contract', 'assert not self.plans,', 'assert True,'),
    ('M1', 'field_limits', 'loading or any(msg.get(k)', "loading or any(k != 'poll' and msg.get(k)"),
    (
        'D4',
        'session_contract',
        'headers.update(extra)',
        "headers.update(extra)\n        if mount and isinstance(data,dict) and data.get('flags',0)&4: data['embeds']=[]",
    ),
    ('R1', 'rebind', 'tuple(parts[1:4])', 'tuple(parts[2:4])'),
    ('W1', 'webhook_constraints', "if 'channel_id' in body:", "if 'channel_id' in body and token:"),
    ('W1', 'webhook_constraints', "for field in ('channel_id', 'name', 'avatar'):", "for field in ('name', 'avatar'):"),
    (
        'D2',
        'session_contract',
        'if self.closed:\n            raise RuntimeError',
        'if False:\n            raise RuntimeError',
    ),
    ('D2', 'sync_waits', 'self.delay(plan.delay, timeout)', 'pass'),
    ('D4', 'session_contract', 'deepcopy(query),', 'dict(query),'),
    (
        'W3',
        'webhook_constraints',
        "if req.method == 'POST' and result[0] == 200:",
        "if req.method == 'POST' and result[0] in (200,400):",
    ),
    (
        'D3',
        'every_rest_transition',
        'req.status = status',
        "if len(self.requests)>1 and path=='/channels/1/a': status=418\n            req.status = status",
    ),
    (
        'W5',
        'every_rest_transition',
        "return _error(404, 10008, 'Unknown Message')",
        "return 404, {}, {'code':10008,'message':'Unknown Message','retry_after':-42}",
    ),
    ('D4', 'mount_files', 'files=deepcopy(req.files)', 'files=None'),
    ('W3', 'webhook_constraints', "self.threads.get(thread, {}).get('parent_id') != channel", 'False'),
    ('W2', 'webhook_constraints', 'interactive or not controls', 'True'),
    ('R2', 'boundaries', 'end - self.grace:', 'end:'),
    ('R2', 'rebind', 'max(0, bucket.limit - used)', 'bucket.limit - used'),
    ('R1', 'rebind', 'bucket.name if bucket.identity is None else bucket.identity', 'bucket.name'),
    ('D3', 'mutable_inputs', 'deepcopy(body),\n                CIMultiDict', 'body,\n                CIMultiDict'),
    # Boundary, identity, mount and shutdown checks.
    ('M1', 'limit_pairs', 'size > (25 << 20)', 'size >= (25 << 20)'),
    ('F2', 'limit_pairs', 'len(content) <= limit', 'len(content) < limit'),
    ('W1', 'ownership', "('channel_id', 'name', 'avatar')", "('channel_id', 'name')"),
    ('M1', 'ownership', 'avatar=avatar, bot=True', 'avatar=None, bot=True'),
    ('M1', 'ownership', "fields['application_id'] = hook['application_id']", 'pass'),
    ('M3', 'bot_identity', "key = author['id'], str(nonce)", "key = '1', str(nonce)"),
    ('M2', 'ownership', "or 'webhook_id' in old", ''),
    ('A1', 'login', "'6', '7', '8', '9', '10'", "'8', '9', '10'"),
    (
        'L4',
        'login',
        'session_start_limit=self.session_start',
        'session_start_limit=dict(self.session_start, max_concurrency=1)',
    ),
    ('D4', 'mount_snapshot', 'next((r for r in self.mounts', 'next((r for r in reversed(self.mounts)'),
    ('D4', 'mount_snapshot', 'deepcopy(req.query)', 'req.query'),
    ('D4', 'mount_snapshot', 'deepcopy(req.body)', 'req.body'),
    ('D4', 'mount_snapshot', 'files=deepcopy(req.files)', 'files=req.files'),
    ('W5', 'ownership', "hook and old.get('webhook_id') != hook['id']", "hook and not old.get('webhook_id')"),
    ('D2', 'async_timeouts', '_remaining(self.deadline, self.read_timeout)', '_remaining(self.deadline, None)'),
    ('D2', 'sync_waits', 'timeout -= time.monotonic() - start', 'pass'),
    (
        'A5',
        'ownership',
        'if field in req.query and req.query[field] not in BOOLEAN',
        "if field=='wait' and field in req.query and req.query[field] not in BOOLEAN",
    ),
    ('R4', 'bot_identity', "('bot', str(bot))", "('bot', req.headers['Authorization'])"),
    ('R4', 'boundaries', 'Decimal(str(self.global_until)) - self.grace:', 'Decimal(str(self.global_until)):'),
    ('D4', 'mount_snapshot', 'not mount and oversized', 'oversized'),
    (
        'D4',
        'mount_files',
        'if mount:\n            return mount[2]',
        "if mount:\n            if any(len(data)>self.file_size for _,data in req.files.values()): return _error(400,50045,'File too large')\n            return mount[2]",
    ),
    ('D2', 'close_pending', 'pending = self._pending.copy()', 'pending = set()'),
    ('D2', 'empty_webhook_responses', 'if self.body_delay and self.body:', 'if self.body_delay:'),
    (
        'D2',
        'sync_empty_webhook_responses',
        'if data:\n                self.delay(plan.body_delay',
        'if True:\n                self.delay(plan.body_delay',
    ),
    (
        'D2',
        'cancel_webhook_batch',
        'await self._during(_wait(req), _remaining(deadline, read_timeout))',
        'await _wait(req)',
    ),
    ('D2', 'peer_timeout', 'if request.transport is not None and not request.transport.is_closing():', 'if True:'),
    ('D3', 'peer_timeout', "rules.violations.append(f'Server error {exc!r}')", 'pass'),
    ('M4', 'field_limits', 'incoming=bool(hook),', "incoming=bool(hook), defaults=('users',),"),
    # Replaying just one path per node can miss errors in concrete histories.
    (
        'R4',
        'request_histories',
        'status, extra, data = result',
        """status, extra, data = result
        if status == 403 and not interaction:
            key = ('global', ('ip', req.ip))
            used, end = self.limits.windows[key]
            self.limits.windows[key] = used - 1, end""",
    ),
    (
        'W5',
        'request_histories',
        "if m == 'GET':\n                return 200, {}, old",
        """if m == 'GET':
                if hook and len(self.requests)>=3 and self.requests[-3].fault.after and self.requests[-2].method=='POST':
                    return 200, {}, next(iter(self.messages.values()))
                return 200, {}, old""",
    ),
    (
        'W5',
        'request_histories',
        "if m == 'GET':\n                return 200, {}, old",
        """if m == 'GET':
                if sum(event=='MESSAGE_UPDATE' and msg['id']==message_id for event,msg in self.store.events)>1:
                    return _error(404,10008,'Unknown Message')
                return 200, {}, old""",
    ),
]


def check(sources, name):
    for key, source in sources.items():
        module = ModuleType(f'fakes.{key}')
        module.__package__ = 'fakes'
        sys.modules[module.__name__] = module
        exec(compile(source, f'{key}.py', 'exec'), vars(module))
    for suffix in ('', '_graph', '_fuzz'):
        key = 'test_fakes_http' + suffix
        sys.modules.pop(key, None)
        tests = importlib.import_module(key)
        test = getattr(tests, 'test_' + name, None)
        if test:
            for args in [(True,), (False,)] if name in ('webhook_major', 'faults') else [()]:
                if 'run_async' in inspect.signature(test).parameters:
                    with closing(asyncio.new_event_loop()) as loop:
                        test(loop.run_until_complete)
                else:
                    result = test(*args)
                    if inspect.iscoroutine(result):
                        asyncio.run(result)
            return
    raise KeyError(name)


if __name__ == '__main__':
    import pytest

    import faulthandler

    faulthandler.dump_traceback_later(60, repeat=True)
    for name in sorted({case[1] for case in CASES}):
        check(SOURCES, name)
    survivors = []
    for rule, name, old, new in CASES:
        assert sum(src.count(old) for src in SOURCES.values()) == 1, old
        try:
            check({key: src.replace(old, new) for key, src in SOURCES.items()}, name)
        except (Exception, pytest.fail.Exception) as exc:
            # Hypothesis can group independent assertions for one mutation.
            for failure in getattr(exc, 'exceptions', (exc,)):
                if not isinstance(
                    failure, (AssertionError, KeyError, AttributeError, ValueError, TimeoutError, pytest.fail.Exception)
                ):
                    raise
            print(rule, name, old, 'killed', type(exc).__name__)
        else:
            survivors.append((rule, name, old))
    print(len(CASES) - len(survivors), 'killed,', len(survivors), 'survived', survivors)
    sys.exit(bool(survivors))
