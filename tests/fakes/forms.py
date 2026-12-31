"""Discord REST request bodies shared by in-memory and socket test transports."""

import io
import json
import re
from email import policy
from email.parser import BytesHeaderParser
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode

import aiohttp

JSON = 'application/json'


def oversized(method, path, size):
    """Create Message limits the entire encoded request to 25 MiB."""
    return size > (25 << 20) and method == 'POST' and re.fullmatch(r'/channels/\d+/messages', path) is not None


def _parts(content_type, raw):
    # Parse only headers. A file labelled message/* or multipart/* is still opaque.
    parser = BytesHeaderParser(policy=cast(Any, policy.default))
    boundary = parser.parsebytes(b'Content-Type: ' + content_type.encode() + b'\r\n\r\n').get_boundary()
    if not boundary:
        raise ValueError('Missing multipart boundary')
    delimiter = rb'(?:\A|\r\n)--' + re.escape(boundary.encode('ascii')) + rb'(--)?[ \t]*(?:\r\n|\Z)'
    start = None
    for match in re.finditer(delimiter, raw):
        if start is not None:
            headers, separator, value = raw[start : match.start()].partition(b'\r\n\r\n')
            if not separator:
                raise ValueError('Missing multipart headers')
            yield parser.parsebytes(headers), value
            if match[1]:
                return
        elif match[1]:
            break
        start = match.end()
    raise ValueError('Invalid multipart body')


def decode(headers, raw):
    if not raw:
        return None, {}
    content_type = headers.get('Content-Type', '')
    mime = content_type.split(';')[0].strip().lower()
    if mime == JSON:
        return json.loads(raw.decode()), {}
    if mime == 'application/x-www-form-urlencoded':
        fields = dict(parse_qsl(raw.decode(), keep_blank_values=True))
        files = {}
    elif mime == 'multipart/form-data':
        fields, files = {}, {}
        for part, value in _parts(content_type, raw):
            try:
                name = part.get_param('name', header='Content-Disposition')
                filename = part.get_filename()
            except IndexError:  # The email package's answer to a cut-off parameter.
                raise ValueError('Invalid Content-Disposition') from None
            if not isinstance(name, str) or not name or part.get_content_disposition() != 'form-data':
                raise ValueError('Invalid Content-Disposition')
            match = re.fullmatch(r'files\[([0-9]+)\]', name)
            if match:
                if not filename or match[1] in files:
                    raise ValueError('Missing filename or duplicate field')
                files[match[1]] = (filename, value)
            elif name.startswith('files') or filename is not None or name in fields:
                raise ValueError('Invalid form field')
            else:
                fields[name] = value.decode()
        if 'payload_json' in fields:
            if len(fields) != 1:
                raise ValueError('Conflicting payload_json and fields')
            return json.loads(fields['payload_json']), files
    else:
        raise ValueError('Invalid Content-Type')
    for key in (
        'tts',
        'flags',
        'embeds',
        'attachments',
        'allowed_mentions',
        'components',
        'enforce_nonce',
        'poll',
        'message_reference',
        'sticker_ids',
        'type',
        'data',
    ):
        if key in fields:
            fields[key] = json.loads(fields[key])
    return fields, files


async def encode(headers, data):
    if data is None:
        return b''
    if isinstance(data, str):
        return data.encode()
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if not isinstance(data, aiohttp.FormData):
        headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
        return urlencode(data, doseq=True).encode()
    payload = data()
    headers.setdefault('Content-Type', payload.headers['Content-Type'])
    buffer = io.BytesIO()

    class Writer:
        async def write(self, data):
            buffer.write(data)

    await payload.write(cast(Any, Writer()))
    return buffer.getvalue()
