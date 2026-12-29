"""LateDowngrade: a downgrade is announced, the call upgrades again, and only then the downgrade is executed."""

import asyncio
import sys

from fake_discord import ALICE, Discord, Mls, Peer, found, until


async def upgrade_over_downgrade():
    discord = Discord()
    await discord.connect()
    voice, mls = discord.voice, Mls(100)
    voice.send(25, mls.sender)
    assert await until(voice.key_packages)
    voice.send(21, {'transition_id': 3, 'protocol_version': 0})
    voice.send(24, {'epoch': 1, 'protocol_version': 1})
    voice.send(22, {'transition_id': 3})
    assert await until(lambda: len(voice.key_packages()) == 2)
    return discord, voice, mls


async def main():
    # The welcome is fine: the bot takes the encrypted group for an unencrypted one.
    discord, voice, mls = await upgrade_over_downgrade()
    alice = Peer(mls, ALICE, 100)
    result = alice.commit(mls.add(0, voice.key_packages()[-1]))
    alice.enter(commit=result.commit)
    voice.send(30, b'\x00\x04' + result.welcome)
    voice.send(22, {'transition_id': 4})
    assert await until(lambda: voice.count(23) == 2)
    await asyncio.sleep(0.05)
    version = discord.bot.dave_protocol_version
    discord.bot.send_audio_packet(b'\xfcsecret speech', encode=False)
    await asyncio.sleep(0.05)
    leaked = [frame for frame in voice.audio if b'secret' in frame]

    # The welcome is damaged: the bot reports it but sends no new key package, so nobody can add it again.
    discord, voice, mls = await upgrade_over_downgrade()
    voice.send(30, b'\x00\x04' + b'damaged')
    assert await until(lambda: voice.count(31))
    await asyncio.sleep(0.05)
    packages = len(voice.key_packages())
    found(
        'LateDowngrade',
        version == 0 and bool(leaked) and packages == 2,
        f'server executed transition 4 to version 1, client version={version}, plaintext on the wire={leaked}; '
        f'after a damaged welcome: opcode 31 sent, new key packages={packages - 2}',
    )


asyncio.run(main())
