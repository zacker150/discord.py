"""KeyPackageChase: one damaged welcome, and the client and the server keep missing each other's key packages.

The server follows the protocol text: opcode 31 makes the bot pending, a key package gets it proposed (with a removal of
its old leaf if it has one), the others' commit follows `commit` seconds later, and only the newest key package it knows
is used. After a welcome, Bob joins, so proposals and a commit are on their way when the bot reports the damage. The text
says a member processes every valid proposal it receives; the bot is no longer a member when these arrive.
`replace` says what it does with a key package that comes while a proposal is waiting for its commit; the text
allows both: revoke the proposal, or finish the commit first. Frames take `LATENCY` seconds each way.

usage: key_package_chase.py [commit time as a multiple of the latency] [revoke|finish]
"""

import asyncio
import sys

from fake_discord import ALICE, BOB, Discord, Mls, Peer, found, until

LATENCY = 0.05
SECONDS = 6


class Room:
    def __init__(self, voice, mls, commit, replace):
        self.voice, self.mls, self.commit_time, self.replace = voice, mls, commit, replace
        self.alice = Peer(mls, ALICE, 100)
        self.package, self.leaf, self.busy, self.again = None, None, None, False
        self.epoch, self.transition, self.read, self.welcomes = 0, 0, 0, 0
        self.log = []

    def later(self, delay, call, *args):
        return asyncio.get_running_loop().call_later(delay, call, *args)

    def to_bot(self, op, data):
        self.later(LATENCY, self.voice.send, op, data)

    async def serve(self):
        while True:
            for frame in self.voice.sent[self.read :]:
                self.read += 1
                self.later(LATENCY, self.receive, frame)
            await asyncio.sleep(0.001)

    def receive(self, frame):
        if isinstance(frame, dict) and frame['op'] == 31:
            self.package = None
        elif isinstance(frame, tuple) and frame[0] == 26:
            self.package = frame[1]
            if self.busy and self.replace == 'finish':
                self.again = True
            else:
                if self.busy:
                    self.busy.cancel()
                self.busy = self.later(self.commit_time, self.add_bot, frame[1])

    def commit(self, *proposals):
        result = self.alice.commit(self.mls.batch(*proposals))
        self.alice.enter(commit=result.commit)
        self.epoch += 1
        self.transition += 1
        return result

    def add_bot(self, package, damage=False):
        remove = [self.mls.remove(self.epoch, self.leaf)] if self.leaf else []
        welcome = self.commit(*remove, self.mls.add(self.epoch, package)).welcome
        self.leaf, self.busy = 1, None
        if package == self.package:
            self.package = None
        self.to_bot(30, self.transition.to_bytes(2, 'big') + (welcome[:-1] if damage else welcome))
        self.welcomes += 1
        self.execute(self.transition)
        if self.again and self.package:
            self.again, self.busy = False, self.later(self.commit_time, self.add_bot, self.package)

    def execute(self, transition):
        self.later(4 * LATENCY, self.to_bot, 22, {'transition_id': transition})

    def bob_joins(self):
        proposals = self.mls.batch(self.mls.add(self.epoch, Peer(self.mls, BOB, 100).dave.get_serialized_key_package()))
        self.to_bot(27, proposals)
        self.busy = self.later(self.commit_time, self.bob_joined, proposals)

    def bob_joined(self, proposals):
        self.busy = None
        result = self.alice.commit(proposals)
        self.alice.enter(commit=result.commit)
        self.epoch += 1
        self.transition += 1
        self.to_bot(29, self.transition.to_bytes(2, 'big') + result.commit)
        self.execute(self.transition)
        if self.again and self.package:
            self.again, self.busy = False, self.later(self.commit_time, self.add_bot, self.package)


async def main():
    ratio, replace = float(sys.argv[1]) if sys.argv[1:] else 1.0, sys.argv[2] if sys.argv[2:] else 'finish'
    discord = Discord()
    await discord.connect()
    voice = discord.voice
    room = Room(voice, Mls(100), ratio * LATENCY, replace)
    voice.send(25, room.mls.sender)
    assert await until(voice.key_packages)
    room.read = len(voice.sent)

    # The one fault: another member made a welcome the bot can't use. The server can't check welcomes.
    room.add_bot(voice.key_packages()[0], damage=True)
    room.bob_joins()
    server = asyncio.ensure_future(room.serve())
    session = discord.state.dave_session
    joined = await until(lambda: voice.count(23) and session.epoch == room.epoch, SECONDS)
    server.cancel()
    found(
        'KeyPackageChase',
        not joined,
        f'commit={ratio:g}x latency, {replace}: {SECONDS} s after one damaged welcome joined={joined}, '
        f'welcomes={room.welcomes}, refused={voice.count(31)}, key packages={len(voice.key_packages())}',
    )


asyncio.run(main())
