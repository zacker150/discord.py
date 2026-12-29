"""How often two of the races happen by themselves, with no thread held at a chosen point. Prints counts; asserts nothing."""

import logging
import shutil
import sys
import threading

import discord
from harness import Rig, Source, until


def forgotten_songs(trials):
    """Pause, then stop, with an after callback that plays the next song."""
    forgotten = 0
    for _ in range(trials):
        rig = Rig()
        started = threading.Event()

        def after(error):
            rig.vc.play(Source())
            started.set()

        rig.vc.play(Source(), after=after)
        until(lambda: rig.sent)
        rig.vc.pause()
        until(lambda: len(rig.sent) >= 5)
        old = rig.vc._player
        rig.vc.stop()
        started.wait(20)
        old.join(20)
        forgotten += rig.vc._player is None
        rig.close()
    print(f'UnlockedSlot: stop() on a paused player forgot the next song in {forgotten} of {trials} runs')


def unreported_failures(trials, ffmpeg):
    """A real ffmpeg given a file that does not exist."""
    missed = 0
    for _ in range(trials):
        source = discord.FFmpegPCMAudio('no-such-file.mp3', executable=ffmpeg)
        while source.read():
            pass
        missed += source._current_error is None
        source.cleanup()
    print(f'ExitRace: a failed ffmpeg was taken for a normal end in {missed} of {trials} runs on {sys.platform}')


if __name__ == '__main__':
    logging.disable()
    forgotten_songs(50)
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg:
        unreported_failures(50, ffmpeg)
