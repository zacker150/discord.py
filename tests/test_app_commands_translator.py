"""Replacing the translator of a command tree. See specs/command-translator for the model behind these tests."""

from __future__ import annotations

import asyncio

import discord
import pytest
from discord import app_commands

from fakes.clock import fake_clock, settle


class Translator(app_commands.Translator):
    """Counts how often it is loaded: 1 is usable, and anything but 0 or 1 is a bug.

    `hooks` has coroutine functions that run inside load or unload. They can wait and raise.
    """

    def __init__(self, **hooks):
        self.hooks = hooks
        self.loaded = 0
        self.calls = []

    async def load(self):
        self.calls.append('load')
        if 'load' in self.hooks:
            await self.hooks['load']()
        self.loaded += 1

    async def unload(self):
        self.calls.append('unload')
        self.loaded -= 1
        if 'unload' in self.hooks:
            await self.hooks['unload']()

    async def translate(self, string, locale, context):
        return None


async def fail():
    raise ValueError


def make_tree():
    return app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))


async def start(coro):
    """A task for a call, and everything that it can do without waiting is done."""
    task = asyncio.create_task(coro)
    await settle()
    return task


# UnloadedStays


@fake_clock
async def test_old_translator_is_used_until_the_new_one_is_loaded():
    tree, gate = make_tree(), asyncio.Event()
    old, new = Translator(), Translator(load=gate.wait)
    await tree.set_translator(old)
    task = await start(tree.set_translator(new))
    assert tree.translator is old and old.loaded == 1

    gate.set()
    await task
    assert tree.translator is new and (old.loaded, new.loaded) == (0, 1)


@pytest.mark.parametrize('how', ['raises', 'is cancelled'])
@fake_clock
async def test_failed_load_changes_nothing(how):
    tree = make_tree()
    old, new = Translator(), Translator(load=fail if how == 'raises' else asyncio.Event().wait)
    await tree.set_translator(old)
    task = await start(tree.set_translator(new))
    task.cancel()
    with pytest.raises(ValueError if how == 'raises' else asyncio.CancelledError):
        await task
    assert tree.translator is old and old.loaded == 1

    await tree.client.close()
    assert old.calls == ['load', 'unload'] and new.calls == ['load']


@fake_clock
async def test_failed_unload_keeps_the_new_translator():
    tree = make_tree()
    old, new = Translator(unload=fail), Translator()
    await tree.set_translator(old)
    with pytest.raises(ValueError):
        await tree.set_translator(new)
    assert tree.translator is new and new.loaded == 1
    await tree.client.close()
    assert old.calls == new.calls == ['load', 'unload']


@pytest.mark.parametrize('failing', [None, 'load', 'unload'])
@fake_clock
async def test_setting_the_current_translator_loads_it_again(failing):
    tree, translator = make_tree(), Translator()
    await tree.set_translator(translator)
    seen = []

    async def look():
        seen.append(tree.translator)
        if failing:
            raise ValueError

    translator.hooks = {failing: look} if failing else {'load': look, 'unload': look}
    if failing:
        with pytest.raises(ValueError):
            await tree.set_translator(translator)
        assert seen == [None] and tree.translator is None and translator.loaded == 0
    else:
        await tree.set_translator(translator)
        assert seen == [None, None] and tree.translator is translator and translator.loaded == 1


@pytest.mark.parametrize('remove', [True, False])
@fake_clock
async def test_unload_can_set_the_translator(remove):
    """It called itself until Python ran out of stack."""
    tree, other = make_tree(), None if remove else Translator()
    old = Translator(unload=lambda: tree.set_translator(other))
    await tree.set_translator(old)
    await tree.set_translator(None)
    assert tree.translator is other and old.calls == ['load', 'unload']
