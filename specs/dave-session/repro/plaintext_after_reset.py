"""PlaintextAfterReset: a frame the player already picked up goes out without DAVE when the bot is moved.

The player checks `is_connected()`, then takes `dave_lock` to encrypt. `source.is_opus()` runs between the two, so the
source holds the player's thread there until the move has reset the DAVE state.
"""

import asyncio
import threading

from fake_discord import Discord, found, until

from discord.player import AudioSource


class Source(AudioSource):
    def __init__(self):
        self.hold, self.held, self.go = False, threading.Event(), threading.Event()

    def read(self):
        return b'\xfcsecret speech'

    def is_opus(self):
        if self.hold:
            self.held.set()
            self.go.wait(3)
            self.hold = False
        return True


async def main():
    discord = Discord()
    await discord.connect()
    old = discord.voice
    source = Source()
    discord.bot.play(source)
    await asyncio.sleep(0.1)
    before = [frame for frame in old.audio if b'secret' in frame]

    source.hold = True
    assert await until(source.held.is_set)
    # Let the new server take its time, as a real one does.
    discord.on_connect = lambda voice: None
    await discord.placed_in(200)
    assert await until(lambda: len(discord.connections) == 2)
    version = discord.bot.dave_protocol_version
    source.go.set()
    await asyncio.sleep(0.2)
    leaked = [frame for frame in old.audio if b'secret' in frame]
    connected = discord.bot.is_connected()
    discord.bot.stop()
    found(
        'PlaintextAfterReset',
        not before and bool(leaked),
        f'both servers require DAVE; before the move {len(before)} plaintext frames, after the reset (version={version}, '
        f'connected={connected}) the old server got {leaked}',
    )


asyncio.run(main())
