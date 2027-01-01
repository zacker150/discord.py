"""The steps of the models in specs/cached-edits, in every possible order, with the real library.

A run starts the calls, lets Discord handle and answer their requests, lets somebody else change something, and delivers
the events. `every_order` repeats it until each order has been tried. The order of events and the order of calls are fixed.
"""

from __future__ import annotations

import asyncio

import discord
import pytest

from cached_edits_world import World, poll
from fakes.clock import settle


async def run(make_world, calls, others, choices):
    """One order. `choices` says which of the possible steps comes next. Returns how many were possible each time."""
    w = make_world()
    calls, others = list(calls), list(others)
    tasks, possible = [], []
    while True:
        steps = []
        if calls:
            steps.append(lambda: tasks.append(asyncio.ensure_future(calls.pop(0)(w))))
        if others:
            steps.append(lambda: others.pop(0)(w))
        if w.discord.events:
            steps.append(lambda: w.discord.deliver(1))
        steps += [request.handle for request in w.discord.requests if not request.handled.done()]
        steps += [request.reply for request in w.discord.requests if request.handled.done() and not request.replied.done()]
        if not steps:
            break
        choice = choices[len(possible)] if len(possible) < len(choices) else 0
        possible.append(len(steps))
        result = steps[choice]()
        if asyncio.iscoroutine(result):
            await result
        await settle()
    await asyncio.gather(*tasks)
    return w, possible


async def every_order(make_world, calls, others):
    choices = []
    while True:
        w, possible = await run(make_world, calls, others, choices)
        yield w, choices
        choices += [0] * (len(possible) - len(choices))
        while choices and choices[-1] + 1 == possible[len(choices) - 1]:
            choices.pop()
        if not choices:
            return
        choices[-1] += 1


def pinned(value):
    return lambda w: w.discord.change('message', pinned=value)


def pin(w):
    return w.message.pin()


def unpin(w):
    return w.message.unpin()


@pytest.mark.asyncio
@pytest.mark.parametrize('other', [True, False])
@pytest.mark.parametrize('before', [True, False])
@pytest.mark.parametrize('calls', [[pin, unpin], [unpin, pin], [pin, pin]], ids=['pin-unpin', 'unpin-pin', 'pin-pin'])
async def test_pinned_is_right_in_the_end(calls, before, other):
    """Somebody else pins or unpins it. If it is so already, there is an update anyway, as for any other change."""
    count = 0
    async for w, choices in every_order(lambda: World(steps=True, message={'pinned': before}), calls, [pinned(other)]):
        count += 1
        assert w.message.pinned is w.discord.message['pinned'], choices
    assert count > 200  # Otherwise it has tried almost nothing


@pytest.mark.asyncio
async def test_tags_are_right_in_the_end():
    calls = [lambda w: w.post.add_tags(discord.Object(1)), lambda w: w.post.remove_tags(discord.Object(6))]
    count = 0
    async for w, choices in every_order(lambda: World(steps=True, post={'applied_tags': ['6']}), calls, []):
        count += 1
        assert w.discord.post['applied_tags'] == ['1'], choices
        assert [tag.id for tag in w.post.applied_tags] == [1], choices
    assert count > 50


@pytest.mark.asyncio
async def test_poll_is_right_in_the_end():
    others = [
        lambda w: w.discord.change('message', poll=poll({1: 1})),
        lambda w: w.discord.vote(1, 555),
        lambda w: w.discord.change('message', poll=poll({1: 2}, final=True)),
        lambda w: w.discord.poll_result(2, 1, 2),
    ]
    count = 0
    async for w, choices in every_order(
        lambda: World(steps=True, message={'poll': poll({1: 1})}), [lambda w: w.message.poll.end()], others
    ):
        count += 1
        cached = w.message.poll
        assert cached.is_finalized() and cached.total_votes == 2, choices
        assert [answer.vote_count for answer in cached.answers] == [2, 0, 0], choices
        assert cached.victor_answer is not None and cached.victor_answer.victor, choices
    assert count > 2000
