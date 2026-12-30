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
SOURCE = ROOT / 'tests/fakes/http.py'

# Rule, test, old text, replacement. Each edit must identify exactly one site.
CASES = [
    ('R2', 'policies', 'if self.aligned else now', 'if False else now'),
    ('R3', 'policies', "data['code'] = self.code", "data['code'] = 0"),
    ('W2', 'policies', 'and not self.save_quiet', 'and False'),
    ('W3', 'policies', 'and not self.require_thread', 'and False'),
    ('M6', 'policies', "and 'embeds' in data:", 'and False:'),
    ('M6', 'policies', '520003', '520004'),
    ('R1', 'webhook_major', 'and with_token:', 'and False:'),
    ('R1', 'shared', "('channels', 'guilds', 'webhooks')", "('channels', 'webhooks')"),
    ('R1', 'concurrent_sessions', 'bucket.name, _major(req.path, self.with_token)', 'bucket.name, req.path'),
    ('R2', 'fractional_windows', 'rounding=self.rounding', 'rounding="ROUND_FLOOR"'),
    ('R2', 'shared', 'str(bucket.limit - used)', 'str(bucket.limit)'),
    ('R2', 'shared', 'str(self._ms(end))', 'str(self._ms(now))'),
    ('R2', 'shared', 'str(self._ms(end - now))', 'str(self._ms(end))'),
    ('R3', 'shared', "headers['Retry-After']", "headers['Too-Late']"),
    ('R3', 'shared', "'retry_after': float(delay)", "'retry_after': float(delay) * 1000"),
    ('R3', 'shared', 'if consumed >= count:', 'if consumed > count:'),
    ('R3', 'shared', "scope = 'shared'", "scope = 'user'"),
    ('R3', 'every_rest_transition', 'if used >= bucket.limit:', 'if used > bucket.limit:'),
    ('R4', 'global_and_mounts', 'global_limit=50', 'global_limit=51'),
    ('R4', 'global_and_mounts', "('ip', req.ip)", "('ip', 'all')"),
    ('R4', 'global_and_mounts', 'if not interaction:', 'if True:'),
    ('R4', 'global_and_mounts', "headers['X-RateLimit-Global'] = 'true'", "headers['X-RateLimit-Global'] = 'false'"),
    ('R4', 'global_and_mounts', 'if now >= end:', 'if now > end or not used:'),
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
    ('L1', 'login', 'payloads.user(bot, bot=True)\n            if path', 'payloads.user(1, bot=True)\n            if path'),
    ('L2', 'login', 'payloads.application(bot)', 'payloads.application(1)'),
    ('L3', 'login', 'return 200, {}, dict(url=self.gateway)', 'return 200, {}, dict(url="")'),
    ('L4', 'login', 'reset_after=86400000', 'reset_after=86400'),
    ('W1', 'webhook_thread', "result.pop('user', None)", 'pass'),
    ('W1', 'webhook_thread', "if token or not _id(body['channel_id']):", 'if False:'),
    ('W1', 'every_rest_transition', 'del self.hooks[id]', 'pass'),
    ('W2', 'every_rest_transition', "if not BOOLEAN[req.query.get('wait', 'false')]", 'if False'),
    ('W2', 'attachments', 'and not req.files:\n                return 204', 'and True:\n                return 204'),
    ('W3', 'webhook_thread', 'archived=False', 'archived=True'),
    ('W3', 'webhook_thread', 'thread or channel, message_id', 'channel, message_id'),
    ('W3', 'webhook_thread', '220002', '220003'),
    ('W4', 'every_rest_transition', '10015', '10014'),
    ('W4', 'webhook_thread', '50027', '50026'),
    ('W5', 'every_rest_transition', 'del self.messages[message_id]', 'pass'),
    ('W5', 'webhook_thread', "old['channel_id'] != channel", 'False'),
    ('M1', 'every_rest_transition', '50006', '50007'),
    ('M1', 'validation', '> 2000:', '> 2001:'),
    ('M1', 'validation', '> 25 * MIB', '> 26 * MIB'),
    ('M2', 'channel_lifecycle', "old['author']['id'] != bot", 'False'),
    ('M2', 'channel_lifecycle', "message['edited_timestamp'] =", "message['other'] ="),
    ('M3', 'channel_lifecycle', 'req.at - at < self.nonce_seconds', 'False'),
    ('M3', 'validation', "len(str(body['nonce'])) > 25", "len(str(body['nonce'])) > 26"),
    ('M4', 'channel_lifecycle', "'everyone' in parse", 'False'),
    ('M4', 'validation', 'len(ids) > 100', 'len(ids) > 101'),
    ('M5', 'validation', 'len(embeds) > 10', 'len(embeds) > 11'),
    ('M5', 'validation', 'total <= 6000', 'total <= 6002'),
    ('M5', 'validation', "embed['type'] = 'rich'", "embed['type'] = 'video'"),
    ('M6', 'validation', "message.get('flags', 0) & 32768", 'False'),
    ('F1', 'form_fields', 'if not filename or match[1] in files:', 'if not filename:'),
    (
        'F1',
        'form_fields',
        'if not filename or match[1] in files:',
        "filename = filename or 'f'\n                if match[1] in files:",
    ),
    ('F1', 'form_fields', "json.loads(fields['payload_json'])", '{}'),
    ('F2', 'validation', 'file_size=20 * MIB', 'file_size=21 * MIB'),
    ('F2', 'message_boundaries', 'len(meta) > 10', 'len(meta) > 11'),
    ('F3', 'attachments', "item['description'] = desc", "item['description'] = 'wrong'"),
    ('F3', 'attachments', 'if pending:', 'if False:'),
    ('F3', 'attachments', "item['flags'] = 8", "item['flags'] = 4"),
    ('D1', 'faults', 'or plan.after:', 'or False:'),
    ('D2', 'delays_and_retry', 'await asyncio.sleep(self.body_delay)', 'await asyncio.sleep(0)'),
    ('D3', 'login', "self.violations.append(f'{method} {path} returned {status} {data}')", 'pass'),
    (
        'D4',
        'global_and_mounts',
        'mount[2](m, path, req.query, req.body, now)',
        'mount[2](m, path, req.query, None, now)',
    ),
]


def check(source, name):
    module = ModuleType('fakes.http')
    module.__package__ = 'fakes'
    sys.modules[module.__name__] = module
    exec(compile(source, str(SOURCE), 'exec'), vars(module))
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

    original = SOURCE.read_text()
    for name in sorted({case[1] for case in CASES}):
        check(original, name)
    survivors = []
    for rule, name, old, new in CASES:
        assert original.count(old) == 1, old
        try:
            check(original.replace(old, new), name)
        except (AssertionError, KeyError, pytest.fail.Exception) as exc:
            print(rule, name, old, 'killed', type(exc).__name__)
        else:
            survivors.append((rule, name, old))
    print(len(CASES) - len(survivors), 'killed,', len(survivors), 'survived', survivors)
    sys.exit(bool(survivors))
