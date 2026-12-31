"""Messages, views, commands and extensions, and the part that needs a person."""

from __future__ import annotations

import asyncio
import datetime
from typing import Any, Awaitable, Callable, Dict, List

import discord
from discord import app_commands
from discord.ext import commands
from runner import Failed, Run, Times, scenario
from server import RestError, finished


@scenario(
    'messages.basic',
    'Sending, replying, editing, reacting and deleting work and reach the other bot. A view ends when its time is over.',
    logins=(1, 1),
    seconds=30,
)
async def basic(run: Run) -> None:
    async with run.bot('bot-a') as a, run.bot('bot-b') as b:
        channel = a.channel('text-1')
        message = await channel.send('hello')
        await run.until(lambda: b.has_message('hello'), 'the message at the other bot')
        await b.messages[-1].reply('hello to you')
        await run.until(lambda: a.has_message('hello to you'), 'the reply')
        reply = a.messages[-1]
        run.expect(reply.reference and reply.reference.message_id == message.id, 'the reply names the first message')

        reacted = asyncio.ensure_future(
            a.wait_for('raw_reaction_add', check=lambda event: event.message_id == message.id, timeout=Times.patience)
        )
        await b.messages[-2 if b.messages[-1].content != 'hello' else -1].add_reaction('\N{THUMBS UP SIGN}')
        run.expect((await reacted).user_id == b.user.id, 'the reaction of the other bot arrives')

        orders: List[str] = []
        for number in range(3):
            mark = run.mark()
            await message.edit(content=f'edited {number}')
            orders.append('before' if run.messages('MESSAGE_UPDATE', since=mark, bot='bot-a') else 'after')
            await run.message('MESSAGE_UPDATE', 'the update', since=mark, bot='bot-a', message=str(message.id))
        run.note(f'MESSAGE_UPDATE came before or after the reply to the edit: {", ".join(orders)}.')

        mark = run.mark()
        await channel.send('short', delete_after=1.0)
        await run.message('MESSAGE_DELETE', 'the message to be deleted', since=mark, bot='bot-b')
        several = [await channel.send(f'several {number}') for number in range(3)]
        await channel.delete_messages(several)
        await run.message('MESSAGE_DELETE_BULK', 'the messages to be deleted', since=mark, bot='bot-b')

        view = discord.ui.View(timeout=1.0)
        view.add_item(discord.ui.Button(label='A button', custom_id='live-short'))
        with_view = await channel.send('a view', view=view)
        run.expect(await run.soon(view.wait(), 'the view to end'), 'wait() returns True when the time is over')
        lasting = discord.ui.View(timeout=None)
        lasting.add_item(discord.ui.Button(label='A button', custom_id='live-lasting'))
        await with_view.edit(view=lasting)
        run.expect(not lasting.is_finished(), 'a view without a timeout goes on after an edit')
        run.expect(lasting in a.persistent_views, 'the client listens to it')
        await with_view.edit(view=None)
        lasting.stop()
        run.expect(not await run.soon(lasting.wait(), 'the view to stop'), 'wait() returns False after stop()')
        run.expect(lasting not in a.persistent_views, 'the client forgets it')


@scenario(
    'messages.commands',
    'Commands from an extension keep their cooldown and concurrency limit, a loop runs, and reloading and unloading work.',
    logins=(1, 1),
    seconds=35,
)
async def extension_commands(run: Run) -> None:
    async with run.bot('bot-a') as a, run.bot('bot-b') as b:
        a.cogs_loaded = []
        await a.load_extension('live_extension')
        channel = b.channel('text-1')

        def replies(text: str) -> int:
            return sum(message.content == text for message in b.messages)

        for _ in range(3):
            await channel.send('live!twice')
        await run.until(lambda: a.command_errors, 'the third command to be refused')
        await run.until(lambda: replies('twice') == 2, 'the first two commands')
        error = a.command_errors.pop()
        run.expect(isinstance(error, commands.CommandOnCooldown), f'the error is the cooldown ({run.describe(error)})')

        await asyncio.gather(*(channel.send('live!one') for _ in range(3)))
        await run.until(lambda: replies('one') == 3, 'three commands that wait for each other')
        cog = a.get_cog('Live')
        run.expect(cog.most == 1, f'only one of them ran at a time ({cog.most} did)')

        cog.tick.start()
        await run.until(lambda: replies('tick') == 3, 'the loop to run 3 times')
        await run.until(lambda: not cog.tick.is_running(), 'the loop to end')

        await a.reload_extension('live_extension')
        run.expect(a.get_cog('Live') is not cog, 'reloading makes a new cog')
        await channel.send('live!twice')
        await run.until(lambda: replies('twice') == 3, 'the command after reloading')
        await a.unload_extension('live_extension')
        run.expect(a.cogs_loaded == ['loaded', 'unloaded'] * 2, f'the hooks ran in order ({a.cogs_loaded})')
        await channel.send('live!twice')
        await run.until(lambda: a.command_errors, 'the command to be unknown after unloading')
        run.expect(isinstance(a.command_errors.pop(), commands.CommandNotFound), 'the command is gone after unloading')

        # In the order in which Discord delivered them
        times = [message.info['timestamp'] for message in run.messages('MESSAGE_CREATE', bot='bot-a')]
        parsed = [datetime.datetime.fromisoformat(time) for time in times if time]
        back = sum(later < earlier for earlier, later in zip(parsed, parsed[1:]))
        run.assume('message-clock', not back, f'{back} of {len(parsed)} messages are older than the one before.')


class _Form(discord.ui.Modal, title='Live test'):
    text = discord.ui.TextInput(label='Anything', required=False)

    def __init__(self, used: Callable[[str], None]) -> None:
        super().__init__()
        self._used = used

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        await interaction.response.send_message('The form works.', ephemeral=True)
        self._used('Form')


@scenario(
    'interactive',
    'A person uses each button, the menu, the form and the commands once. Each of them is answered as it should be.',
    logins=(1, 0),
    seconds=120,
)
async def interactive(run: Run) -> None:
    async with run.bot('bot-a') as bot:
        rest, id = bot.account.rest, run.accounts['bot-a'].id
        path = f'/applications/{bot.application_id}/guilds/{run.server}/commands'
        if await rest('GET', path):
            raise Failed('the first bot already has commands in the test server, and syncing would replace them')
        used: Dict[str, int] = {}
        server = discord.Object(run.server)

        def use(name: str) -> None:
            used[name] = used.get(name, 0) + 1

        async def respond(interaction: discord.Interaction[Any]) -> str:
            """Respond without the library, which would not send a second response. Returns Discord's answer."""
            data = {'type': 4, 'data': {'content': 'too late', 'flags': 64}}
            try:
                await rest('POST', f'/interactions/{interaction.id}/{interaction.token}/callback', data)
            except RestError as exc:
                return str(exc.code)
            return 'success'

        async def answer(interaction: discord.Interaction[Any]) -> None:
            await interaction.response.send_message('Answered.', ephemeral=True)
            code = await respond(interaction)
            run.assume('second-response-40060', code == '40060', f'A second response at once: {code}.')
            await asyncio.sleep(4.0)
            code = await respond(interaction)
            run.note(f'A second response after 4 s: {code}.')
            run.assume('late-response', code in ('40060', '10062'), f'A second response after 4 s: {code}.')
            use('Answer')

        async def slow(interaction: discord.Interaction[Any]) -> None:
            await asyncio.sleep(4.0)
            try:
                await interaction.response.send_message('Too late.', ephemeral=True)
                code = 'success'
            except discord.HTTPException as exc:
                code = str(exc.code)
            run.note(f'A first response after 4 s: {code}.')
            run.assume('late-response', code == '10062', f'A first response after 4 s: {code}.')
            use('Slow')

        async def choose(interaction: discord.Interaction[Any]) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            first = await interaction.followup.send('The first follow-up.', wait=True)
            second = await interaction.followup.send('The second follow-up.', wait=True)
            private = [message.flags.ephemeral for message in (first, second)]
            run.assume(
                'deferred-visibility', private == [True, False], f'Private defer, two public follow-ups: private {private}.'
            )
            use('menu')

        async def form(interaction: discord.Interaction[Any]) -> None:
            await interaction.response.send_modal(_Form(use))

        view = discord.ui.View(timeout=None)
        for label, callback in (('Answer', answer), ('Slow', slow), ('Form', form)):
            _add(view, discord.ui.Button(label=label, custom_id=f'live-{label.lower()}'), callback)
        options = [discord.SelectOption(label=label) for label in ('one', 'two')]
        _add(view, discord.ui.Select(placeholder='Choose one', options=options, custom_id='live-menu'), choose)

        # Commands show up in every channel, but only administrators can use these
        @app_commands.command(name='live-answer', description='Live test')
        @app_commands.default_permissions(administrator=True)
        async def slash_answer(interaction: discord.Interaction[Any]) -> None:
            mark = run.mark()
            await interaction.response.send_message('Answered.')
            await interaction.edit_original_response(content='Answered and edited.')
            update = await run.message('MESSAGE_UPDATE', 'the update of the reply', since=mark, bot='bot-a', user=str(id))
            info = {key: update.info[key] for key in ('interaction', 'interaction_metadata')}
            run.assume('update-has-interaction', info['interaction'], f'The update has these fields: {info}.')
            use('/live-answer')

        errors: List[Exception] = []

        @app_commands.command(name='live-error', description='Live test')
        @app_commands.default_permissions(administrator=True)
        async def slash_error(interaction: discord.Interaction[Any]) -> None:
            raise RuntimeError('on purpose')

        @slash_error.error
        async def on_slash_error(interaction: discord.Interaction[Any], error: Exception) -> None:
            errors.append(error)
            await interaction.response.send_message('The error was handled.', ephemeral=True)
            use('/live-error')

        async def on_tree_error(interaction: discord.Interaction[Any], error: Exception) -> None:
            pass  # The command has a handler of its own

        bot.tree.on_error = on_tree_error
        created: List[Any] = []
        for command in (slash_answer, slash_error):
            bot.tree.add_command(command, guild=server)
        try:
            await finished(bot.tree.sync(guild=server), created.extend)
            await bot.channel('text-1').send('Live test', view=view)
            print(
                'In the test server, in text-1: press "Answer", "Slow" and "Form" (and send the form), choose something in '
                'the menu, and use /live-answer and /live-error.'
            )
            wanted = {'Answer', 'Slow', 'Form', 'menu', '/live-answer', '/live-error'}
            while not wanted <= set(used):
                await asyncio.sleep(0.1)
        finally:
            for command in created:
                await rest('DELETE', f'{path}/{command.id}')
        run.expect(len(errors) == used['/live-error'], 'the error handler ran once for each error')
        events = run.messages('INTERACTION_CREATE')
        twice = len(events) - len({event.info['interaction_id'] for event in events})
        run.note(f'{len(events)} interactions arrived, {twice} of them for the second time.')


def _add(view: discord.ui.View, item: Any, callback: Callable[[Any], Awaitable[None]]) -> None:
    item.callback = callback
    view.add_item(item)
