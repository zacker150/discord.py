"""Removes one piece of the fix at a time and runs the tests here. A piece that no test misses would be unprotected.

python mutate.py ROOT PYTHON [SHARD SHARDS]
ROOT is a copy of the repository with all fixes of specs/http-ratelimit. The script changes ROOT/discord/http.py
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
# (what is missing then, [(old text, new text), ...])
M = [
    (
        'judge: no comparison at all',
        [("        if window is None or known is None:\n            return 'unknown'\n", "        return 'unknown'\n")],
    ),
    ('judge: nothing is news', [('        is_news = sent >= self._since\n', '        is_news = False\n')]),
    ('judge: sent in the same moment is no news', [('is_news = sent >= self._since', 'is_news = sent > self._since')]),
    ('update: sent in the same moment is no news', [('(sent < self._since or', '(sent <= self._since or')]),
    (
        'judge: older reply is used',
        [
            (
                'if not is_news and window.end <= (known.answered if self.expires is not None else known.end):',
                'if not is_news and self.expires is None and window.end <= known.end:',
            )
        ],
    ),
    (
        'judge: reply of an ended window is used',
        [('(known.answered if self.expires is not None else known.end)', 'known.answered')],
    ),
    ('judge: late is < and not <=', [('if not is_news and window.end <= (', 'if not is_news and window.end < (')]),
    (
        'judge: rounded times ignored',
        [
            (
                'window.end <= (known.answered if self.expires is not None else known.end):',
                '(window.end <= known.answered or (self.expires is None and window.answered < known.end)):',
            )
        ],
    ),
    (
        'judge: clock that goes back is trusted',
        [
            (
                "        if is_news and window.answered < known.answered:\n            # Discord's clock doesn't go back, so one of the two replies is wrong\n            return 'unknown'\n",
                '',
            )
        ],
    ),
    ('judge: next window not noticed', [('if window.answered >= known.end - 0.005 or (', 'if (')]),
    ('judge: another hash is ignored', [(' or (window.bucket != known.bucket and window.end != known.end)', '')]),
    (
        'judge: another hash is always another window',
        [(' or (window.bucket != known.bucket and window.end != known.end)', ' or window.bucket != known.bucket')],
    ),
    ('parse: times that are not finite', [(' if math.isfinite(answered) else None', '')]),
    ('update: late reply is used', [("        if meaning == 'late':\n            return False\n", '')]),
    (
        'update: new window trusts the header',
        [
            (
                '            remaining = limit - self.outgoing\n            self._left',
                '            remaining = limit\n            self._left',
            )
        ],
    ),
    ('update: new window keeps the header count', [('            self._left = limit\n            if', '            if')]),
    (
        'update: rounded start is stored',
        [('                window = window._replace(answered=known.end)\n', '                pass\n')],
    ),
    (
        'update: last reply moves the end',
        [('shift = min(expires - window.end, self.expires - known.end)', 'shift = expires - window.end')],
    ),
    (
        'update: first reply moves the end',
        [('shift = min(expires - window.end, self.expires - known.end)', 'shift = self.expires - known.end')],
    ),
    (
        'update: ends that disagree, the later one counts',
        [('                self._is_unsure, end = True, early.end\n', '                self._is_unsure = True\n')],
    ),
    (
        'update: ends that disagree, not remembered',
        [('                self._is_unsure, end = True, early.end\n', '                end = early.end\n')],
    ),
    (
        'update: ends never disagree',
        [
            (
                'if not self._learn_step(known, window) and end - early.end > now - sent:',
                'if not self._learn_step(known, window) and False:',
            )
        ],
    ),
    (
        'update: ends always disagree',
        [
            (
                'if not self._learn_step(known, window) and end - early.end > now - sent:',
                'if not self._learn_step(known, window) and end > early.end:',
            )
        ],
    ),
    (
        'update: still unsure in the next window',
        [('            self._is_unsure = False\n            remaining', '            remaining')],
    ),
    (
        'update: time of an older answer is stored',
        [('answered=max(known.answered, window.answered)', 'answered=window.answered')],
    ),
    ('update: stored end only of the last reply', [(', end=end)', ')')]),
    ('StaleReset: no max()', [('            expires = max(expires, self.expires)\n', '            pass\n')]),
    (
        'update: a wrong end stays for good',
        [('elif self.expires is not None and (sent < self._since or expires <= now):', 'elif self.expires is not None:')],
    ),
    ('update: reply without times ends the window', [('(sent < self._since or expires <= now)', 'sent < self._since')]),
    (
        'update: time of the news is not stored',
        [('        self._since = now\n        self._quota = None\n', '        self._quota = None\n')],
    ),
    ('update: known window forgotten', [('if window is not None or self.expires is None:', 'if True:')]),
    ('update: last window kept', [('if window is not None or self.expires is None:', 'if window is not None:')]),
    (
        'update: new limit not added to own count',
        [('remaining = self.remaining + limit - self.limit', 'remaining = self.remaining')],
    ),
    (
        'update: timer uses the old end',
        [
            ('        self.expires = expires\n        self._since = now\n', '        self._since = now\n'),
            (
                '        self._start_window()\n        self._wake()\n        return True\n',
                '        self._start_window()\n        self.expires = expires\n        self._wake()\n        return True\n',
            ),
        ],
    ),
    ('InFlight: trust the header', [('self.remaining = min(remaining, left)', 'self.remaining = left')]),
    ('InFlight: header not used', [('self.remaining = min(remaining, left)', 'self.remaining = remaining')]),
    (
        'reset: no _wake()',
        [
            (
                '            self._start_timer(1.0, self._end_quota)\n        self._wake()\n',
                '            self._start_timer(1.0, self._end_quota)\n',
            )
        ],
    ),
    (
        'reset: outgoing forgotten',
        [('        self.remaining = self.limit - self.outgoing\n', '        self.remaining = self.limit\n')],
    ),
    (
        'reset: time is not stored',
        [('        self.expires = None\n        self._since = self._loop.time()\n', '        self.expires = None\n')],
    ),
    ('reset: many ask after an unsure window', [('self._is_unsure, self._quota = False, 1', 'self._is_unsure = False')]),
    (
        'reset: header count stays',
        [
            (
                '        self._left = self.limit\n        self.remaining = self.limit - self.outgoing\n',
                '        self.remaining = self.limit - self.outgoing\n',
            )
        ],
    ),
    ('release: late token is kept', [('        elif is_unused and self.remaining < self._left:', '        elif False:')]),
    ('release: token returned without a known window', [('is_unused and self.remaining < self._left', 'is_unused')]),
    ('release: token returned to everybody', [('is_unused and self.remaining < self._left', 'self.remaining < self._left')]),
    (
        'release: returned token wakes nobody',
        [('            self.remaining += 1\n            self._wake()\n', '            self.remaining += 1\n')],
    ),
    ('acquire: header count stays', [('        self.ratelimit._left -= 1\n', '')]),
    (
        'release: no reset',
        [
            (
                '            # No reply said when the window ends, so there is nothing to wait for\n            self.reset()',
                '            pass',
            )
        ],
    ),
    (
        'release: reset whenever no window is known',
        [('if self.remaining <= 0 and self.expires is None:', 'if self.expires is None:')],
    ),
    (
        'release: reset although a window is known',
        [('if self.remaining <= 0 and self.expires is None:', 'if self.remaining <= 0:')],
    ),
    (
        'release: earlier late reply still counts',
        [('token.sent, token.is_unused = loop.time(), False', 'token.sent = loop.time()')],
    ),
    (
        '_wake: cancelled ones count',
        [
            (
                '                future.set_result(None)\n                count -= 1\n',
                '                future.set_result(None)\n            count -= 1\n',
            )
        ],
    ),
    ('is_inactive ignores outgoing', [(' and self.outgoing == 0 and', ' and')]),
    ('is_inactive ignores the queue', [(' and len(self._pending_requests) == 0\n', '\n')]),
    (
        'retry: waits for the bucket after the last try',
        [('is_exhausted and not is_late and tries < 4', 'is_exhausted and not is_late')],
    ),
    (
        'retry: waits for a window that its reply is not about',
        [('is_exhausted and not is_late and tries < 4', 'is_exhausted and tries < 4')],
    ),
    (
        'retry: waits for the window that is there after the body',
        [
            (
                'reset_after = 0.0 if reset_at is None else reset_at - loop.time()',
                'reset_after = 0.0 if reset_at is None else ratelimit.time_left()',
            )
        ],
    ),
    ('retry: length measured before the body', [('reset_at - loop.time()', 'reset_at - token.sent')]),
    (
        'merge: duplicate stays',
        [
            (
                '        if other is not ratelimit:\n            ratelimit.merge_into(other)\n',
                '        if False:\n            ratelimit.merge_into(other)\n',
            )
        ],
    ),
    (
        'SharedBucketReplaced: plain assignment',
        [('        other = self._buckets.setdefault(key, ratelimit)\n', '        other = self._buckets[key] = ratelimit\n')],
    ),
    ('merge: other major parameters forgotten', [('if first_key == route_key:', 'if name == key:')]),
    (
        'merge: requests on their way forgotten',
        [('        other.outgoing += self.outgoing\n        other.remaining -= self.outgoing\n', '')],
    ),
    ('merge: tokens on their way forgotten', [('        other.remaining -= self.outgoing\n', '')]),
    ('merge: moved to the end', [('        heapq.heapify(other._pending_requests)\n', '')]),
    ('merge: queue forgotten', [('        other._pending_requests += self._pending_requests\n', '')]),
    (
        'merge: nobody is woken',
        [
            (
                '        heapq.heapify(other._pending_requests)\n        other._wake()\n',
                '        heapq.heapify(other._pending_requests)\n',
            )
        ],
    ),
    (
        'merge: old timer goes on',
        [
            (
                'ses ``other``."""\n        if self._timer is not None:\n            self._timer.cancel()\n',
                'ses ``other``."""\n',
            )
        ],
    ),
    ('merge: with itself', [('        if other is not ratelimit:\n', '        if True:\n')]),
    (
        'hash change: old key stays',
        [
            (
                '                                    if self._buckets.get(key) is token.ratelimit:\n                                        del self._buckets[key]\n',
                '',
            )
        ],
    ),
    ('hash change: other limiter removed', [('if self._buckets.get(key) is token.ratelimit:', 'if key in self._buckets:')]),
    ('ResetErrno: Windows numbers not retried', [('e.errno in (54, 10054) or (reset and', '(reset and')]),
    (
        'update: no _wake()',
        [
            (
                '        self._start_window()\n        self._wake()\n        return True\n',
                '        self._start_window()\n        return True\n',
            )
        ],
    ),
    (
        'update: no timer',
        [
            (
                '        self._start_window()\n        self._wake()\n        return True\n',
                '        self._wake()\n        return True\n',
            )
        ],
    ),
    (
        'update: old timer not cancelled',
        [
            (
                '        if self._timer is not None:\n            self._timer.cancel()\n        self._timer = self._loop',
                '        self._timer = self._loop',
            )
        ],
    ),
    (
        'acquire: woken+cancelled does not pass token on',
        [('                    self.ratelimit._wake()\n', '                    pass\n')],
    ),
    ('EvictsLive: is_inactive ignores expires', [('delta >= 300 and self.expires is None and', 'delta >= 300 and')]),
    (
        'TimeoutIgnored: _wake wakes only remaining',
        [
            (
                'count = len(self._pending_requests) if self.is_too_long(self.time_left()) else self.available',
                'count = self.available',
            )
        ],
    ),
    (
        'TimeoutIgnored: _wake only looks if empty',
        [
            (
                'if self.is_too_long(self.time_left()) else self.available',
                'if self.available <= 0 and self.is_too_long(self.time_left()) else self.available',
            )
        ],
    ),
    (
        'GlobalOverlap: later reply wins',
        [
            (
                'self._global_until = max(self._global_until, loop.time() + retry_after)',
                'self._global_until = loop.time() + retry_after',
            )
        ],
    ),
    (
        'GlobalIgnored: gate checked on first try only',
        [
            (
                '                while self._global_until > loop.time():',
                '                while tries == 0 and self._global_until > loop.time():',
            )
        ],
    ),
    (
        'Global: looked at only once',
        [
            (
                '                while self._global_until > loop.time():',
                '                if self._global_until > loop.time():',
            )
        ],
    ),
    (
        'GlobalRaises: maximum applies to global',
        [('if not is_global and token.ratelimit.is_too_long(delay):', 'if token.ratelimit.is_too_long(delay):')],
    ),
    ('LimitHeaderLost: 429 headers skipped', [('if response.status != 429 or is_exhausted:', 'if response.status != 429:')]),
    ('LimitHeaderLost: 429 with tokens left is used', [('if response.status != 429 or is_exhausted:', 'if True:')]),
    ('LimitHeaderLost: 429 waits retry_after only', [('delay = max(retry_after, reset_after)', 'delay = retry_after')]),
    ('RetryBeforeReset: backoff only', [('delay = max(1 + tries * 2, reset_after)', 'delay = 1 + tries * 2')]),
    (
        'RetryBeforeReset: 5xx never raises RateLimited',
        [
            (
                '                            if token.ratelimit.is_too_long(delay):\n                                raise RateLimited(delay)\n                            await',
                '                            await',
            )
        ],
    ),
    ('global limit lasts as long as the bucket wait', [('loop.time() + retry_after)', 'loop.time() + delay)')]),
    ('ResetErrno: POST retried too', [("(reset and method in ('GET', 'DELETE'))", 'reset')]),
    ('ResetErrno: cause not looked at', [(' or isinstance(e.__cause__, ConnectionResetError)', '')]),
    ('EndlessDelay: retry_after None not checked', [(' or retry_after is None:', ':')]),
    (
        'TokensRefused: refuse before looking at tokens',
        [
            (
                '        while self.ratelimit.available <= 0:\n',
                '        if self.ratelimit.is_too_long(self.ratelimit.time_left()):\n            raise RateLimited(self.ratelimit.time_left())\n        while self.ratelimit.available <= 0:\n',
            )
        ],
    ),
    (
        'acquire: never raises RateLimited',
        [
            (
                '            if self.ratelimit.is_too_long(delay):\n                raise RateLimited(delay)\n\n            future',
                '            future',
            )
        ],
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
    ),
    (
        'global wait before the token',
        [
            (
                '                # The global rate limit can be extended while we wait for it\n                while self._global_until > loop.time():\n                    await asyncio.sleep(self._global_until - loop.time())\n\n',
                '',
            ),
            (
                '        async with _RatelimitToken(ratelimit) as token:\n',
                '        # The global rate limit can be extended while we wait for it\n        while self._global_until > loop.time():\n            await asyncio.sleep(self._global_until - loop.time())\n\n        async with _RatelimitToken(ratelimit) as token:\n',
            ),
        ],
    ),
    (
        'merge: users of a merged limiter follow only once',
        [
            (
                '        while self._ratelimit.merged_into is not None:\n            self._ratelimit = self._ratelimit.merged_into\n        return self._ratelimit\n',
                '        return self._ratelimit.merged_into or self._ratelimit\n',
            )
        ],
    ),
    (
        'merge: other keys still lead to the old limiter',
        [('                if value is ratelimit:\n', '                if False:\n')],
    ),
    (
        'merge: time of the last request forgotten',
        [('        other._last_request = max(other._last_request, self._last_request)\n', '')],
    ),
    ('refused: goes to the end of the queue', [('(refusals - 1, number)', '(0, next(self._numbers))')]),
    ('refused: every refused request is alike', [('(refusals - 1, number)', '(-1, number)')]),
    (
        'refused: keeps its token',
        [('        self.release()\n        refusals, number = self._place\n', '        refusals, number = self._place\n')],
    ),
    ('refused: all of them ask', [('        if response.status == 429:\n            self._is_unsure = True\n', '')]),
    (
        'refused: no try is the last one',
        [('is_exhausted and not is_global and tries < 4', 'is_exhausted and not is_global')],
    ),
    ('refused: after a global limit too', [('is_exhausted and not is_global and tries < 4', 'is_exhausted and tries < 4')]),
    ('refused: longer limit ignored', [('if not is_refused or retry_after > window + 0.01:', 'if not is_refused:')]),
    ('refused: always sleeps first', [('if not is_refused or retry_after > window + 0.01:', 'if True:')]),
    ('refused: its token counts as used', [('is_late or response.status == 429', 'is_late')]),
    ('quota: never ends without a reply', [('            self._start_timer(1.0, self._end_quota)\n', '')]),
    (
        'quota: nobody is woken when it ends',
        [
            (
                '    def _end_quota(self) -> None:\n        self._quota = None\n        self._wake()\n',
                '    def _end_quota(self) -> None:\n        self._quota = None\n',
            )
        ],
    ),
    (
        'quota: a reply does not end it',
        [('        self._since = now\n        self._quota = None\n', '        self._since = now\n')],
    ),
    ('quota: not used up', [('            self.ratelimit._quota -= 1\n', '            pass\n')]),
    (
        'quota: stays in the next window',
        [('        self._quota = None\n        if self._is_unsure:\n', '        if self._is_unsure:\n')],
    ),
    ('no head start for the refused requests of others', [('(0.0 if self._is_unsure else 0.01)', '0.0')]),
    ('head start after a refusal too', [('(0.0 if self._is_unsure else 0.01)', '0.01')]),
    ('judge: rounded times make two windows one', [('>= known.end - 0.005 or', '>= known.end or')]),
    ('parse: a full bucket has used nothing', [('max(used, 1)) if', 'used) if')]),
    (
        'steps: requests on their way forgotten',
        [('self.remaining = self.limit - max(steps, 0) - self.outgoing', 'self.remaining = self.limit - max(steps, 0)')],
    ),
    (
        'steps: rounded down',
        [
            (
                'steps = math.ceil((self.expires - self._loop.time() - 0.01) / self._step)',
                'steps = math.floor((self.expires - self._loop.time() - 0.01) / self._step)',
            )
        ],
    ),
    (
        'steps: timer waits for all',
        [('            delay -= max(math.ceil((delay - 0.01) / self._step) - 1, 0) * self._step\n', '            pass\n')],
    ),
    (
        'steps: timer ends the window',
        [
            (
                '        if self.time_left_until_end() <= 0:\n            self.reset()',
                '        if True:\n            self.reset()',
            )
        ],
    ),
    (
        'steps: timer does not count',
        [
            (
                '            self._count_steps()\n            self._start_window()\n            self._wake()\n',
                '            self._start_window()\n            self._wake()\n',
            )
        ],
    ),
    (
        'steps: timer wakes nobody',
        [
            (
                '            self._count_steps()\n            self._start_window()\n            self._wake()\n',
                '            self._count_steps()\n            self._start_window()\n',
            )
        ],
    ),
    (
        'steps: timer runs only once',
        [
            (
                '            self._count_steps()\n            self._start_window()\n            self._wake()\n',
                '            self._count_steps()\n            self._wake()\n',
            )
        ],
    ),
    (
        'learn: every end that moves is a step',
        [('if 0.01 < shortest <= min(known.longest_step, window.longest_step, moved) + 0.005:', 'if moved > 0.01:')],
    ),
    (
        'learn: ends need not move by a step',
        [('min(known.longest_step, window.longest_step, moved)', 'min(known.longest_step, window.longest_step)')],
    ),
    ('learn: longest step not checked', [('min(known.longest_step, window.longest_step, moved)', 'moved')]),
    ('learn: no tolerance', [('window.longest_step, moved) + 0.005:', 'window.longest_step, moved):')]),
    ('learn: nothing', [('            self._step = shortest\n            return True\n', '            return True\n')]),
    (
        'learn: steps make a window unsure',
        [('            self._step = shortest\n            return True\n', '            self._step = shortest\n')],
    ),
    (
        'learn: steps stay for good',
        [('            self._step = 0.0\n        return False\n', '            pass\n        return False\n')],
    ),
    ('update: earlier end counts', [('            end = late.end\n', '            end = early.end\n')]),
    (
        'refuse: nothing learned from the body',
        [('        self._step = (reset_after - retry_after) / (self.limit - 1) if has_steps else 0.0\n', '')],
    ),
    ('refuse: any difference is a step', [('(self.limit - 1) if has_steps else 0.0', '(self.limit - 1)')]),
    (
        'refused: goes before its own time is over',
        [('                                if early > 0:\n', '                                if False:\n')],
    ),
    (
        'time_left: until all are free',
        [('            delay -= max(self.limit - self.outgoing - 1, 0) * self._step\n', '            pass\n')],
    ),
    (
        'time_left: requests on their way forgotten',
        [('max(self.limit - self.outgoing - 1, 0) * self._step', '(self.limit - 1) * self._step')],
    ),
    (
        'release: steps not counted',
        [
            (
                '        if self._has_steps:\n            self._count_steps()\n            self._wake()\n        elif is_unused',
                '        if is_unused',
            )
        ],
    ),
    (
        'release: steps wake nobody',
        [
            (
                '        if self._has_steps:\n            self._count_steps()\n            self._wake()\n',
                '        if self._has_steps:\n            self._count_steps()\n',
            )
        ],
    ),
    (
        '429: waits for all requests',
        [('max(retry_after, reset_after) if is_global else retry_after', 'max(retry_after, reset_after)')],
    ),
    (
        '429: another bucket replaces the usual one',
        [('if discord_hash is not None and not is_other:', 'if discord_hash is not None:')],
    ),
    ('429: another bucket empties the usual one', [(" == '0' and not is_other", " == '0'")]),
    (
        '429: another bucket is the first one',
        [('self._bucket_hashes.get(route_key, discord_hash)', 'self._bucket_hashes.get(route_key)')],
    ),
    (
        '429: known bucket of another route is ignored',
        [("                            and f'{discord_hash}:{route.major_parameters}' not in self._buckets\n", '')],
    ),
    (
        '429: a new hash in a success is ignored',
        [
            (
                '                            response.status == 429\n                            and discord_hash is not None\n',
                '                            discord_hash is not None\n',
            )
        ],
    ),
    (
        'restart: old limiters stay',
        [
            (
                '            self._buckets = {}\n            self._global_until = 0.0\n',
                '            self._global_until = 0.0\n',
            )
        ],
    ),
    (
        'restart: old global limit stays',
        [('            self._buckets = {}\n            self._global_until = 0.0\n', '            self._buckets = {}\n')],
    ),
    ('restart: each login forgets the limits', [('        if self._ratelimit_loop is not loop:\n', '        if True:\n')]),
    ('restart: loop not remembered', [('            self._ratelimit_loop = loop\n', '')]),
    (
        'refused: sleeps beside the limiter',
        [
            (
                '                                await token.acquire_again(retry_after, has_steps=has_steps)\n',
                '                                pass\n',
            ),
            ('if not is_refused or retry_after > window + 0.01:', 'if True:'),
        ],
    ),
    (
        'steps: never used',
        [('        return self._step > 0 and self.expires is not None and not self._is_unsure\n', '        return False\n')],
    ),
    (
        'steps: used although others are there',
        [(' and self.expires is not None and not self._is_unsure\n', ' and self.expires is not None\n')],
    ),
    (
        'steps: used without a window',
        [
            (
                '        return self._step > 0 and self.expires is not None and not self._is_unsure\n',
                '        return self._step > 0 and not self._is_unsure\n',
            )
        ],
    ),
    (
        'retry: refused request waits for all',
        [('if has_steps and refusals == 0 and not ratelimit._is_retrying:', 'if False:')],
    ),
    ('retry: also after a second refusal', [('if has_steps and refusals == 0 and not', 'if has_steps and not')]),
    ('retry: several at once', [(' and refusals == 0 and not ratelimit._is_retrying:', ' and refusals == 0:')]),
    ('retry: also in a window', [('if has_steps and refusals == 0', 'if refusals == 0')]),
    ('retry: never again', [('                ratelimit._is_retrying = False\n', '                pass\n')]),
    (
        'retry: never again after a cancellation',
        [
            (
                '            ratelimit._is_retrying = True\n            try:\n                await asyncio.sleep(retry_after)\n            finally:\n                ratelimit._is_retrying = False\n',
                '            ratelimit._is_retrying = True\n            await asyncio.sleep(retry_after)\n            ratelimit._is_retrying = False\n',
            )
        ],
    ),
    (
        'retry: asks for a token',
        [
            (
                '                ratelimit._is_retrying = False\n            self._take()\n',
                '                ratelimit._is_retrying = False\n            await self.acquire()\n',
            )
        ],
    ),
    (
        'take: the others wait for too long',
        [
            (
                '        if self.ratelimit._has_steps:\n            # Now the others have to wait for one more step, and that can be too long\n            self.ratelimit._wake()\n',
                '',
            )
        ],
    ),
    (
        'take: only a refused request tells the others',
        [
            (
                '        if self.ratelimit._has_steps:\n            # Now the others have to wait for one more step, and that can be too long\n            self.ratelimit._wake()\n',
                '',
            ),
            (
                '                ratelimit._is_retrying = False\n            self._take()\n',
                '                ratelimit._is_retrying = False\n            self._take()\n            self.ratelimit._wake()\n',
            ),
        ],
    ),
    (
        'take: a refused request does not tell the others',
        [
            (
                '        if self.ratelimit._has_steps:\n            # Now the others have to wait for one more step, and that can be too long\n            self.ratelimit._wake()\n',
                '',
            ),
            (
                '                raise\n        self._take()\n',
                '                raise\n        self._take()\n        self.ratelimit._wake()\n',
            ),
        ],
    ),
    ('refuse: one request is all requests', [('        if self.limit == 1:\n            return False\n', '')]),
    ('refuse: a step is never shorter than 0.3 s', [('max(reset_after / self.limit, 0.3)', 'reset_after / self.limit')]),
    ('refuse: 0.3 s until the end prove a step', [('0.3), reset_after - 0.01) + 0.005', '0.3), reset_after) + 0.005')]),
    (
        'refuse: 0.3 s prove a step',
        [
            (
                'min(max(reset_after / self.limit, 0.3), reset_after - 0.01) + 0.005',
                'max(reset_after / self.limit, 0.3) + 0.005',
            )
        ],
    ),
    ('refuse: no tolerance', [('reset_after - 0.01) + 0.005\n', 'reset_after - 0.01)\n')]),
    (
        'update: steps that are too short stay',
        [
            (
                "        if meaning != 'same' and window is not None and window.shortest_step > self._step + 0.005:\n",
                '        if False:\n',
            )
        ],
    ),
    (
        'update: steps not counted',
        [('        self._count_steps()\n        self._start_window()\n', '        self._start_window()\n')],
    ),
    ('left: last number counts', [('self._left = min(self._left, left)', 'self._left = left')]),
    (
        'is_inactive: time of the last request is not stored',
        [('        self.ratelimit._last_request = self.ratelimit._loop.time()\n', '')],
    ),
    ('parse: times that are no numbers', [('except (KeyError, ValueError):', 'except KeyError:')]),
    ('release: a late 5xx counts as used', [('is_late or response.status == 429', 'response.status == 429')]),
    ('release: a 5xx never counts as used', [('is_late or response.status == 429', 'is_late or response.status >= 429')]),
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
    for n, (name, pieces) in enumerate(M):
        if n % shards != shard:
            continue
        text = original
        for piece, other in pieces:
            if original.count(piece) != 1:
                print('BAD STRING', name, original.count(piece), flush=True)
                break
            text = text.replace(piece, other)
        else:
            run(name, text)
finally:
    open(path, 'w', encoding='utf-8', newline='').write(original)
