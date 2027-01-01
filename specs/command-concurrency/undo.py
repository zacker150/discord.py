"""Take a fix out of the library again, to see whether a check notices.

`UNDO` has the 13 fixes, some of their parts, wrong versions of fixes, and other mistakes. Each entry is text to replace
in discord/.
`undone(name)` gives a copy of the library without that fix. All other fixes stay in, so this is not an older version.
walk.py undo runs the conformance walk with each of them.
"""

from __future__ import annotations

import contextlib
import pathlib
import shutil
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
CHECKS = 'app_commands/checks.py'
LIMITERS = 'ext/commands/cooldowns.py'
CORE = 'ext/commands/core.py'
COG = 'ext/commands/cog.py'
HYBRID = 'ext/commands/hybrid.py'

HAND_OFF_ACQUIRE = """        if self.value > 0:
            self.value -= 1
            return True

        future = self.loop.create_future()
        self._waiters.append(future)
        try:
            await future
        except:
            # Cancelling a task has already cancelled the future, unless release was faster
            future.cancel()
            if not future.cancelled():
                # release gave us the slot, so pass it on
                self.release()
            elif future in self._waiters:
                self._waiters.remove(future)
            raise
        return True

    def release(self) -> None:
        while self._waiters:
            future = self._waiters.popleft()
            if not future.done():
                # The slot now belongs to this waiter, so the value stays the same
                future.set_result(None)
                return
        self.value += 1
"""
# A woken waiter competes for the slot, as at 6a4a72e4. Cancelled waiters still clean up, which is another fix.
COMPETE_ACQUIRE = """        while self.value <= 0:
            future = self.loop.create_future()
            self._waiters.append(future)
            try:
                await future
            except:
                future.cancel()
                if self.value > 0 and not future.cancelled():
                    self.wake_up()
                elif future in self._waiters:
                    self._waiters.remove(future)
                raise
        self.value -= 1
        return True

    def wake_up(self) -> None:
        while self._waiters:
            future = self._waiters.popleft()
            if not future.done():
                future.set_result(None)
                return

    def release(self) -> None:
        self.value += 1
        self.wake_up()
"""
FORGET = 'if sem.value >= self.number and self._mapping.get(key) is sem:'
INVOKE = """        async with _Invocation(self, ctx) as invocation:
            await self.prepare(ctx)
"""
OLD_INVOKE = """        if True:
            invocation = None
            await self.prepare(ctx)
"""
INVOKE_GROUP = """        async with _Invocation(self, ctx) as invocation:
            if early_invoke:
                await self.prepare(ctx)
"""
OLD_INVOKE_GROUP = """        if True:
            invocation = None
            if early_invoke:
                await self.prepare(ctx)
"""
SLOTS = "    __slots__ = ('command', 'ctx', 'message', 'slot', 'acquiring', 'releasing', '_previous')"
SLOT = '        self.slot: Optional[_Slot] = None\n'
OF_OTHERS = 'anyones = own is None and not limited'
USABLE = 'return own is None and (ctx is None or slot.invocation.ctx is ctx)  # type: ignore'
KEPT = """        if 'cooldown' not in kwargs or hasattr(self.callback, '__commands_cooldown__'):
            self._buckets = buckets
        if 'max_concurrency' not in kwargs or hasattr(self.callback, '__commands_max_concurrency__'):
            self._max_concurrency = max_concurrency
"""
SHARED_CORE = [
    (CORE, '        other._buckets = _copy_limiter(self._buckets)\n',
     '        if self._buckets.valid and not other._buckets.valid:\n            other._buckets = self._buckets.copy()\n'),
    (CORE, '        other._max_concurrency = self._max_concurrency and _copy_limiter(self._max_concurrency)\n',
     '        if self._max_concurrency and self._max_concurrency != other._max_concurrency:\n'
     '            other._max_concurrency = self._max_concurrency.copy()\n'),
]  # fmt: skip
SHARED_CHECKS = [(CHECKS, 'if cooldowns is not None:', 'if False and cooldowns is not None:')]
AFTER_KEY = '        k = await maybe_coroutine(key, interaction)\n        bucket = get_live_bucket()\n'
AFTER_FACTORY = (
    '            bucket = get_live_bucket()\n            if bucket is None:\n                bucket = mapping[k] = created\n'
)
IS_ON_COOLDOWN = 'bucket = self._buckets._look_at_bucket(ctx, current)\n        if bucket is None:\n            return False'
RETRY_AFTER = (
    'bucket = self._buckets._look_at_bucket(ctx, current)\n            if bucket is None:\n                return 0.0'
)
QUERIES = [
    (CORE, IS_ON_COOLDOWN, IS_ON_COOLDOWN.replace('_look_at_bucket(ctx, current)', 'get_bucket(ctx)')),
    (CORE, 'self._buckets.get_bucket(ctx, self._get_cooldown_time(ctx))', 'self._buckets.get_bucket(ctx)'),
    (CORE, RETRY_AFTER, RETRY_AFTER.replace('_look_at_bucket(ctx, current)', 'get_bucket(ctx)')),
]  # fmt: skip
WINDOW = [(CHECKS, 'if current >= self._window + self.per:', 'if current > self._window + self.per:')]
REPLACED = '(current or time.time()) >= bucket._window + bucket.per'
CLEANUP = [(LIMITERS, REPLACED, REPLACED.replace('>=', '>'))]
APP_CLEANUP = [(CHECKS, 'current >= bucket._window + bucket.per', 'current > bucket._window + bucket.per')]
# A bucket is used until `per` after its last use
THROWN_AWAY = 'if current > max(v._last, v._window) + v.per]'
FROM_LAST = [
    (LIMITERS, THROWN_AWAY, 'if current >= v._last + v.per]'),
    (LIMITERS, REPLACED, '(current or time.time()) >= bucket._last + bucket.per'),
    (CHECKS, THROWN_AWAY, 'if current >= v._last + v.per]'),
    (CHECKS, 'current >= bucket._window + bucket.per', 'current >= bucket._last + bucket.per'),
]
ZERO = [(CORE, 'if retry_after is not None:', 'if retry_after:')]
ACQUIRED = '            invocation.slot, invocation.acquiring = slot, False  # type: ignore\n'
NOT_FROM_QUEUE = [
    (LIMITERS, '            elif future in self._waiters:\n                self._waiters.remove(future)\n', '')
]
NOT_FROM_MAPPING = [(LIMITERS, '        except:\n            self._forget_unused(key, sem)\n            raise', '        except:\n            raise')]  # fmt: skip

# What _invoke_with_namespace did: prepare gives a slot back if it fails, and in the end one is given back anyway
UNOWNED = """class _Unowned:
    def __init__(self, command, ctx):
        self.command, self.ctx = command, ctx
        self.ended = False

    async def __aenter__(self):
        return self

    async def prepare(self):
        await self.command.prepare(self.ctx)

    async def __aexit__(self, *args):
        await self.end()

    async def end(self):
        if self.ended:
            return
        self.ended = True
        limiter = self.command._max_concurrency
        if limiter is not None and limiter._slots.get(id(self.ctx.message)):
            await limiter.release(self.ctx.message)
        elif limiter is not None:
            key = limiter.get_key(self.ctx)
            sem = limiter._mapping.get(key)
            if sem is not None:
                sem.release()
                limiter._forget_unused(key, sem)


"""

# A slash command only runs its after hooks if the callback returns, and has its slot until the error handler is done
AFTER_HOOK = [
    (HYBRID, """                except:
                    ctx.command_failed = True
                    raise
                finally:
                    # The same order as in hooked_wrapped_callback. The error handler comes after this
                    await invocation.end()
                    interaction.command_failed = ctx.command_failed
                    await command.call_after_hooks(ctx)
""", """                finally:
                    interaction.command_failed = ctx.command_failed
"""),
    (HYBRID, """        if not ctx.command_failed:
            bot.dispatch('command_completion', ctx)

        interaction""", """        if not ctx.command_failed:
            await command.call_after_hooks(ctx)
            bot.dispatch('command_completion', ctx)

        interaction"""),
]  # fmt: skip

# name: what to replace, as (file, old, new)
UNDO = {
    # The fixes, in the order of the pull requests
    '01 deleted-while-woken-and-waiter-starves': [
        (LIMITERS, HAND_OFF_ACQUIRE, COMPETE_ACQUIRE),
        (LIMITERS, FORGET, FORGET[:-1] + ' and not sem._waiters:'),
    ],
    '02 extra-release': [
        (HYBRID, 'class HybridAppCommand(', UNOWNED + 'class HybridAppCommand('),
        (HYBRID, 'async with _Invocation(command, ctx) as invocation:', 'async with _Unowned(command, ctx) as invocation:'),
    ],
    '03 override-leaks': [(CORE, INVOKE, OLD_INVOKE), (CORE, INVOKE_GROUP, OLD_INVOKE_GROUP)],
    '04 key-recomputed': [
        (LIMITERS, '        slot.semaphore.release()\n        self._forget_unused(slot.key, slot.semaphore)\n',
         '        key = self.get_key(slot.message)\n        sem = self._mapping.get(key)\n        if sem is not None:\n'
         '            sem.release()\n            self._forget_unused(key, sem)\n')],
    '05 update-drops-limiter': [(CORE, KEPT, '')],
    '06 shared-limiter': [*SHARED_CORE, *SHARED_CHECKS],
    '07 last-goes-back-and-kept-alive': FROM_LAST,
    '08 query-clock': QUERIES,
    '09 expiry-boundary': [*WINDOW, *CLEANUP, *APP_CLEANUP, *ZERO],
    '10 stale-bucket': [(CHECKS, AFTER_KEY, AFTER_KEY.replace('get_live_bucket()', 'mapping.get(k)'))],
    '11 factory-race': [(CHECKS, AFTER_FACTORY, '            bucket = mapping[k] = created\n')],
    '12 cancelled-waiter-leaks': [*NOT_FROM_QUEUE, *NOT_FROM_MAPPING],
    '13 after-hook-skipped': AFTER_HOOK,
    # Parts of them
    '01 only waiter-starves': [
        (LIMITERS, HAND_OFF_ACQUIRE, COMPETE_ACQUIRE),
        (LIMITERS, FORGET, FORGET[:-1] + ' and not sem.users:'),
        (LIMITERS, "__slots__ = ('value', 'loop', 'slots', '_waiters')", "__slots__ = ('value', 'loop', 'slots', '_waiters', 'users')"),
        (LIMITERS, '        self.value: int = number\n', '        self.value: int = number\n        self.users = 0\n'),
        (LIMITERS, '            acquired = await sem.acquire(wait=self.wait)\n        except:\n',
         '            sem.users += 1\n            try:\n                acquired = await sem.acquire(wait=self.wait)\n'
         '            finally:\n                sem.users -= 1\n        except:\n'),
    ],
    '03 only for commands': [(CORE, INVOKE, OLD_INVOKE)],
    '03 only for groups': [(CORE, INVOKE_GROUP, OLD_INVOKE_GROUP)],
    '03 only for an override that acquires itself': [
        (LIMITERS, 'invocation.needs_slot(self, message)\n', 'invocation.needs_slot(self, message) and invocation.acquiring\n')],
    '03 only a release without a slot': [
        (LIMITERS, USABLE, 'return True'), (LIMITERS, OF_OTHERS, 'anyones = True'),
        (LIMITERS, 'if slot is own or not slot.automatic and (anyones or mine(slot))', 'if anyones')],
    '03 only a release without a slot, if the other one was acquired by hand': [(LIMITERS, OF_OTHERS, 'anyones = own is None')],
    '03 only a release with another Context of the same message': [
        (LIMITERS, USABLE, 'return own is None')],
    '03 only a release with another object for the message': [
        (LIMITERS, 'slots = [slot for slot in same_key if slot.message == source]', 'slots = []')],
    '03 only a release without a slot, if the key is gone': [
        (LIMITERS, '                if own is None and limited:\n                    return None\n                raise\n', '                raise\n')],
    '03 only own-release': [(LIMITERS, '            slot.invocation.slot = None  # type: ignore\n', '            pass\n')],
    '03 only slots that come after the end': [
        (LIMITERS, 'if own and invocation.ctx is None and not invocation.acquiring:', 'if False:')],
    '03 only acquire after the end': [
        (CORE, '        if self.ctx is None:\n            # It ended meanwhile\n            await self.release(ctx)\n', '')],
    '03 only commands that Python collects': [(CORE, 'if _invocation.get() is self:', 'if True:')],
    '06 only ext.commands': SHARED_CORE,
    '06 only app_commands': SHARED_CHECKS,
    '07 only kept-alive': [*FROM_LAST, (CHECKS, 'self._last = current', 'self._last = max(self._last, current)')],
    '07 only a window that is over is thrown away, also without a new one': [
        (LIMITERS, '            self._cache.pop(key, None)\n', '')],
    '08 only is_on_cooldown': QUERIES[:1],
    '08 only reset_cooldown': QUERIES[1:2],
    '08 only get_cooldown_retry_after': QUERIES[2:],
    '08 only that is_on_cooldown changes nothing': [(CORE, IS_ON_COOLDOWN, IS_ON_COOLDOWN.replace('_look_at_bucket', 'get_bucket'))],
    '08 only that get_cooldown_retry_after changes nothing': [(CORE, RETRY_AFTER, RETRY_AFTER.replace('_look_at_bucket', 'get_bucket'))],
    '09 only the window': WINDOW,
    '09 only the cleanup of ext.commands': CLEANUP,
    '09 only the cleanup of app_commands': APP_CLEANUP,
    '12 only the queue': NOT_FROM_QUEUE,
    '12 only the mapping': NOT_FROM_MAPPING,
    # Fixes that the README calls wrong
    'wrong: a pending waiter that is cancelled releases': [
        (LIMITERS, '            future.cancel()\n            if not future.cancelled():', '            if not future.cancel():')
    ],
    'wrong: the slot is in the context': [
        (CORE, SLOTS,
         "    slot = property(lambda self: getattr(self.where, '_slot', None), lambda self, slot: setattr(self.where, '_slot', slot))\n"
         + SLOTS.replace("'slot'", "'where'")),
        (CORE, SLOT, '        self.where = ctx\n'),
    ],
    'wrong: the context has a stack of slots': [
        (CORE, SLOTS, SLOTS[:-1] + ", 'where')"),
        (CORE, SLOT, SLOT + '        self.where = ctx\n'),
        (LIMITERS, ACQUIRED, ACQUIRED + "            invocation.where._stack = [*getattr(invocation.where, '_stack', ()), slot]\n"),
        (CORE, '        if self.slot is not None:\n            self.releasing = message\n',
         '        if self.slot is not None:\n            *self.where._stack, self.slot = self.where._stack\n            self.releasing = message\n'),
    ],
    'wrong: any entry is kept after the factory': [
        (CHECKS, AFTER_FACTORY, '            bucket = mapping.setdefault(k, created)\n')
    ],
    # Other mistakes. The first ones are only about what a user is told
    'mistake: MaxConcurrencyReached has another number': [
        (LIMITERS, 'raise MaxConcurrencyReached(self.number, self.per)', 'raise MaxConcurrencyReached(self.number + 1, self.per)')],
    'mistake: MaxConcurrencyReached has another type': [
        (LIMITERS, 'raise MaxConcurrencyReached(self.number, self.per)', 'raise MaxConcurrencyReached(self.number, BucketType.guild)')],
    'mistake: CommandOnCooldown has another type': [
        (CORE, 'raise CommandOnCooldown(bucket, retry_after, self._buckets.type)', 'raise CommandOnCooldown(bucket, retry_after, BucketType.guild)')],
    'mistake: CommandOnCooldown of app_commands has another retry_after': [
        (CHECKS, 'raise CommandOnCooldown(bucket, retry_after)', 'raise CommandOnCooldown(bucket, retry_after + 1)')],
    'mistake: retry_after is never more than the cooldown': [
        (CHECKS, '        if self._tokens < 0:\n            return self.per - (current - self._window)',
         '        if self._tokens < 0:\n            return min(self.per, self.per - (current - self._window))')],
    'mistake: is_on_cooldown returns a number': [
        (CORE, 'return bucket.get_tokens(current) == 0', 'return int(bucket.get_tokens(current) == 0)')],
    'mistake: get_cooldown_retry_after returns 0 instead of 0.0': [
        (CORE, 'return bucket.get_retry_after(current)', 'return bucket.get_retry_after(current) or 0')],
    'mistake: acquire returns False': [(LIMITERS, ACQUIRED, ACQUIRED + '            return False\n')],
    'mistake: the newest waiter is next': [(LIMITERS, 'future = self._waiters.popleft()', 'future = self._waiters.pop()')],
    'mistake: a category has a key of its own': [
        (LIMITERS, 'return self.per.get_key(message)', 'return 20 if self.per is BucketType.category else self.per.get_key(message)')],
    'mistake: a cancelled waiter keeps the slot if others wait': [
        (LIMITERS, 'if not future.cancelled():', 'if not future.cancelled() and not self._waiters:')],
    'mistake: a cancelled waiter keeps the slot if nobody waits': [
        (LIMITERS, '                self.release()\n            elif', '                if self._waiters:\n                    self.release()\n            elif')],
    'mistake: a refused invocation removes the entry': [
        (LIMITERS, '        if not acquired:\n', '        if not acquired:\n            self._mapping.pop(key, None)\n')],
    'mistake: the slot is released after the after hooks': [
        (HYBRID, 'comes after this\n                    await invocation.end()\n', 'comes after this\n')],
    'mistake: no after hooks for a slash command that fails': [
        (HYBRID, '                    await command.call_after_hooks(ctx)\n',
         '                    if not ctx.command_failed:\n                        await command.call_after_hooks(ctx)\n')],
    'mistake: a failed override keeps the slot until the error handler is done': [
        (CORE, 'can start something else with the same Context\n            await self.end()\n', 'can start something else with the same Context\n')],
    'mistake: edited messages count from when they were sent': [
        (CORE, 'dt = ctx.message.edited_at or ctx.message.created_at', 'dt = ctx.message.created_at')],
    'mistake: app_commands never removes old buckets': [
        (CHECKS, '        for k in dead_keys:\n            del mapping[k]', '        for k in ():\n            del mapping[k]')],
    'mistake: reset_cooldown resets everybody': [
        (CORE, '                bucket.reset()\n', '                for other in self._buckets._cache.values():\n                    other.reset()\n')],
    'mistake: each use begins the window again': [(CHECKS, 'if self._tokens == self.rate:', 'if self._tokens > 0:')],
    'mistake: None from the factory uses the cooldown that has begun since': [
        (CHECKS, '            if created is None:\n                return None\n            bucket = get_live_bucket()',
         '            bucket = get_live_bucket()\n            if created is None:\n                return bucket\n')],
    'mistake: Command.update resets the cooldowns': [
        (CORE, '            self._buckets = buckets\n', '            self._buckets = buckets\n            self._buckets._cache.clear()\n')],
}  # fmt: skip


@contextlib.contextmanager
def undone(name):
    """A folder with a copy of discord/ in which something is undone. None changes nothing."""
    with tempfile.TemporaryDirectory(prefix='undone-') as folder:
        copy = pathlib.Path(folder)
        shutil.copytree(ROOT / 'discord', copy / 'discord', ignore=shutil.ignore_patterns('__pycache__', 'bin'))
        for file, old, new in UNDO[name] if name else ():
            path = copy / 'discord' / file
            text = path.read_text(encoding='utf-8')
            assert text.count(old) == 1, (name, file, old, text.count(old))
            path.write_text(text.replace(old, new), encoding='utf-8')
        yield copy
