"""Replacing the translator of a command tree. See specs/command-translator for the model behind these tests."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from extension_files import ext, gates, make_bot  # noqa: F401
from fakes import payloads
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


# EagerClose


async def close_eagerly(client):
    """Each task begins as soon as it is made, until it waits for something."""
    loop = asyncio.get_running_loop()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        await asyncio.wait_for(client.close(), 60)
    finally:
        loop.set_task_factory(None)


EAGER = pytest.mark.skipif(sys.version_info < (3, 12), reason='asyncio has no eager tasks')
CLIENTS = pytest.mark.parametrize('cls', [discord.Client, discord.AutoShardedClient])


@EAGER
@CLIENTS
@fake_clock
async def test_translator_is_ignored_while_the_client_closes_eagerly(cls):
    tree, new, closed = app_commands.CommandTree(cls(intents=discord.Intents.none())), Translator(), []

    async def replace():
        closed.append(tree.client.is_closed())
        await tree.set_translator(new)

    old = Translator(unload=replace)
    await opened(tree.client)
    await tree.set_translator(old)
    await close_eagerly(tree.client)
    assert closed == [True]
    assert tree.translator is None
    assert old.calls == ['load', 'unload'] and new.calls == []


@EAGER
@CLIENTS
@pytest.mark.parametrize('hook', ['voice', 'translator'])
@fake_clock
async def test_cleanup_of_an_eager_close_can_call_close(cls, hook):
    """The client began to close again each time. With a voice client, that went on until Python ran out of stack."""
    client, calls = cls(intents=discord.Intents.none()), []
    tree, close_http = app_commands.CommandTree(client), client.http.close

    async def close():
        calls.append('cleanup')
        await client.close()

    async def counted():
        calls.append('http')
        await close_http()

    client.http.close = counted
    await opened(client)
    if hook == 'voice':
        voice = discord.VoiceProtocol(client, None)
        voice.disconnect = lambda *, force: close()
        client._connection._voice_clients[1] = voice
    else:
        await tree.set_translator(Translator(unload=close))
    await close_eagerly(client)
    assert calls == ['cleanup', 'http']


# SyncMixes


class German(Translator):
    """Puts its name before each German string. `at` has coroutine functions that run before a certain string.

    While it is not loaded it knows no words, or `strict` makes it raise.
    """

    def __init__(self, name, at=None, *, strict=False, **hooks):
        super().__init__(**hooks)
        self.name = name
        self.strict = strict
        self.at = at or {}
        self.asked = []

    async def translate(self, string, locale, context):
        if locale is discord.Locale.german and string.message != '...':
            self.asked.append(string.message)
            if string.message in self.at:
                await self.at.pop(string.message)()
            if self.loaded == 1:
                return f'{self.name}-{string.message}'
            if self.strict:
                raise RuntimeError('not loaded')


async def nothing(interaction: discord.Interaction): ...


def add_group(tree):
    """The group 'all' with the commands 'one' and 'two'."""
    group = app_commands.Group(name='all', description='...')
    for name in ('one', 'two'):
        group.add_command(app_commands.Command(name=name, description='...', callback=nothing))
    tree.add_command(group)
    return group


def uploads(tree):
    """The German names in each upload."""
    sent = []

    async def upload(application_id, payload):
        for group in payload:
            sent.append([entry.get('name_localizations', {}).get('de') for entry in [group, *group['options']]])
        return []

    tree.client._connection.application_id = 1
    tree._http.bulk_upsert_global_commands = upload
    return sent


NAMES = ['all', 'one', 'two']


@pytest.mark.parametrize('at', NAMES)
@pytest.mark.parametrize('strict', [True, False])
@fake_clock
async def test_sync_starts_again_with_the_new_translator(at, strict):
    tree, new = make_tree(), German('new')
    add_group(tree)
    sent = uploads(tree)
    await tree.set_translator(German('old', {at: lambda: tree.set_translator(new)}, strict=strict))
    await tree.sync()
    assert sent == [['new-all', 'new-one', 'new-two']]


@pytest.mark.parametrize('at', NAMES)
@fake_clock
async def test_sync_starts_again_if_the_translator_was_loaded_again(at):
    """It can have other words then."""
    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    translator = German('old', {at: lambda: tree.set_translator(translator)})
    await tree.set_translator(translator)
    await tree.sync()
    assert translator.asked == NAMES + NAMES
    assert sent == [['old-all', 'old-one', 'old-two']]


@fake_clock
async def test_sync_starts_again_each_time_the_translator_is_replaced():
    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    third = German('third')
    second = German('second', {'two': lambda: tree.set_translator(third)})
    await tree.set_translator(German('first', {'one': lambda: tree.set_translator(second)}))
    await tree.sync()
    assert sent == [['third-all', 'third-one', 'third-two']]


@fake_clock
async def test_sync_uses_an_overridden_translator_property():
    class Tree(app_commands.CommandTree):
        @property
        def translator(self):
            mine = German('mine')  # a new one each time
            mine.loaded = 1
            return mine

    tree = Tree(discord.Client(intents=discord.Intents.none()))
    add_group(tree)
    sent = uploads(tree)
    await tree.sync()
    assert sent == [['mine-all', 'mine-one', 'mine-two']]


@pytest.mark.parametrize('when', ['in the unload', 'after the unload'])
@fake_clock
async def test_sync_that_begins_while_the_client_closes_uploads_nothing(when):
    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    close, errors = tree.client.http.close, []

    async def sync():
        with pytest.raises(app_commands.TranslationError) as error:
            await tree.sync()
        errors.append(error)

    async def sync_and_close():
        await sync()
        await close()

    hooks = {'unload': sync} if when == 'in the unload' else {}
    if when == 'after the unload':
        tree.client.http.close = sync_and_close
    await opened(tree.client)
    await tree.set_translator(German('old', **hooks))
    await tree.client.close()
    assert len(errors) == 1 and sent == []


# LateReady


@fake_clock
async def test_ready_during_the_closing_does_not_let_a_sync_through():
    """Discord's answer to the login can come that late. It resets most of what the client knows."""
    tree, gate = make_tree(), asyncio.Event()
    add_group(tree)
    sent = uploads(tree)
    await opened(tree.client)
    await tree.set_translator(German('old', unload=gate.wait))
    closing = await start(tree.client.close())
    tree.client._connection.parse_ready({'user': payloads.user(99), 'guilds': []})
    with pytest.raises(app_commands.TranslationError):
        await tree.sync()
    gate.set()
    await closing
    assert sent == []


@pytest.mark.parametrize('interrupted', [False, True])
@fake_clock
async def test_ready_after_a_translator_that_was_set_too_late_does_not_let_a_sync_through(interrupted):
    """The bot had no translator, so the closing finds none. The client reads from Discord until voice is done, too."""
    tree, gate = make_tree(), asyncio.Event()
    add_group(tree)
    sent = uploads(tree)
    await opened(tree.client)
    voice = discord.VoiceProtocol(tree.client, None)
    voice.disconnect = lambda *, force: gate.wait()
    voice.on_voice_state_update = lambda data: asyncio.sleep(0)  # READY says that the bot has left voice
    state = tree.client._connection
    closing = asyncio.create_task(tree.client.close())
    await asyncio.sleep(0)
    if not interrupted:
        state._voice_clients[1] = voice
        await settle()
    late = German('late')
    await tree.set_translator(late)
    if interrupted:
        tree.client._closing_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
    state.parse_ready({'user': payloads.user(99), 'guilds': []})
    if interrupted:
        state._voice_clients[1] = voice
        closing = await start(tree.client.close())
    with pytest.raises(app_commands.TranslationError):
        await tree.sync()
    gate.set()
    await closing
    assert sent == [] and tree.translator is None


# ClosesAgain


@fake_clock
async def test_closing_after_a_cancelled_one_does_not_let_a_sync_through():
    """The first one has removed the translator, so the second one finds none."""
    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    await opened(tree.client)
    await tree.set_translator(German('old', unload=asyncio.Event().wait))
    first = await start(tree.client.close())
    tree.client._closing_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    refused, close = [], tree.client.http.close

    async def sync_and_close():
        with pytest.raises(app_commands.TranslationError):
            await tree.sync()
        refused.append(True)
        await close()

    tree.client.http.close = sync_and_close
    await tree.client.close()
    assert refused == [True] and sent == []


# SetTooLate


@pytest.mark.parametrize('when', ['before the closing', 'while the client closes'])
@fake_clock
async def test_translator_that_is_set_too_late_does_not_let_a_sync_through(when):
    """setup_hook does these two after each other, and close() comes from another task."""
    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    close, loading, closed = tree.client.http.close, asyncio.Event(), asyncio.Event()

    async def wait_and_close():
        await closed.wait()
        await close()

    async def setup():
        await tree.set_translator(German('new', load=loading.wait))
        await tree.sync()

    tree.client.http.close = wait_and_close
    await opened(tree.client)
    if when == 'before the closing':
        task = await start(setup())
        closing = await start(tree.client.close())
    else:
        closing = await start(tree.client.close())
        task = await start(setup())
    loading.set()
    with pytest.raises(app_commands.TranslationError):
        await task
    closed.set()
    await closing
    assert sent == []


@fake_clock
async def test_bot_without_a_translator_can_sync_while_it_closes():
    """Also if it had one before it was opened again."""
    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    close = tree.client.http.close

    async def sync_and_close():
        await tree.sync()
        await close()

    for had_one in (False, True):
        await opened(tree.client)
        if had_one:
            await tree.set_translator(German('old'))
            await tree.client.close()
            tree.client.clear()
            await opened(tree.client)
        voice = discord.VoiceProtocol(tree.client, None)
        voice.disconnect = lambda *, force: tree.sync()
        tree.client._connection._voice_clients[1] = voice
        tree.client.http.close = sync_and_close
        await tree.client.close()
        assert sent == [[None, None, None]] * 2
        sent.clear()
        tree.client.http.close = close
        tree.client.clear()


@pytest.mark.parametrize('how', ['removed', 'closed', 'being loaded again'])
@fake_clock
async def test_sync_uploads_nothing_if_the_translator_is_removed(how):
    tree, gate = make_tree(), asyncio.Event()
    add_group(tree)
    sent = uploads(tree)
    await opened(tree.client)
    translator = German('old')
    tasks = []

    async def remove():
        if how == 'removed':
            await tree.set_translator(None)
        elif how == 'closed':
            await tree.client.close()
        else:
            translator.hooks = {'unload': gate.wait}
            tasks.append(await start(tree.set_translator(translator)))

    translator.at = {'one': remove}
    await tree.set_translator(translator)
    with pytest.raises(app_commands.TranslationError):
        await tree.sync()
    assert sent == []
    gate.set()
    await asyncio.gather(*tasks)


@fake_clock
async def test_sync_raises_the_error_of_the_translator():
    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    translator = German('old', {'one': fail})
    await tree.set_translator(translator)
    with pytest.raises(app_commands.TranslationError) as error:
        await tree.sync()
    assert isinstance(error.value.__cause__, ValueError) and translator.asked == ['all', 'one'] and sent == []


@fake_clock
async def test_empty_translator_is_used():
    class Dictionary(German, dict):
        pass

    tree = make_tree()
    add_group(tree)
    sent = uploads(tree)
    await tree.set_translator(Dictionary('empty'))
    await tree.sync()
    assert sent == [['empty-all', 'empty-one', 'empty-two']]

    interaction = SimpleNamespace(_state=tree.client._connection)
    text = await discord.Interaction.translate(interaction, 'hi', locale=discord.Locale.german, data=interaction)
    assert text == 'empty-hi'


# SyncTears


def same(payload):
    """The commands of an upload without the translations, which have to be the same as the texts."""
    plain = []
    for entry in payload:
        entry = dict(entry)
        for key in ('name', 'description'):
            assert set(entry.pop(f'{key}_localizations', {}).values()) <= {entry.get(key)}
        for key in ('options', 'choices'):
            if key in entry:
                entry[key] = same(entry[key])
        plain.append(entry)
    return plain


async def sync_while(tree, change, at):
    """Uploads the commands of a tree, which change while the text `at` is translated into German."""
    sent = []

    class Same(app_commands.Translator):
        async def translate(self, string, locale, context):
            if locale is discord.Locale.german and string.message == at:
                result = change()
                if result is not None:
                    await result
            return string.message

    async def upload(application_id, payload):
        sent.append(payload)
        return []

    tree.client._connection.application_id = 1
    tree._http.bulk_upsert_global_commands = upload
    await tree.set_translator(Same())
    await tree.sync()
    (payload,) = sent
    return payload


def payload_of(tree):
    return [command.to_dict(tree) for command in tree.get_commands()]


@pytest.mark.parametrize('at', ['first', 'the first', 'word', 'the word', 'red', 'second', 'the second'])
@fake_clock
async def test_update_during_a_sync_waits_for_the_next_one(at):
    """The upload had the description from before the update, with translations of the one from after it."""
    bot = make_bot()

    @bot.hybrid_command(description='the first')
    @app_commands.describe(word='the word')
    @app_commands.choices(word=[app_commands.Choice(name='red', value='r')])
    async def first(ctx, word: str): ...

    @bot.hybrid_command(description='the second')
    async def second(ctx, word: str): ...

    async def suggest(interaction, current): ...

    def change():
        first.update(description='new')
        second.update(description='new')
        second.autocomplete('word')(suggest)

    before = payload_of(bot.tree)
    assert same(await sync_while(bot.tree, change, at)) == before
    after = payload_of(bot.tree)
    assert [command['description'] for command in after] == ['new', 'new'] and after[1]['options'][0]['autocomplete']
    assert same(await sync_while(bot.tree, lambda: None, at)) == after


@pytest.mark.parametrize('at', ['first', 'fruit', 'the fruits', 'sub', 'apple', 'pear'])
@pytest.mark.parametrize('how', ['unload', 'reload'])
@fake_clock
async def test_unload_during_a_sync_empties_no_group_of_the_upload(at, how, ext, gates):
    """An unload takes the subcommands out of the groups of the extension. A reload that fails puts them back at the end."""
    ext(
        'ext_fruits.py',
        """
        @commands.hybrid_command(description='the first')
        async def first(ctx): ...

        @commands.hybrid_group(description='the fruits')
        async def fruit(ctx): ...

        @fruit.group(description='nested')
        async def sub(ctx): ...

        @sub.command(description='an apple')
        async def apple(ctx): ...

        @fruit.command(description='a pear')
        async def pear(ctx): ...

        async def setup(bot):
            bot.add_command(first)
            bot.add_command(fruit)

        async def teardown(bot):
            if 'teardown' in gates.hold:
                await gates.wait('teardown')
        """,
    )
    bot = make_bot()
    await bot.load_extension('ext_fruits')
    before = payload_of(bot.tree)
    assert [len(command['options']) for command in before] == [0, 2]

    tasks = []

    async def change():
        if how == 'unload':
            await bot.unload_extension('ext_fruits')
        else:
            gates.hold.add('teardown')
            ext('ext_fruits.py', 'raise ValueError')
            tasks.append(await start(bot.reload_extension('ext_fruits')))
        assert bot.tree.get_commands() == []

    assert same(await sync_while(bot.tree, change, at)) == before
    gates.release('teardown')
    for task in tasks:
        with pytest.raises(commands.ExtensionFailed):
            await task
        assert payload_of(bot.tree) == before


@pytest.mark.parametrize('at', ['first', 'fruit', 'look'])
@pytest.mark.parametrize('what', ['commands', 'set on the tree', 'changed on the tree'])
@fake_clock
async def test_where_commands_can_be_used_is_as_it_was_at_the_start(what, at):
    """The decorators change AppCommandContext and AppInstallationType of a command in place."""
    bot = make_bot()
    tree = bot.tree

    async def user(interaction, member: discord.Member): ...

    allowed = app_commands.AppCommandContext, app_commands.AppInstallationType
    tree.add_command(app_commands.Command(name='first', description='the first', callback=nothing))
    tree.add_command(app_commands.Group(name='fruit', description='the fruits'))
    tree.add_command(app_commands.ContextMenu(name='look', callback=user))
    for command in tree.get_commands():
        command.allowed_contexts, command.allowed_installs = (kind() for kind in allowed)

    def change():
        if what == 'commands':
            for command in tree.get_commands():
                app_commands.guild_only()(command)
                app_commands.allowed_contexts(dms=True)(command)
                app_commands.user_install()(command)
                command.nsfw = True
        elif what == 'set on the tree':
            tree.allowed_contexts, tree.allowed_installs = allowed[0](guild=True), allowed[1](user=True)
        else:
            tree.allowed_contexts.guild = tree.allowed_installs.user = True

    before = payload_of(tree)
    assert [entry['contexts'] for entry in before] == [None] * 3
    assert same(await sync_while(tree, change, at)) == before
    after = payload_of(tree)
    assert all(new['contexts'] and new['integration_types'] for new in after)
    assert same(await sync_while(tree, lambda: None, at)) == after


@fake_clock
async def test_command_that_cannot_be_copied_is_uploaded_without_a_translator():
    class Command(app_commands.Command):
        def __reduce_ex__(self, protocol):
            raise TypeError

    tree = make_tree()
    tree.add_command(Command(name='one', description='...', callback=nothing))
    sent = uploads(tree)
    await tree.sync()
    assert sent == [[None]]
    await tree.set_translator(Translator())
    with pytest.raises(TypeError):
        await tree.sync()


@fake_clock
async def test_translator_sees_the_commands_of_the_upload():
    tree = make_tree()
    group = add_group(tree)
    seen = {}

    class Look(app_commands.Translator):
        async def translate(self, string, locale, context):
            seen[string.message] = context.data
            group.description = 'new'

    await tree.set_translator(Look())
    uploads(tree)
    await tree.sync()
    copy = seen['all']
    assert copy.description == '...' and group.description == 'new'
    assert seen['one'] is copy.get_command('one') and seen['one'].parent is copy and seen['one'].callback is nothing
    assert group.get_command('one').parent is group


# GroupChanges


@pytest.mark.parametrize('change', ['add', 'remove'])
@fake_clock
async def test_group_can_change_while_it_is_translated(change):
    """The upload has the commands from before the change."""
    tree = make_tree()
    group = add_group(tree)
    sent = uploads(tree)

    async def do():
        if change == 'add':
            group.add_command(app_commands.Command(name='three', description='...', callback=nothing))
        else:
            group.remove_command('two')

    await tree.set_translator(German('old', {'one': do}))
    await tree.sync()
    assert sent == [['old-all', 'old-one', 'old-two']]
