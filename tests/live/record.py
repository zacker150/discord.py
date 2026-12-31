"""What the program writes: traces and output without tokens, IDs, names, addresses or paths."""

from __future__ import annotations

import datetime
import io
import json
import re
import threading
import time
from typing import Any, Dict, Optional, TextIO

TOKEN = re.compile(r'[\w-]{18,}\.[\w-]{5,}\.[\w-]{25,}')
SECRET_URL = re.compile(r'/(webhooks|interactions)/[^/\s"\']+/[\w-]+')
HEX = re.compile(r'(?<![0-9a-zA-Z])[0-9a-f]{32}(?![0-9a-zA-Z])')
ID = re.compile(r'(?<![\d.])\d{15,20}(?!\d)')
IP = re.compile(r'(?<![\d.])(?!127\.0\.0\.1(?!\d))\d{1,3}(?:\.\d{1,3}){3}(?![\d.])')
EMAIL = re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+')
NAME = re.compile(r'\b((?:global_|display_)?name|nick|username)=(\'[^\']*\'|"[^"]*")')
FILE = re.compile(r'File "[^"]*?([^"/\\]+)"')
PATH = re.compile(r'(?:(?<![A-Za-z])[A-Za-z]:[\\/]|/(?:home|Users|root|tmp|mnt|opt|var)/)[^\s"\':<>|]*')


class Privacy:
    """Knows what is private, and replaces it in any text or data."""

    def __init__(self) -> None:
        self._secrets: Dict[str, str] = {}
        self._names: Dict[str, str] = {}

    def secret(self, text: Optional[str], name: str = '<secret>') -> None:
        """This text must never be written."""
        if text:
            self._secrets[text] = name

    def token(self, token: str) -> None:
        self.secret(token, '<token>')
        # The parts alone are private too: the first is the bot's ID, the last is what makes the token valid.
        for part in token.split('.'):
            if len(part) > 15:
                self.secret(part, '<token>')

    def name(self, id: Any, name: str) -> None:
        """From now on this ID, or the address of a voice server, is written as this name."""
        self._names[str(id)] = name

    def names(self, prefix: str) -> int:
        """How many names there are that begin like this."""
        return sum(name.startswith(prefix) for name in self._names.values())

    def short(self, id: Any) -> str:
        """The name of an ID. One that has no name yet gets a number."""
        if str(id) not in self._names:
            self.name(id, f'id-{self.names("id-") + 1}')
        return self._names[str(id)]

    def text(self, text: str) -> str:
        for secret in sorted(list(self._secrets), key=len, reverse=True):
            text = text.replace(secret, self._secrets[secret])
        text = TOKEN.sub('<token>', text)
        text = SECRET_URL.sub(r'/\1/<secret>', text)
        text = HEX.sub('<secret>', text)
        for host in [name for name in list(self._names) if '.' in name]:
            text = text.replace(host, self._names[host])
        text = ID.sub(lambda match: self.short(match[0]), text)
        text = EMAIL.sub('<email>', text)
        text = IP.sub('<ip>', text)
        text = NAME.sub(r'\1=<name>', text)
        text = FILE.sub(r'File "\1"', text)
        return PATH.sub('<path>', text)

    def data(self, data: Any) -> Any:
        """The same for data that will be written as JSON."""
        if isinstance(data, dict):
            return {self.text(str(key)): self.data(value) for key, value in data.items()}
        if isinstance(data, (list, tuple, set)):
            return [self.data(value) for value in data]
        if data is None or isinstance(data, (bool, float)):
            return data
        if isinstance(data, int):
            return self.short(data) if len(str(abs(data))) >= 15 else data
        return self.text(str(data))


class CleanStream(io.TextIOBase):
    """Stands in for sys.stdout and sys.stderr. It writes whole lines only, so that a secret can't come in two parts."""

    def __init__(self, stream: TextIO, privacy: Privacy) -> None:
        self._stream = stream
        self._privacy = privacy
        self._rest = ''
        self._lock = threading.RLock()

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        with self._lock:
            *lines, self._rest = (self._rest + text).split('\n')
            for line in lines:
                self._stream.write(self._privacy.text(line) + '\n')
            if lines:
                self._stream.flush()
        return len(text)

    def finish(self) -> None:
        """Write a last line that has no end."""
        with self._lock:
            if self._rest:
                self.write('\n')


class Trace:
    """The events of one scenario, one JSON object per line."""

    def __init__(self, file: TextIO, privacy: Privacy) -> None:
        self._file = file
        self._privacy = privacy
        self._start = time.perf_counter()

    def write(self, what: str, **fields: Any) -> None:
        if self._file.closed:
            return
        now = datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S.%f')[:-3]
        after = round(time.perf_counter() - self._start, 4)
        fields = {key: value for key, value in fields.items() if value is not None}
        self._file.write(json.dumps({'utc': now, 'after': after, 'what': what, **self._privacy.data(fields)}) + '\n')

    def close(self) -> None:
        self._file.close()
