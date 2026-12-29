"""PlaintextAfterReset without help: how many moves leak a frame when nothing holds the player's thread.

A PCM source, so the player encodes between its check and `dave_lock`, as it does for most sources.
"""

import asyncio
import os

from fake_discord import Discord, until

from discord.player import AudioSource

MOVES = 400


class Noise(AudioSource):
    def read(self):
        return os.urandom(3840)


async def main():
    discord = Discord()
    await discord.connect()
    discord.bot.play(Noise())
    leaks = 0
    for i in range(MOVES):
        await asyncio.sleep(0.02 + (i * 7 % 20) / 1000)
        count = len(discord.connections)
        await discord.placed_in(200 + i % 2)
        assert await until(lambda: len(discord.connections) > count and discord.bot.is_connected())
    await asyncio.sleep(0.1)
    # DAVE frames never leave here: the bot isn't in a group. Whatever arrived is plaintext; 3 bytes is the silence frame.
    leaks = sum(len(frame) > 3 for voice in discord.connections for frame in voice.audio)
    discord.bot.stop()
    print(f'{leaks} plaintext frames in {MOVES} moves while playing')


asyncio.run(main())
