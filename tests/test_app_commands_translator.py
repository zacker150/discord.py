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


# LateLoadWins


@pytest.mark.parametrize('remove', [True, False])
@pytest.mark.parametrize('before', [True, False])
@fake_clock
async def test_newest_call_decides(before, remove):
    tree, gate = make_tree(), asyncio.Event()
    old, slow, new = Translator(), Translator(load=gate.wait), None if remove else Translator()
    if before:
        await tree.set_translator(old)
    task = await start(tree.set_translator(slow))
    await tree.set_translator(new)
    assert tree.translator is new

    gate.set()
    await task
    assert tree.translator is new
    assert old.calls == ['load', 'unload'] * before and slow.calls == ['load', 'unload']
    assert remove or new.calls == ['load']


@fake_clock
async def test_older_call_counts_if_the_newer_one_fails():
    tree, gate = make_tree(), asyncio.Event()
    slow = Translator(load=gate.wait)
    task = await start(tree.set_translator(slow))
    with pytest.raises(ValueError):
        await tree.set_translator(Translator(load=fail))
    gate.set()
    await task
    assert tree.translator is slow and slow.calls == ['load']


@fake_clock
async def test_load_can_set_another_translator():
    """The call inside of load is the newer one."""
    tree, other = make_tree(), Translator()
    outer = Translator(load=lambda: tree.set_translator(other))
    await asyncio.wait_for(tree.set_translator(outer), 60)
    assert tree.translator is other and other.calls == ['load'] and outer.calls == ['load', 'unload']


# SameTwice


@pytest.mark.parametrize('hook', ['load', 'unload'])
@fake_clock
async def test_translator_is_refused_while_it_is_busy(hook):
    tree, gate = make_tree(), asyncio.Event()
    translator = Translator(**{hook: gate.wait})
    if hook == 'load':
        task = await start(tree.set_translator(translator))
    else:
        await tree.set_translator(translator)
        task = await start(tree.set_translator(None))
    calls = list(translator.calls)
    with pytest.raises(discord.ClientException):
        await tree.set_translator(translator)
    assert translator.calls == calls

    gate.set()
    await task
    assert tree.translator is (translator if hook == 'load' else None)
    await tree.set_translator(translator)
    assert tree.translator is translator and translator.loaded == 1


@pytest.mark.parametrize('hook', ['load', 'unload'])
@fake_clock
async def test_busy_translator_that_sets_itself_is_refused(hook):
    """It called itself until Python ran out of stack, and it can't wait for itself."""
    tree, other, refused = make_tree(), Translator(), []

    async def again():
        try:
            await tree.set_translator(translator)
        except discord.ClientException as error:
            refused.append(error)

    translator = Translator(**{hook: again})
    await tree.set_translator(translator)
    await tree.set_translator(other)
    assert len(refused) == 1
    assert tree.translator is other and translator.calls == ['load', 'unload']


@pytest.mark.parametrize('hook', ['load', 'unload'])
@fake_clock
async def test_translator_can_be_set_after_it_failed(hook):
    tree, translator = make_tree(), Translator(**{hook: fail})
    with pytest.raises(ValueError):
        await tree.set_translator(translator)
        await tree.set_translator(None)
    translator.hooks = {}
    await tree.set_translator(translator)
    assert tree.translator is translator and translator.loaded == 1


# CloseKeepsIt


async def opened(client):
    """What login() does first. It makes the client ready for another close()."""
    await client._async_setup_hook()


@fake_clock
async def test_reopened_client_has_no_unloaded_translator():
    tree, first, second = make_tree(), Translator(), Translator()
    await opened(tree.client)
    await tree.set_translator(first)
    await tree.client.close()
    assert tree.translator is None and first.calls == ['load', 'unload']

    tree.client.clear()
    await opened(tree.client)
    assert tree.translator is None
    await tree.set_translator(second)
    await tree.client.close()
    assert first.calls == second.calls == ['load', 'unload']


@pytest.mark.parametrize('reopen', [True, False])
@fake_clock
async def test_translator_that_loads_during_close_is_unloaded(reopen):
    tree, gate = make_tree(), asyncio.Event()
    old, new = Translator(), Translator(load=gate.wait)
    await opened(tree.client)
    await tree.set_translator(old)
    task = await start(tree.set_translator(new))
    # It doesn't wait for a load, which could be waiting for it
    await asyncio.wait_for(tree.client.close(), 60)
    if reopen:
        tree.client.clear()

    gate.set()
    await task
    assert tree.translator is None
    assert old.calls == new.calls == ['load', 'unload']


@pytest.mark.parametrize('hook', ['load', 'unload'])
@fake_clock
async def test_hook_can_close_the_client(hook):
    tree = make_tree()
    translator = Translator(**{hook: lambda: asyncio.wait_for(tree.client.close(), 60)})
    await opened(tree.client)
    await tree.set_translator(translator)
    await tree.set_translator(None)
    assert tree.translator is None and translator.calls == ['load', 'unload']


@fake_clock
async def test_unload_during_close_can_remove_the_translator():
    """It called itself until Python ran out of stack."""
    tree = make_tree()
    translator = Translator(unload=lambda: tree.set_translator(None))
    await opened(tree.client)
    await tree.set_translator(translator)
    await tree.client.close()
    assert tree.translator is None and translator.calls == ['load', 'unload']


@fake_clock
async def test_close_unloads_an_empty_translator():
    class Dictionary(Translator, dict):
        pass

    tree, translator = make_tree(), Dictionary()
    await tree.set_translator(translator)
    await tree.client.close()
    assert translator.calls == ['load', 'unload']


# SetWhileClosing


@pytest.mark.parametrize('when', ['before the unload', 'in the unload', 'after the unload'])
@fake_clock
async def test_translator_is_ignored_while_the_client_closes(when):
    tree, new = make_tree(), Translator()
    old = Translator(unload=lambda: tree.set_translator(new)) if when == 'in the unload' else Translator()
    await opened(tree.client)
    await tree.set_translator(old)

    gate = asyncio.Event()
    if when == 'before the unload':
        voice = discord.VoiceProtocol(tree.client, None)
        voice.disconnect = lambda *, force: gate.wait()
        tree.client._connection._voice_clients[1] = voice
    elif when == 'after the unload':
        close = tree.client.http.close

        async def slow():
            await gate.wait()
            await close()

        tree.client.http.close = slow

    task = await start(tree.client.close())
    if when != 'in the unload':
        assert not task.done()
        await tree.set_translator(new)
        await tree.set_translator(None)
        assert tree.translator is None and old.calls == ['load', 'unload']
        gate.set()
    await task
    assert tree.translator is None
    assert old.calls == ['load', 'unload'] and new.calls == []

    # For the next opening
    await tree.set_translator(new)
    assert tree.translator is new and new.calls == ['load']


# CancelledClose


@fake_clock
async def test_translator_is_unloaded_if_the_closing_is_cancelled():
    tree, translator = make_tree(), Translator()
    await opened(tree.client)
    await tree.set_translator(translator)
    voice = discord.VoiceProtocol(tree.client, None)
    voice.disconnect = lambda *, force: asyncio.Event().wait()
    tree.client._connection._voice_clients[1] = voice

    task = await start(tree.client.close())
    # asyncio.run() cancels every task that is left
    tree.client._closing_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert tree.translator is None and translator.calls == ['load', 'unload']
