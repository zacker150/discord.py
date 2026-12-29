"""StaleChannel: a move whose voice server event comes first leaves the bot's channel, and so its group id, behind."""

import asyncio

from fake_discord import ALICE, Discord, Mls, Peer, found, until


async def main():
    discord = Discord()
    await discord.connect()
    discord.state_first = False
    move = asyncio.ensure_future(discord.bot.move_to(discord.channel(200), timeout=3))
    await asyncio.sleep(0.05)
    await discord.voice.close(4014)  # Discord closes the old channel's websocket.
    await move
    assert await until(lambda: len(discord.connections) == 2 and discord.voice.key_packages())
    voice, mls = discord.voice, Mls(200)
    alice = Peer(mls, ALICE, 200)
    voice.send(25, mls.sender)

    rounds = 5
    proposals = mls.add(0, voice.key_packages()[-1])
    for i in range(rounds):
        result = alice.commit(proposals)
        alice.enter(commit=result.commit)
        voice.send(30, bytes([0, i + 1]) + result.welcome)
        assert await until(lambda: len(voice.key_packages()) > i + 1 or voice.count(23))
        if voice.count(23):
            break
        alice.commit(mls.remove(i + 1, 1))
        proposals = mls.add(i + 1, voice.key_packages()[-1])
    session = discord.state.dave_session
    found(
        'StaleChannel',
        discord.bot.channel.id == 100 and session.channel_id == 100,
        f'moved to 200, connected={discord.bot.is_connected()}, bot.channel={discord.bot.channel.id}, '
        f'group id={session.channel_id}, refused welcomes={voice.count(31)}, acks={voice.count(23)}',
    )


asyncio.run(main())
