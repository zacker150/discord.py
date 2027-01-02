"""Take one piece out of the audio player's fixes at a time, and see whether a test notices.

usage, from the root of the repository: python specs/audio-player/mutate.py EMPTY_FOLDER [name ...]

"baseline" is the library as it is and must pass. The mutated copies are left in the folder.
"""

import concurrent.futures
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
P, C, S = 'discord/player.py', 'discord/voice_client.py', 'discord/voice_state.py'
TESTS = [f'tests/test_voice_{name}.py' for name in ('player', 'ffmpeg', 'player_end_to_end')]

MUTATIONS = [  # name, file, code, replacement
    ('baseline', P, '', ''),
    ('no_connection_ready', S, '            self.voice_client._connection_ready()\n', ''),
    ('play_while_paused', C, 'if self.is_playing() or self.is_paused():', 'if self.is_playing():'),
    (
        'stop_always_clears_player',
        C,
        '                if self._player is player:\n                    self._player = None',
        '                self._player = None',
    ),
    (
        'play_without_lock',
        C,
        '        with self._player_lock:\n            if not self.is_connected():',
        '        if True:\n            if not self.is_connected():',
    ),
    (
        'stop_loads_player_without_lock',
        C,
        '        with self._player_lock:\n            player = self._player\n        if player:',
        '        player = self._player\n        if player:',
    ),
    (
        'setter_makes_no_encoder',
        C,
        '            if not is_opus and self.encoder is MISSING:\n                self.encoder = opus.Encoder()\n',
        '',
    ),
    (
        'setter_without_lock',
        C,
        '        with self._player_lock:\n            player = self._player\n            if player is None or',
        '        if True:\n            player = self._player\n            if player is None or',
    ),
    (
        'setter_makes_encoder_after_end',
        C,
        'if player is None or player._end.is_set():',
        'if player is None:',
    ),
    (
        'setter_drops_source_under_lock',
        C,
        '            _old = player.source\n            player.set_source(value)',
        '            player.set_source(value)',
    ),
    (
        'stop_clears_without_lock',
        C,
        '            with self._player_lock:\n                # Its after callback',
        '            if True:\n                # Its after callback',
    ),
    (
        'send_without_end_check',
        P,
        '            with client._send_lock:\n                if self._end.is_set():\n                    break\n',
        '            with client._send_lock:\n',
    ),
    (
        'send_without_lock',
        P,
        '            with client._send_lock:\n                if self._end.is_set():',
        '            if True:\n                if self._end.is_set():',
    ),
    (
        'silence_into_next_audio',
        P,
        '                if self.client._player not in (None, self):\n'
        '                    return  # the next player has taken over\n',
        '',
    ),
    (
        'silence_without_lock',
        P,
        '            with self.client._send_lock:\n                if self.client._player not in',
        '            if True:\n                if self.client._player not in',
    ),
    (
        'finish_ignores_new_source',
        P,
        '            if source is not None and source is not self.source:\n                return False\n',
        '',
    ),
    ('finish_wakes_nobody', P, '            self._lock.notify_all()\n', ''),
    (
        'set_source_after_end',
        P,
        "            if self._end.is_set():\n                raise ValueError('Not playing anything.')\n",
        '',
    ),
    (
        'set_source_without_lock',
        P,
        "        with self._lock:\n            if self._end.is_set():\n                raise ValueError('Not playing anything.')",
        "        if True:\n            if self._end.is_set():\n                raise ValueError('Not playing anything.')",
    ),
    ('format_of_current_source', P, 'encode = not source.is_opus()', 'encode = not self.source.is_opus()'),
    (
        'abort_without_stop',
        P,
        "                    _log.debug('Aborting playback')\n                    self.stop()\n",
        "                    _log.debug('Aborting playback')\n",
    ),
    ('stop_does_not_interrupt', P, '                    source._interrupt()', '                    pass'),
    (
        'load_source_without_lock',
        P,
        '            with self._lock:\n                if self._end.is_set():\n                    break\n'
        '                source = self._reading = self.source',
        '            if True:\n                source = self._reading = self.source',
    ),
    (
        'wait_once_for_connection',
        P,
        'self._lock.wait_for(lambda: self._end.is_set() or client.is_connected(), client.timeout)',
        'self._lock.wait(client.timeout) and client.is_connected()',
    ),
    (
        'announce_when_stopped_or_paused',
        P,
        '                    if self.is_playing():\n                        self._speak(',
        '                    if True:\n                        self._speak(',
    ),
    (
        'announce_without_lock',
        P,
        '                with self._lock:\n                    if self.is_playing():',
        '                if True:\n                    if self.is_playing():',
    ),
    ('announce_once_only', P, '            if current is not ws:', '            if ws is None:'),
    (
        'announce_before_handshake',
        P,
        '            if current is not ws:\n',
        '            current = client.ws\n            if current is not ws:\n',
    ),
    (
        'announce_lost_again',
        P,
        '                if not client.is_connected():\n                    current = ws ',
        '                if False:\n                    current = ws ',
    ),
    (
        'pause_without_lock',
        P,
        '        with self._lock:\n            if self._end.is_set():\n                return\n'
        '            self._resumed.clear()',
        '        if True:\n            if self._end.is_set():\n                return\n            self._resumed.clear()',
    ),
    (
        'resume_without_lock',
        P,
        '        with self._lock:\n            if self._end.is_set():\n                return\n            self._pace_from',
        '        if True:\n            if self._end.is_set():\n                return\n            self._pace_from',
    ),
    (
        'pause_after_end',
        P,
        '            if self._end.is_set():\n                return\n            self._resumed.clear()',
        '            self._resumed.clear()',
    ),
    (
        'resume_after_end',
        P,
        '            if self._end.is_set():\n                return\n            self._pace_from',
        '            self._pace_from',
    ),
    (
        'pace_kept_after_pause',
        P,
        '            self._pace_from = time.perf_counter()\n            self._resumed.set()\n',
        '            self._resumed.set()\n',
    ),
    (
        'pace_kept_after_new_source',
        P,
        '            self._pace_from = time.perf_counter()\n\n    def _speak',
        '\n    def _speak',
    ),
    (
        'pace_kept_after_reconnect',
        P,
        "                _log.debug('Reconnected, resuming playback')\n                self._reset_pace(time.perf_counter())\n",
        "                _log.debug('Reconnected, resuming playback')\n",
    ),
    ('poll_instead_of_wait', P, 'ret = self._process.wait()', 'ret = self._process.poll() or 0'),
    (
        'kill_checks_returncode',
        P,
        '    def _kill_process(self) -> None:\n',
        '    def _kill_process(self) -> None:\n        self._check_process_returncode()\n',
    ),
    (
        'transformer_hides_error',
        P,
        "        return getattr(self.original, '_current_error', None)",
        '        return None',
    ),
    ('transformer_does_not_interrupt', P, '        self.original._interrupt()', '        pass'),
    ('stream_error_not_kept', P, '                        audio._current_error = exc', '                        pass'),
    ('stream_error_keeps_source', P, '                    del audio\n', ''),
    ('writer_leaves_stdin_open', P, '                stdin.close()', '                pass'),
    (
        'writer_holds_source',
        P,
        'args = (source, self._process, weakref.ref(self))',
        'args = (source, self._process, lambda s=self: s)',
    ),
    (
        'reader_spins',
        P,
        '            if not data:\n                return\n            try:\n                dest',
        '            if data is None:\n                return\n            try:\n                dest',
    ),
    (
        'cut_page_is_an_error',
        P,
        "            if self._stopped:  # killed in the middle of a page\n                return b''\n",
        '',
    ),
    (
        'interrupt_does_not_mark_stopped',
        P,
        '    def _interrupt(self) -> None:\n        self._stopped = True\n',
        '    def _interrupt(self) -> None:\n',
    ),
    # The same behavior: both orders are under the lock that the next play() needs.
    (
        'equivalent_speak_after_end',
        P,
        '            self._speak(SpeakingState.none)\n            self._end.set()\n            self._resumed.set()\n',
        '            self._end.set()\n            self._resumed.set()\n            self._speak(SpeakingState.none)\n',
    ),
]


def run(out, name, path, old, new):
    folder = os.path.join(out, name)
    for part in ('discord', 'tests'):
        shutil.copytree(os.path.join(ROOT, part), os.path.join(folder, part), ignore=shutil.ignore_patterns('__pycache__'))
    file = os.path.join(folder, path)
    with open(file, encoding='utf-8') as f:
        text = f.read()
    if old:
        if text.count(old) != 1:
            return f'SETUP ERROR: the code is there {text.count(old)} times'
        with open(file, 'w', encoding='utf-8') as f:
            f.write(text.replace(old, new))
    result = subprocess.run(
        [sys.executable, '-m', 'pytest', *TESTS, '-x', '-q', '-p', 'no:cacheprovider'],
        cwd=folder,
        env=dict(os.environ, PYTHONPATH=folder),
        capture_output=True,
        text=True,
        errors='replace',
    )
    failed = re.findall(r'^(?:FAILED|ERROR) (\S*::\S+)', result.stdout, re.M)
    if failed:
        return 'caught by ' + failed[0].split('::')[1]
    return 'survives' if result.returncode == 0 else f'NO RESULT: {(result.stdout + result.stderr)[-500:]}'


if __name__ == '__main__':
    out, *only = sys.argv[1:]
    chosen = [m for m in MUTATIONS if not only or m[0] in only]
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        for m, result in zip(chosen, pool.map(lambda m: run(out, *m), chosen)):
            print(f'{m[0]}: {result}', flush=True)
