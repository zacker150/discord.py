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
M = [
    (
        'judge: no comparison at all',
        "        if window is None or known is None:\n            return 'unknown'\n",
        "        return 'unknown'\n",
    ),
    ('judge: nothing is news', '        is_news = sent > self._since\n', '        is_news = False\n'),
    (
        'judge: older reply is used',
        'if not is_news and window.end <= (known.answered if self.expires is not None else known.end):',
        'if not is_news and self.expires is None and window.end <= known.end:',
    ),
    (
        'judge: reply of an ended window is used',
        '(known.answered if self.expires is not None else known.end)',
        'known.answered',
    ),
    ('judge: late is < and not <=', 'if not is_news and window.end <= (', 'if not is_news and window.end < ('),
    (
        'judge: rounded times ignored',
        'window.end <= (known.answered if self.expires is not None else known.end):',
        '(window.end <= known.answered or (self.expires is None and window.answered < known.end)):',
    ),
    (
        'judge: clock that goes back is trusted',
        "        if is_news and window.answered < known.answered:\n            # Discord's clock doesn't go back, so one of the two replies is wrong\n            return 'unknown'\n",
        '',
    ),
    ('judge: next window not noticed', 'if window.answered >= known.end or (', 'if ('),
    ('judge: next is > and not >=', 'if window.answered >= known.end or (', 'if window.answered > known.end or ('),
    ('judge: another hash is ignored', ' or (window.bucket != known.bucket and window.end != known.end)', ''),
    (
        'judge: another hash is always another window',
        ' or (window.bucket != known.bucket and window.end != known.end)',
        ' or window.bucket != known.bucket',
    ),
    ('parse: times that are not finite', ' if math.isfinite(answered) else None', ''),
    ('update: late reply is used', "        if meaning == 'late':\n            return False\n", ''),
    (
        'update: new window trusts the header',
        '            remaining = limit - self.outgoing\n            self._left',
        '            remaining = limit\n            self._left',
    ),
    ('update: new window keeps the header count', '            self._left = limit\n            if', '            if'),
    (
        'update: rounded start is stored',
        '                window = window._replace(answered=known.end)\n',
        '                pass\n',
    ),
    (
        'update: last reply moves the end',
        'shift = min(expires - window.end, self.expires - known.end)',
        'shift = expires - window.end',
    ),
    (
        'update: first reply moves the end',
        'shift = min(expires - window.end, self.expires - known.end)',
        'shift = self.expires - known.end',
    ),
    (
        'update: ends that disagree, the later one counts',
        '                self._is_unsure, end = True, early\n',
        '                self._is_unsure = True\n',
    ),
    (
        'update: ends that disagree, not remembered',
        '                self._is_unsure, end = True, early\n',
        '                end = early\n',
    ),
    ('update: ends never disagree', '            if end - early > now - sent:\n', '            if False:\n'),
    ('update: ends always disagree', '            if end - early > now - sent:\n', '            if end > early:\n'),
    (
        'update: still unsure in the next window',
        '            self._is_unsure = False\n            remaining',
        '            remaining',
    ),
    (
        'update: time of an older answer is stored',
        'answered=max(known.answered, window.answered)',
        'answered=window.answered',
    ),
    ('update: stored end only of the last reply', ', end=end)', ')'),
    ('StaleReset: no max()', '            expires = max(expires, self.expires)\n', '            pass\n'),
    (
        'update: a wrong end stays for good',
        'elif self.expires is not None and (sent <= self._since or expires <= now):',
        'elif self.expires is not None:',
    ),
    ('update: reply without times ends the window', '(sent <= self._since or expires <= now)', 'sent <= self._since'),
    (
        'update: time of the news is not stored',
        '        self._since = now\n        self._start_timer()',
        '        self._start_timer()',
    ),
    ('update: known window forgotten', 'if window is not None or self.expires is None:', 'if True:'),
    ('update: last window kept', 'if window is not None or self.expires is None:', 'if window is not None:'),
    (
        'update: new limit not added to own count',
        'remaining = self.remaining + limit - self.limit',
        'remaining = self.remaining',
    ),
    (
        'update: timer uses the old end',
        '        self.expires = expires\n        self._since = now\n        self._start_timer()\n',
        '        self._since = now\n        self._start_timer()\n        self.expires = expires\n',
    ),
    ('InFlight: trust the header', 'self.remaining = min(remaining, left)', 'self.remaining = left'),
    ('InFlight: header not used', 'self.remaining = min(remaining, left)', 'self.remaining = remaining'),
    (
        'reset: no _wake()',
        '        self.remaining = self.limit - self.outgoing\n        self._wake()',
        '        self.remaining = self.limit - self.outgoing',
    ),
    (
        'reset: outgoing forgotten',
        '        self.remaining = self.limit - self.outgoing\n',
        '        self.remaining = self.limit\n',
    ),
    (
        'reset: time is not stored',
        '        self.expires = None\n        self._since = time.monotonic()\n',
        '        self.expires = None\n',
    ),
    ('reset: many ask after an unsure window', 'self._is_unsure, self.limit = False, 1', 'self._is_unsure = False'),
    (
        'reset: header count stays',
        '        self._left = self.limit\n        self.remaining = self.limit - self.outgoing\n',
        '        self.remaining = self.limit - self.outgoing\n',
    ),
    ('release: late token is kept', '        if is_unused and self.remaining < self._left:', '        if False:'),
    ('release: token returned without a known window', 'is_unused and self.remaining < self._left', 'is_unused'),
    ('release: token returned to everybody', 'is_unused and self.remaining < self._left', 'self.remaining < self._left'),
    (
        'release: returned token wakes nobody',
        '            self.remaining += 1\n            self._wake()\n',
        '            self.remaining += 1\n',
    ),
    ('acquire: header count stays', '        self._left -= 1\n', ''),
    (
        'release: no reset',
        '            # No reply said when the window ends, so there is nothing to wait for\n            self.reset()',
        '            pass',
    ),
    (
        'release: reset whenever no window is known',
        'if self.remaining <= 0 and self.expires is None:',
        'if self.expires is None:',
    ),
    (
        'release: reset although a window is known',
        'if self.remaining <= 0 and self.expires is None:',
        'if self.remaining <= 0:',
    ),
    (
        'release: earlier late reply still counts',
        'token.sent, token.is_unused = time.monotonic(), False',
        'token.sent = time.monotonic()',
    ),
    (
        '_wake: cancelled ones count',
        '                future.set_result(None)\n                count -= 1\n',
        '                future.set_result(None)\n            count -= 1\n',
    ),
    ('is_inactive ignores outgoing', ' and self.outgoing == 0 and', ' and'),
    ('is_inactive ignores the queue', ' and len(self._pending_requests) == 0\n', '\n'),
    (
        'retry: waits for the bucket after the last try',
        'is_exhausted and not token.is_unused and tries < 4',
        'is_exhausted and not token.is_unused',
    ),
    (
        'retry: waits for a window that its reply is not about',
        'is_exhausted and not token.is_unused and tries < 4',
        'is_exhausted and tries < 4',
    ),
    (
        'retry: waits for the window that is there after the body',
        'reset_after = 0.0 if reset_at is None else reset_at - time.monotonic()',
        'reset_after = 0.0 if reset_at is None else ratelimit.time_left()',
    ),
    ('retry: length measured before the body', 'reset_at - time.monotonic()', 'reset_at - token.sent'),
    (
        'merge: duplicate stays',
        'ratelimit.merge_into(self._buckets.setdefault(key, ratelimit))',
        'self._buckets.setdefault(key, ratelimit)',
    ),
    (
        'SharedBucketReplaced: plain assignment',
        'ratelimit.merge_into(self._buckets.setdefault(key, ratelimit))',
        'self._buckets[key] = ratelimit',
    ),
    ('merge: other major parameters forgotten', 'if first_key == route_key:', 'if name == key:'),
    (
        'merge: requests on their way forgotten',
        '        other.outgoing += self.outgoing\n        other.remaining -= self.outgoing\n',
        '',
    ),
    ('merge: tokens on their way forgotten', '        other.remaining -= self.outgoing\n', ''),
    (
        'merge: moved to the end',
        'waiting = heapq.merge(other._pending_requests, self._pending_requests, key=lambda entry: entry[0])',
        'waiting = [*other._pending_requests, *self._pending_requests]',
    ),
    (
        'merge: queue forgotten',
        'waiting = heapq.merge(other._pending_requests, self._pending_requests, key=lambda entry: entry[0])',
        'waiting = other._pending_requests',
    ),
    (
        'merge: nobody is woken',
        '        self.__dict__ = other.__dict__\n        self._wake()\n',
        '        self.__dict__ = other.__dict__\n',
    ),
    (
        'merge: old timer goes on',
        '        if self._timer is not None:\n            self._timer.cancel()\n        other.outgoing',
        '        other.outgoing',
    ),
    ('merge: with itself', '        if self.__dict__ is other.__dict__:\n            return\n', ''),
    (
        'hash change: old key stays',
        '                                    if self._buckets.get(key) is ratelimit:\n                                        del self._buckets[key]\n',
        '',
    ),
    ('hash change: other limiter removed', 'if self._buckets.get(key) is ratelimit:', 'if key in self._buckets:'),
    ('reopen: old remaining', '            new.remaining = new._left = new.limit\n', '            pass\n'),
    ('ResetErrno: Windows numbers not retried', 'e.errno in (54, 10054) or (reset and', '(reset and'),
    (
        'global: waits longer for the bucket too',
        'delay = max(retry_after, reset_after)',
        "delay = retry_after if data.get('global') else max(retry_after, reset_after)",
    ),
    ('update: no _wake()', '        self._start_timer()\n        self._wake()\n', '        self._start_timer()\n'),
    ('update: no timer', '        self._start_timer()\n        self._wake()\n', '        self._wake()\n'),
    (
        'update: old timer not cancelled',
        '        if self._timer is not None:\n            self._timer.cancel()\n        self._timer = self._loop',
        '        self._timer = self._loop',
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
    ('global limit lasts as long as the bucket wait', 'time.monotonic() + retry_after)', 'time.monotonic() + delay)'),
    ('ResetErrno: POST retried too', "(reset and method in ('GET', 'DELETE'))", 'reset'),
    ('ResetErrno: cause not looked at', ' or isinstance(e.__cause__, ConnectionResetError)', ''),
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
    ('reopen: no timer', '            new._start_timer()\n', '            pass\n'),
    (
        'reopen: shared object split',
        '{key: reopened[bucket] for key, bucket in self._buckets.items()}',
        '{key: bucket.reopen() for key, bucket in self._buckets.items()}',
    ),
    (
        'body read before headers are used',
        [
            (
                '                        # Reading can fail or be cancelled, so this comes after the headers were used\n                        # even errors have text involved in them so this is safe to call\n                        data = await json_or_text(response)\n\n',
                '',
            ),
            (
                '                        # Update and use rate limit information if the bucket header is present\n',
                '                        data = await json_or_text(response)\n                        # Update and use rate limit information if the bucket header is present\n',
            ),
        ],
        '',
    ),
    (
        'global wait before the token',
        [
            (
                '                # The global rate limit can be extended while we wait for it\n                while self._global_until > time.monotonic():\n                    await asyncio.sleep(self._global_until - time.monotonic())\n\n',
                '',
            ),
            (
                '        async with _RatelimitToken(ratelimit) as token:\n',
                '        # The global rate limit can be extended while we wait for it\n        while self._global_until > time.monotonic():\n            await asyncio.sleep(self._global_until - time.monotonic())\n\n        async with _RatelimitToken(ratelimit) as token:\n',
            ),
        ],
        '',
    ),
]


def run(name, text):
    open(path, 'w', encoding='utf-8', newline='').write(text)
    env = dict(os.environ, PYTHONPATH=root)
    code = (
        'import faulthandler,sys,pytest;faulthandler.dump_traceback_later(120,exit=True);'
        "sys.exit(pytest.main(['-q','-p','no:cacheprovider','-p','no:faulthandler','-W','ignore','-x','--no-header','specs/http-ratelimit/repro']))"
    )
    r = subprocess.run([py, '-c', code], cwd=root, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    failed = re.findall(r'FAILED (\S+)', r.stdout)
    print(
        f'{"CAUGHT " if r.returncode else "MISSED "} {name:50} {failed[0].split("::")[1] if failed else r.returncode}',
        flush=True,
    )


try:
    for n, (name, old, new) in enumerate(M):
        if n % shards != shard:
            continue
        text = original
        for piece, other in [(old, new)] if isinstance(old, str) else old:
            if original.count(piece) != 1:
                print('BAD STRING', name, original.count(piece), flush=True)
                break
            text = text.replace(piece, other)
        else:
            run(name, text)
finally:
    open(path, 'w', encoding='utf-8', newline='').write(original)
