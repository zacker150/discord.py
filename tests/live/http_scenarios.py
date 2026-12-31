"""Rate limits, with small bursts on the program's own channels."""

from __future__ import annotations

import asyncio
import collections
import email.utils
import math
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

from discord.http import Route
from runner import Run, scenario


class Call:
    """One HTTP request and what the reply said about its rate limit."""

    def __init__(self, method: str, path: str) -> None:
        self.method = method
        self.path = path
        self.started = time.perf_counter()
        self.seconds = 0.0
        self.status = 0
        self.headers: Dict[str, str] = {}

    def number(self, name: str) -> Optional[float]:
        try:
            return float(self.headers[f'X-RateLimit-{name}'])
        except (KeyError, ValueError):
            return None

    @property
    def bucket(self) -> Optional[str]:
        return self.headers.get('X-RateLimit-Bucket')

    @property
    def answered(self) -> float:
        """The time on Discord's clock, worked out from the headers."""
        return (self.number('Reset') or 0.0) - (self.number('Reset-After') or 0.0)


class Calls:
    """Hears of every HTTP request of a bot, through aiohttp's own tracing."""

    NAMES = (
        *(f'X-RateLimit-{name}' for name in ('Limit', 'Remaining', 'Reset', 'Reset-After', 'Bucket', 'Scope', 'Global')),
        *('Date', 'Via', 'Retry-After'),
    )

    def __init__(self, run: Run) -> None:
        self._run = run
        self.done: List[Call] = []
        self.config = aiohttp.TraceConfig()
        self.config.on_request_start.append(self._start)
        self.config.on_request_end.append(self._end)

    async def _start(self, session: Any, context: Any, params: Any) -> None:
        context.call = Call(params.method, params.url.path)

    async def _end(self, session: Any, context: Any, params: Any) -> None:
        call, headers = context.call, params.response.headers
        if not str(params.url).startswith(Route.BASE):
            return  # a websocket
        call.status = params.response.status
        call.seconds = time.perf_counter() - call.started
        call.headers = {name: headers[name] for name in self.NAMES if name in headers}
        self.done.append(call)
        self._run.trace.write(
            'http', method=call.method, path=call.path, status=call.status, seconds=round(call.seconds, 3), **call.headers
        )


def _or(value: Optional[float], other: float) -> float:
    return other if value is None else value


def check_headers(run: Run, calls: List[Call]) -> None:
    """Compare the rate limit headers with what is known about them."""
    limited = [call for call in calls if call.number('Remaining') is not None]
    odd = [call for call in limited if not math.isfinite(_or(call.number('Reset-After'), math.nan))]
    run.assume(
        'http-both-headers', not odd, f'{len(odd)} of {len(limited)} replies with `Remaining` had no usable `Reset-After`.'
    )
    drift = [
        call.answered - email.utils.parsedate_to_datetime(call.headers['Date']).timestamp()
        for call in limited
        if 'Date' in call.headers and call.number('Reset') and call.number('Reset-After') is not None
    ]
    if drift:
        run.assume(
            'http-clock',
            -1.5 <= min(drift) and max(drift) <= 2.5,  # `Date` has whole seconds
            f'It is {min(drift):.1f} to {max(drift):.1f} s after the `Date` header.',
        )
    refused = [call for call in calls if call.status == 429]
    run.note(f'{len(calls)} requests, {len(refused)} of them answered with 429.')
    if refused:
        scopes = collections.Counter(call.headers.get('X-RateLimit-Scope', 'none') for call in refused)
        run.assume(
            'http-429-body',
            all('Via' in call.headers and 'Retry-After' in call.headers for call in refused),
            f'429s by scope: {dict(scopes)}.',
        )


def check_steps(run: Run, calls: List[Call], what: str, step: float) -> None:
    """Whether the replies of one bucket fit the rule that one more request is free after each step (in seconds)."""
    calls = [
        call for call in calls if None not in (call.number('Remaining'), call.number('Reset'), call.number('Reset-After'))
    ]
    calls.sort(key=lambda call: call.number('Reset') or 0)  # the order in which Discord took them
    if not calls:
        run.note(f'{what}: no rate limit headers.')
        return
    left = [int(call.number('Remaining') or 0) for call in calls]
    run.note(f'{what}: limit {calls[0].headers["X-RateLimit-Limit"]}, `Remaining` in the order of `Reset`: {left}.')

    def fits(call: Call) -> bool:
        room = (call.number('Limit') or 0) * step - (call.number('Reset-After') or 0)
        # 20 ms, because the times are rounded and Discord's servers don't agree to the millisecond
        return call.number('Remaining') in {math.floor((room + slack) / step) for slack in (-0.02, 0, 0.02)}

    odd = sum(not fits(call) for call in calls)
    run.assume('http-steps-left', not odd, f'{what}: `Remaining` does not fit in {odd} of {len(calls)} replies.')
    accepted = [call for call in calls if call.status < 300]
    moved = [
        (after.number('Reset') or 0) - max(before.number('Reset') or 0, after.answered)
        for before, after in zip(accepted, accepted[1:])
    ]
    run.assume(
        'http-steps-end',
        all(abs(seconds - step) <= step / 4 for seconds in moved),
        f'{what}: the end moved by {", ".join(f"{seconds:.2f}" for seconds in moved)} s, not by {step:g} s each time.',
    )


async def together(run: Run, what: str, actions: List[Callable[[], Awaitable[Any]]]) -> List[Any]:
    """Start all of these at once. Each has to succeed."""
    ended: List[float] = []

    async def one(action: Callable[[], Awaitable[Any]]) -> Any:
        result = await action()
        ended.append(time.perf_counter() - started)
        return result

    started = time.perf_counter()
    results = await run.soon(
        asyncio.gather(*(one(action) for action in actions), return_exceptions=True), f'{len(actions)} requests: {what}', 300
    )
    errors = [result for result in results if isinstance(result, BaseException)]
    run.expect(not errors, f'all {len(actions)} requests succeed: {what} ({run.describe(errors[0] if errors else None)})')
    times = ', '.join(f'{seconds:.1f}' for seconds in sorted(ended))
    run.note(f'{what}: the calls returned after {times} s.')
    return [result for result in results if not isinstance(result, BaseException)]


@scenario(
    'http.burst',
    'Twelve messages at once all arrive. The library waits where the headers say so.',
    logins=(1, 0),
    seconds=30,
)
async def burst(run: Run) -> None:
    calls = Calls(run)
    async with run.bot('bot-a', http_trace=calls.config) as bot:
        channel = bot.channel('text-1')
        calls.done.clear()
        texts = [f'burst {number}' for number in range(12)]
        await together(run, '12 messages', [lambda text=text: channel.send(text) for text in texts])
        sent = list(calls.done)
        await run.until(lambda: all(bot.has_message(text) for text in texts), 'the events of all messages')
        check_headers(run, sent)
        check_steps(run, sent, 'POST messages', 1.0)
        run.note_overtaken('bot-a')


@scenario(
    'http.shared-bucket',
    'Requests to routes that share a bucket all succeed when they come at once.',
    logins=(1, 0),
    seconds=45,
)
async def shared_bucket(run: Run) -> None:
    calls = Calls(run)
    async with run.bot('bot-a', http_trace=calls.config) as bot:
        channel = bot.channel('text-2')
        message = await channel.send('shared bucket')
        actions: Dict[str, Callable[[], Awaitable[Any]]] = {
            'add a reaction': lambda: message.add_reaction('\N{THUMBS UP SIGN}'),
            'remove a reaction': lambda: message.remove_reaction('\N{THUMBS UP SIGN}', bot.user),
            'clear a reaction': lambda: message.clear_reaction('\N{THUMBS UP SIGN}'),
            'clear reactions': lambda: message.clear_reactions(),
            'pin': lambda: message.pin(),
            'unpin': lambda: message.unpin(),
            'edit': lambda: message.edit(content='shared bucket, edited'),
            'get the message': lambda: channel.fetch_message(message.id),
            'get the channel': lambda: bot.fetch_channel(channel.id),
        }
        routes: Dict[str, List[str]] = {}
        calls.done.clear()
        for name, action in actions.items():
            await run.soon(action(), name)
            bucket = calls.done[-1].bucket
            if bucket is not None:
                routes.setdefault(bucket, []).append(name)
        groups = sorted((names for names in routes.values() if len(names) > 1), key=len, reverse=True)
        run.note(f'Routes that share a bucket: {"; ".join(", ".join(names) for names in groups) or "none of these"}.')
        for names in groups:
            await together(run, f'3 times {" and ".join(names)}', [actions[name] for name in names] * 3)

        # The other channel has tokens of its own
        await channel.send('one bucket for each channel')
        used = calls.done[-1]
        await bot.channel('text-1').send('one bucket for each channel')
        other = calls.done[-1]
        own = other.number('Remaining') == (other.number('Limit') or 0) - 1
        run.assume(
            'http-shared-bucket',
            bool(groups) and used.bucket == other.bucket and own,
            f'{len(groups)} buckets have several routes. Two channels {"have" if own else "do not have"} tokens of their own '
            f'in {"the same" if used.bucket == other.bucket else "different"} buckets.',
        )
        check_headers(run, calls.done)


@scenario(
    'webhooks.burst',
    'Eight webhook messages at once, then edits, then deletions: all succeed.',
    logins=(1, 0),
    seconds=30,
)
async def webhooks(run: Run) -> None:
    calls = Calls(run)
    async with run.bot('bot-a', http_trace=calls.config) as bot:
        webhook = await bot.channel('text-2').create_webhook(name='live tests')
        run.privacy.secret(webhook.token, '<token>')

        async def step(what: str, actions: List[Callable[[], Awaitable[Any]]]) -> List[Any]:
            calls.done.clear()
            results = await together(run, what, actions)
            check_headers(run, calls.done)
            check_steps(run, list(calls.done), what, 0.4)
            return results

        messages = await step('8 webhook messages', [lambda n=n: webhook.send(f'webhook {n}', wait=True) for n in range(8)])
        await step('8 webhook edits', [lambda m=m: m.edit(content=f'{m.content}, edited') for m in messages])
        await step('8 webhook deletions', [lambda m=m: m.delete() for m in messages])
        await webhook.delete()
