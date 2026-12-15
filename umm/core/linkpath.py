"""How a link plug-in (umm_link) reaches the router's link connections.

The router trusts what arrives on its link connections: the control one is
the only place AttachFacts (a proven identity) is accepted.  So only this
user may open them.

- Linux and macOS: two owner-only Unix sockets in the router's link folder,
  link.sock (devices the plug-in relays) and link-control.sock (the plug-in).
- Windows, which has no Unix sockets in Python (or anywhere, with
  UMM_LINK_LOOPBACK=1, for testing): two TCP ports on 127.0.0.1.  The router
  writes their numbers and a random token to link.json in the link folder,
  readable by this user only.  A connection must send the token and a
  newline before anything else, or the router closes it.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import sys
from typing import Tuple

LINK_SOCKET = 'link.sock'
LINK_CONTROL_SOCKET = 'link-control.sock'
LINK_FILE = 'link.json'
TOKEN_BYTES = 32                       # 64 hex characters on the wire
SOCKETS = {'link': LINK_SOCKET, 'control': LINK_CONTROL_SOCKET}


def loopback() -> bool:
    """True when the link uses 127.0.0.1 ports and a token, not Unix sockets."""
    return (sys.platform == 'win32' or not hasattr(socket, 'AF_UNIX')
            or os.environ.get('UMM_LINK_LOOPBACK') == '1')


def new_token() -> str:
    return secrets.token_hex(TOKEN_BYTES)


def write_info(link_dir: str, link_port: int, control_port: int, token: str) -> str:
    """Write link.json (ports and token), private to this user; its path."""
    from .private import make_private
    path = os.path.join(link_dir, LINK_FILE)
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as f:
        json.dump({'link': link_port, 'control': control_port, 'token': token}, f)
    make_private(tmp)
    os.replace(tmp, path)
    return path


def read_info(link_dir: str) -> dict:
    """The router's link.json; OSError if the router has not written one."""
    path = os.path.join(link_dir, LINK_FILE)
    try:
        with open(path, encoding='ascii') as f:
            info = json.load(f)
        return {'link': int(info['link']), 'control': int(info['control']),
                'token': str(info['token'])}
    except FileNotFoundError:
        raise OSError(f"no {LINK_FILE} in {link_dir}: is the router running?")
    except (ValueError, KeyError, TypeError) as exc:
        raise OSError(f"{path} is not readable: {exc}")


def where(link_dir: str, which: str) -> str:
    """Words for logs: the socket path, or 127.0.0.1:port."""
    if not loopback():
        return os.path.join(link_dir, SOCKETS[which])
    try:
        return f"127.0.0.1:{read_info(link_dir)[which]} (link token)"
    except OSError:
        return f"the link in {link_dir}"


def connect_sync(link_dir: str, which: str, timeout: float = 10) -> socket.socket:
    """A connected socket to the router's link ('link') or control
    ('control') connection, the token already sent when there is one."""
    if not loopback():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(os.path.join(link_dir, SOCKETS[which]))
        return s
    info = read_info(link_dir)
    s = socket.create_connection(('127.0.0.1', info[which]), timeout=timeout)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.sendall(info['token'].encode('ascii') + b'\n')
    return s


async def open_async(link_dir: str, which: str
                     ) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """As connect_sync, for asyncio: (reader, writer)."""
    if not loopback():
        return await asyncio.open_unix_connection(os.path.join(link_dir, SOCKETS[which]))
    info = read_info(link_dir)
    reader, writer = await asyncio.open_connection('127.0.0.1', info[which])
    writer.write(info['token'].encode('ascii') + b'\n')
    await writer.drain()
    return reader, writer
