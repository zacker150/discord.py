"""Removes one piece of fix.patch at a time and runs the tests here. A piece that no test misses would be unprotected.

python mutate.py ROOT PYTHON [SHARD SHARDS]
ROOT is a copy of the repository with the patches and with specs/http-ratelimit. The script changes ROOT/discord/http.py
and restores it at the end. To run several at once, give each its own copy: "... 0 3", "... 1 3", "... 2 3".
"""

import os
import re
import subprocess
import sys

root, py = sys.argv[1:3]
shard, shards = map(int, sys.argv[3:5] or (0, 1))
path = os.path.join(root, 'discord', 'http.py')
original = open(path, encoding='utf-8').read()
P = '                '
M = [
    ('window: no comparison at all', '        if new is None or window is None:\n', '        if True:\n'),
    ('StaleReset: no max()', '                expires = max(expires, self.expires)', '                pass'),
    (
        'window: last reply sets the end, no min()',
        '            expires = min(expires, self.expires + end - window[2])\n',
        '',
    ),
    ('window: known end not moved', 'min(expires, self.expires + end - window[2])', 'min(expires, self.expires)'),
    ('window: end not carried over', '            expires += end - new[2]\n', ''),
    ('window: stored end only of last reply', '            new = (new[0], window[1], end)\n', ''),
    (
        'window: older reply is used',
        '        elif new[2] <= (window[1] if self.expires is not None else window[2]):',
        '        elif self.expires is None and new[2] <= window[2]:',
    ),
    ('window: reply of an ended one is used', '(window[1] if self.expires is not None else window[2])', 'window[1]'),
    ('window: hash ignored', 'elif new[0] != window[0] or new[1] >= window[2] or', 'elif new[1] >= window[2] or'),
    ('window: newer one not noticed', 'or new[1] >= window[2] or', 'or'),
    (
        'window: rounded times ignored',
        '        elif new[2] <= (window[1] if self.expires is not None else window[2]):',
        '        elif new[2] <= window[1] or (self.expires is None and new[1] < window[2]):',
    ),
    (
        'window: new one trusts the header',
        '            remaining = limit - self.outgoing\n        else',
        '            remaining = limit\n        else',
    ),
    (
        'InFlight: trust the header',
        "self.remaining = min(remaining, int(headers.get('X-Ratelimit-Remaining', 0)))",
        "self.remaining = int(headers.get('X-Ratelimit-Remaining', 0))",
    ),
    (
        'InFlight: header not used',
        "self.remaining = min(remaining, int(headers.get('X-Ratelimit-Remaining', 0)))",
        'self.remaining = remaining',
    ),
    ('update: no _wake()', '        self._start_timer()\n        self._wake()\n', '        self._start_timer()\n'),
    ('update: no timer', '        self._start_timer()\n        self._wake()\n', '        self._wake()\n'),
    (
        'update: old timer not cancelled',
        '        if self._timer is not None:\n            self._timer.cancel()\n        self._timer = self._loop',
        '        self._timer = self._loop',
    ),
    (
        'reset: no _wake()',
        '        self.remaining = self.limit - self.outgoing\n        self._wake()',
        '        self.remaining = self.limit - self.outgoing',
    ),
    (
        'acquire: woken+cancelled does not pass token on',
        '                if self.remaining > 0 and not future.cancelled():\n                    self._wake_next()',
        '                pass',
    ),
    ('EvictsLive: is_inactive ignores expires', 'delta >= 300 and self.expires is None and', 'delta >= 300 and'),
    (
        'TimeoutIgnored: _wake wakes only remaining',
        'count = len(self._pending_requests) if self.is_too_long(self.time_left()) else self.remaining',
        'count = self.remaining',
    ),
    (
        'TimeoutIgnored: _wake only looks if empty',
        'if self.is_too_long(self.time_left()) else self.remaining',
        'if self.remaining <= 0 and self.is_too_long(self.time_left()) else self.remaining',
    ),
    (
        '__aexit__: no reset',
        '            # No reply said when the window ends, so there is nothing to wait for\n            self.reset()',
        '            pass',
    ),
    (
        'GlobalOverlap: later reply wins',
        'self._global_until = max(self._global_until, time.monotonic() + retry_after)',
        'self._global_until = time.monotonic() + retry_after',
    ),
    (
        'GlobalIgnored: gate checked on first try only',
        '                while self._global_until > time.monotonic():',
        '                while tries == 0 and self._global_until > time.monotonic():',
    ),
    (
        'Global: looked at only once',
        '                while self._global_until > time.monotonic():',
        '                if self._global_until > time.monotonic():',
    ),
    (
        'GlobalRaises: maximum applies to global',
        'if not is_global and ratelimit.is_too_long(delay):',
        'if ratelimit.is_too_long(delay):',
    ),
    ('LimitHeaderLost: 429 headers skipped', 'if response.status != 429 or is_exhausted:', 'if response.status != 429:'),
    ('LimitHeaderLost: 429 with tokens left is used', 'if response.status != 429 or is_exhausted:', 'if True:'),
    ('LimitHeaderLost: 429 waits retry_after only', 'delay = max(retry_after, reset_after)', 'delay = retry_after'),
    ('RetryBeforeReset: backoff only', 'delay = max(1 + tries * 2, reset_after)', 'delay = 1 + tries * 2'),
    (
        'RetryBeforeReset: 5xx never raises RateLimited',
        '                            if ratelimit.is_too_long(delay):\n                                raise RateLimited(delay)\n                            await asyncio.sleep(delay)',
        '                            await asyncio.sleep(delay)',
    ),
    ('waits for the bucket after the last try', 'if is_exhausted and tries < 4 else 0.0', 'if is_exhausted else 0.0'),
    ('global limit lasts as long as the bucket wait', 'time.monotonic() + retry_after)', 'time.monotonic() + delay)'),
    ('late reply: retry waits for the current window', 'is_exhausted = is_exhausted and ratelimit.remaining <= 0', 'pass'),
    ('ResetErrno: POST retried too', "(reset and method in ('GET', 'DELETE'))", 'reset'),
    ('ResetErrno: cause not looked at', ' or isinstance(e.__cause__, ConnectionResetError)', ''),
    (
        'DiscoveryLost: first limiter not reused',
        P + 'if first is not None:\n                    self._buckets[key] = first',
        P + 'pass',
    ),
    (
        'SharedBucketReplaced: plain assignment',
        "self._buckets.setdefault(f'{discord_hash}:{route.major_parameters}', ratelimit)",
        "self._buckets[f'{discord_hash}:{route.major_parameters}'] = ratelimit",
    ),
    ('EndlessDelay: retry_after None not checked', ' or retry_after is None:', ':'),
    (
        'TokensRefused: refuse before looking at tokens',
        '        while self.remaining <= 0:\n            delay = self.time_left()\n',
        '        if self.is_too_long(self.time_left()):\n            raise RateLimited(self.time_left())\n        while self.remaining <= 0:\n            delay = self.time_left()\n',
    ),
    (
        'acquire: never raises RateLimited',
        '            if self.is_too_long(delay):\n                raise RateLimited(delay)\n\n            future',
        '            future',
    ),
    ('reopen: not done', '        if self._buckets_loop is not loop:', '        if False:'),
    (
        'reopen: everything forgotten',
        '        new = copy.copy(self)\n',
        '        new = Ratelimit(self._max_ratelimit_timeout)\n',
    ),
    ('reopen: old loop', '        new._loop = asyncio.get_running_loop()\n', ''),
    ('reopen: old queue', '        new._pending_requests = deque()\n', ''),
    ('reopen: old outgoing', '        new.outgoing = 0\n', ''),
    ('reopen: old remaining', '            new.remaining = new.limit\n', '            pass\n'),
    ('reopen: no timer', '            new._start_timer()\n', '            pass\n'),
    (
        'reopen: shared object split',
        '{key: reopened[bucket] for key, bucket in self._buckets.items()}',
        '{key: bucket.reopen() for key, bucket in self._buckets.items()}',
    ),
    ('body read before headers are used', None, None),
]
try:
    for n, (name, old, new) in enumerate(M):
        if n % shards != shard:
            continue
        if old is None:
            a = '                        # Reading can fail or be cancelled, so this comes after the headers were used\n                        # even errors have text involved in them so this is safe to call\n                        data = await json_or_text(response)\n\n'
            b = '                        # Update and use rate limit information if the bucket header is present\n'
            assert a in original and b in original
            text = original.replace(a, '').replace(b, '                        data = await json_or_text(response)\n' + b)
        else:
            if original.count(old) != 1:
                print('BAD STRING', name, original.count(old), flush=True)
                continue
            text = original.replace(old, new)
        open(path, 'w', encoding='utf-8', newline='').write(text)
        env = dict(os.environ, PYTHONPATH=root)
        code = (
            'import faulthandler,sys,pytest;faulthandler.dump_traceback_later(60,exit=True);'
            "sys.exit(pytest.main(['-q','-p','no:cacheprovider','-p','no:faulthandler','-W','ignore','-x','--no-header','specs/http-ratelimit/repro']))"
        )
        r = subprocess.run([py, '-c', code], cwd=root, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        failed = re.findall(r'FAILED (\S+)', r.stdout)
        print(
            f'{"CAUGHT " if r.returncode else "MISSED "} {name:50} {failed[0].split("::")[1] if failed else r.returncode}',
            flush=True,
        )
finally:
    open(path, 'w', encoding='utf-8', newline='').write(original)
