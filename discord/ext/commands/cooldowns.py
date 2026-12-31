"""
The MIT License (MIT)

Copyright (c) 2015-present Rapptz

Permission is hereby granted, free of charge, to any person obtaining a
copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS
OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations


from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple, Union, Generic, TypeVar, TYPE_CHECKING
from discord.enums import Enum
from discord.abc import PrivateChannel
from discord.errors import ClientException
from discord.utils import MISSING
import copy
import time
import asyncio
import contextlib
import contextvars
from collections import deque

from .errors import MaxConcurrencyReached
from .context import Context
from discord.app_commands import Cooldown as Cooldown

if TYPE_CHECKING:
    from typing_extensions import Self

    from ...message import Message
    from .core import _Invocation

__all__ = (
    'BucketType',
    'Cooldown',
    'CooldownMapping',
    'DynamicCooldownMapping',
    'MaxConcurrency',
)

T_contra = TypeVar('T_contra', contravariant=True)

# The invocation that runs in this task. Not kept in the Context, since hooks, callbacks and overrides
# of prepare can invoke other commands with the same one. Tasks that are started meanwhile inherit it,
# and can outlive it. None during the checks.
_invocation: contextvars.ContextVar[Optional[_Invocation]] = contextvars.ContextVar(
    'discord_ext_commands_invocation', default=None
)


@contextlib.contextmanager
def _run_as(invocation: Optional[_Invocation]) -> Iterator[None]:
    token = _invocation.set(invocation)
    try:
        yield
    finally:
        try:
            _invocation.reset(token)
        except ValueError:
            # Python collected a task that nobody referred to. This runs in the context of something else
            pass


class BucketType(Enum):
    default = 0
    user = 1
    guild = 2
    channel = 3
    member = 4
    category = 5
    role = 6

    def get_key(self, msg: Union[Message, Context[Any]]) -> Any:
        if self is BucketType.user:
            return msg.author.id
        elif self is BucketType.guild:
            return (msg.guild or msg.author).id
        elif self is BucketType.channel:
            return msg.channel.id
        elif self is BucketType.member:
            return ((msg.guild and msg.guild.id), msg.author.id)
        elif self is BucketType.category:
            return (getattr(msg.channel, 'category', None) or msg.channel).id
        elif self is BucketType.role:
            # we return the channel id of a private-channel as there are only roles in guilds
            # and that yields the same result as for a guild with only the @everyone role
            # NOTE: PrivateChannel doesn't actually have an id attribute but we assume we are
            # receiving a DMChannel or GroupChannel which inherit from PrivateChannel and do
            return (msg.channel if isinstance(msg.channel, PrivateChannel) else msg.author.top_role).id  # type: ignore

    def __call__(self, msg: Union[Message, Context[Any]]) -> Any:
        return self.get_key(msg)


class CooldownMapping(Generic[T_contra]):
    def __init__(
        self,
        original: Optional[Cooldown],
        type: Callable[[T_contra], Any],
    ) -> None:
        if not callable(type):
            raise TypeError('Cooldown type must be a BucketType or callable')

        self._cache: Dict[Any, Cooldown] = {}
        self._cooldown: Optional[Cooldown] = original
        self._type: Callable[[T_contra], Any] = type

    def copy(self) -> Self:
        # Not with the constructor, since subclasses can have attributes and arguments of their own
        ret = copy.copy(self)
        ret._cooldown = copy.copy(self._cooldown)
        ret._cache = {k: copy.copy(v) for k, v in self._cache.items()}
        return ret

    @property
    def valid(self) -> bool:
        return self._cooldown is not None

    @property
    def type(self) -> Callable[[T_contra], Any]:
        return self._type

    @classmethod
    def from_cooldown(cls, rate: float, per: float, type: Callable[[T_contra], Any]) -> Self:
        return cls(Cooldown(rate, per), type)

    def _bucket_key(self, msg: T_contra) -> Any:
        return self._type(msg)

    def _verify_cache_integrity(self, current: Optional[float] = None) -> None:
        # we want to delete all cache objects that haven't been used
        # in a cooldown window. e.g. if we have a  command that has a
        # cooldown of 60s and it has not been used in 60s then that key should be deleted
        current = current or time.time()
        # Later than necessary, since a message that was sent earlier can still come
        dead_keys = [k for k, v in self._cache.items() if current > max(v._last, v._window) + v.per]
        for k in dead_keys:
            del self._cache[k]

    def create_bucket(self, message: T_contra) -> Cooldown:
        return self._cooldown.copy()  # type: ignore

    def get_bucket(self, message: T_contra, current: Optional[float] = None) -> Optional[Cooldown]:
        if self._type is BucketType.default:
            return self._cooldown

        self._verify_cache_integrity(current)
        key = self._bucket_key(message)
        bucket = self._cache.get(key)
        if bucket is None or (current or time.time()) >= bucket._window + bucket.per:
            # Command.reset_cooldown needs that if there is no new one
            self._cache.pop(key, None)
            bucket = self.create_bucket(message)
            if bucket is not None:
                self._cache[key] = bucket

        return bucket

    def _look_at_bucket(self, message: T_contra, current: float) -> Optional[Cooldown]:
        # With another cache, since get_bucket deletes and replaces buckets that are over
        ret = copy.copy(self)
        ret._cache = self._cache.copy()
        return ret.get_bucket(message, current)

    def update_rate_limit(self, message: T_contra, current: Optional[float] = None, tokens: int = 1) -> Optional[float]:
        bucket = self.get_bucket(message, current)
        if bucket is None:
            return None
        return bucket.update_rate_limit(current, tokens=tokens)


class DynamicCooldownMapping(CooldownMapping[T_contra]):
    def __init__(
        self,
        factory: Callable[[T_contra], Optional[Cooldown]],
        type: Callable[[T_contra], Any],
    ) -> None:
        super().__init__(None, type)
        self._factory: Callable[[T_contra], Optional[Cooldown]] = factory

    @property
    def valid(self) -> bool:
        return True

    def create_bucket(self, message: T_contra) -> Optional[Cooldown]:
        return self._factory(message)


class _Semaphore:
    """This class is a version of a semaphore.

    If you're wondering why asyncio.Semaphore isn't being used,
    it's because it doesn't expose the internal value. This internal
    value is necessary because I need to support both `wait=True` and
    `wait=False`.

    An asyncio.Queue could have been used to do this as well -- but it is
    not as inefficient since internally that uses two queues and is a bit
    overkill for what is basically a counter.
    """

    __slots__ = ('value', 'loop', 'slots', '_waiters')

    def __init__(self, number: int) -> None:
        self.value: int = number
        self.loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        # An ordered set, since a list would be slow with many of them
        self.slots: Dict[_Slot, None] = {}
        self._waiters: Deque[asyncio.Future] = deque()

    def __repr__(self) -> str:
        return f'<_Semaphore value={self.value} waiters={len(self._waiters)}>'

    def locked(self) -> bool:
        return self.value == 0

    async def acquire(self, *, wait: bool = False) -> bool:
        if not wait and self.value <= 0:
            # signal that we're not acquiring
            return False

        if self.value > 0:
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


class _Slot:
    """One slot of a MaxConcurrency, from acquire to release."""

    __slots__ = ('limiter', 'message', 'key', 'semaphore', 'invocation', 'ctx')

    def __init__(self, limiter: MaxConcurrency, message: Any, key: Any, semaphore: Any, invocation: Any) -> None:
        self.limiter: MaxConcurrency = limiter
        # MISSING if a subclass took it without this class or for something else. Then release has to find it
        self.message: Any = message
        # The key can change until release, for example if the member gets another top role
        self.key: Any = key
        self.semaphore: _Semaphore = semaphore
        # The one during which it was acquired
        self.invocation: Optional[_Invocation] = invocation
        # The one whose Command.prepare called acquire, if a subclass acquired this for something else then
        self.ctx: Optional[Context[Any]] = None

    @property
    def automatic(self) -> bool:
        """Whether the end of the invocation releases it. Otherwise whoever acquired it has to."""
        return self.invocation is not None and self.invocation.slot is self


class MaxConcurrency:
    """Limits how many invocations of a command run at once.

    If the ``acquire`` of a subclass does not call the one of this class, the subclass counts by itself
    and also needs its own ``release``. An override of :meth:`Command.prepare` that calls ``acquire`` directly
    has to call ``release`` too with such a subclass, or with one that gives this class another message.
    """

    __slots__ = ('number', 'per', 'wait', '_mapping', '_slots')

    def __init__(self, number: int, *, per: BucketType, wait: bool) -> None:
        self._mapping: Dict[Any, _Semaphore] = {}
        # The taken slots by the id of their message, since different messages can be equal
        self._slots: Dict[int, List[_Slot]] = {}
        self.per: BucketType = per
        self.number: int = number
        self.wait: bool = wait

        if number <= 0:
            raise ValueError("max_concurrency 'number' cannot be less than 1")

        if not isinstance(per, BucketType):
            raise TypeError(f"max_concurrency 'per' must be of type BucketType not {type(per)!r}")

    def copy(self) -> Self:
        """Returns a limiter without taken slots.

        Attributes of a subclass are shared with the original, not copied. If one of them counts
        uses, for example a semaphore, the subclass has to override this method and replace it.
        """
        # See CooldownMapping.copy
        ret = copy.copy(self)
        ret._mapping = {}
        ret._slots = {}
        return ret

    def __repr__(self) -> str:
        return f'<MaxConcurrency per={self.per!r} number={self.number} wait={self.wait}>'

    def get_key(self, message: Union[Message, Context[Any]]) -> Any:
        return self.per.get_key(message)

    async def acquire(self, message: Union[Message, Context[Any]]) -> None:
        key = self.get_key(message)
        invocation = _invocation.get()
        # Before waiting, since Command.update can replace the limiter meanwhile
        own = invocation is not None and invocation.needs_slot(self, message)

        try:
            sem = self._mapping[key]
        except KeyError:
            self._mapping[key] = sem = _Semaphore(self.number)

        try:
            acquired = await sem.acquire(wait=self.wait)
        except:
            self._forget_unused(key, sem)
            raise
        if not acquired:
            raise MaxConcurrencyReached(self.number, self.per)

        slot = _Slot(self, message.message if isinstance(message, Context) else message, key, sem, invocation)
        self._slots.setdefault(id(slot.message), []).append(slot)
        sem.slots[slot] = None
        if own and invocation.ctx is None and not invocation.acquiring:  # type: ignore
            # It ended while a task that an override started waited here
            self._free(slot)
        elif own:
            invocation.slot, invocation.acquiring = slot, False  # type: ignore
        elif invocation is not None and invocation.acquiring:
            slot.ctx = invocation.ctx

    async def release(self, message: Union[Message, Context[Any]]) -> None:
        # Technically there's no reason for this function to be async
        # But it might be more useful in the future
        slot = self._find_slot(message)
        if slot is not None:
            self._free(slot)

    def _find_slot(self, message: Union[Message, Context[Any]]) -> Optional[_Slot]:
        invocation = _invocation.get()
        # The one that the invocation gives back now
        own = invocation.slot if invocation is not None and invocation.releasing is not None else None
        if own is not None and own.limiter is not self:
            own = None

        ctx, source = (message, message.message) if isinstance(message, Context) else (None, message)
        if own is not None and own.message is not MISSING:
            # Also if the Context has got another message meanwhile
            if message is invocation.releasing or own.message == source:  # type: ignore
                return own

        def usable(slot: _Slot) -> bool:
            # The automatic slot of an invocation belongs to its Context, and other invocations never give it back
            if not slot.automatic or slot is own:
                return True
            return own is None and (ctx is None or slot.invocation.ctx is ctx)  # type: ignore

        # An app command of a hybrid one wraps it
        command = None if ctx is None else getattr(ctx.command, 'wrapped', ctx.command)
        limited = getattr(command, '_max_concurrency', None) is self

        slots = [slot for slot in self._slots.get(id(source), []) if usable(slot)]
        if not slots:
            try:
                key = self.get_key(message)
            except ClientException:
                # For example the parent channel of a thread is gone. A slot of this use would have been found already
                if own is None and limited:
                    return None
                raise
            semaphore = self._mapping.get(key)
            same_key = [slot for slot in semaphore.slots if usable(slot)] if semaphore else []
            # For example a message that was fetched again
            slots = [slot for slot in same_key if slot.message == source]
        if not slots:
            # Another message with the same key can release a slot that was acquired by hand. But not one whose
            # command has this limiter: it was refused, or its slot was released already. An invocation whose slot
            # is unknown only finds those that were acquired during it, and a Context those that the acquire of its
            # Command.prepare took for something else
            anyones = own is None and not limited
            unknown = invocation is not None and invocation.slot is not None and invocation.slot.message is MISSING
            mine = lambda slot: (unknown and slot.invocation is invocation) or (ctx is not None and slot.ctx is ctx)
            slots = [slot for slot in same_key if slot is own or not slot.automatic and (anyones or mine(slot))]

        # Not the slots of other invocations with the same message, if there are any of this one. And its end releases
        # its automatic one, so those that were acquired by hand come first. Checks don't know their invocation
        order = lambda slot: (slot.invocation not in (None, invocation), slot.automatic)
        return min(reversed(slots), key=order, default=None)

    def _free(self, slot: _Slot) -> None:
        slots = self._slots[id(slot.message)]
        slots.remove(slot)
        if not slots:
            del self._slots[id(slot.message)]
        if slot.automatic:
            slot.invocation.slot = None  # type: ignore
        del slot.semaphore.slots[slot]
        slot.semaphore.release()
        self._forget_unused(slot.key, slot.semaphore)

    def _forget_unused(self, key: Any, sem: _Semaphore) -> None:
        if sem.value >= self.number and self._mapping.get(key) is sem:
            del self._mapping[key]


LimiterT = TypeVar('LimiterT', CooldownMapping[Any], MaxConcurrency)

# The originals and copies by the id of the original, while a group or the commands of a cog are copied
_copied_limiters: contextvars.ContextVar[Optional[Dict[int, Tuple[Any, Any]]]] = contextvars.ContextVar(
    'discord_ext_commands_copied_limiters', default=None
)


@contextlib.contextmanager
def _share_limiters() -> Iterator[None]:
    """Commands that were given the same limiter share it. Lets their copies share one copy of it."""
    copied = _copied_limiters.get()
    token = _copied_limiters.set({} if copied is None else copied)
    try:
        yield
    finally:
        _copied_limiters.reset(token)


def _copy_limiter(limiter: LimiterT) -> LimiterT:
    copied = _copied_limiters.get()
    if copied is None:
        return limiter.copy()
    if id(limiter) not in copied:
        copied[id(limiter)] = limiter, limiter.copy()
    return copied[id(limiter)][1]
