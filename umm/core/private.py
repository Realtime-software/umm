"""Files and folders only this user may use.

On Linux and macOS that is the file mode: 600 for a file, 700 for a folder.
On Windows modes mean nothing, so the file's access list is set instead:
inheritance removed, and full control for this user and SYSTEM only.

    make_private(path)                  # a key file, a token, a password hash
    make_private(path, directory=True)  # keys/, the link folder
    others_can(path)                    # what anyone else may do: '', 'read', 'write'

Windows access lists are read in SDDL (icacls /save), whose accounts are
SIDs and two-letter codes, so the check does not depend on the language
Windows is set to.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from functools import lru_cache
from typing import List, Optional, Tuple

WINDOWS = sys.platform == 'win32'

# Accounts that may always hold a private file on Windows: SYSTEM and the
# administrators (who can take any file anyway), as SDDL codes and SIDs.
_TRUSTED = {'SY', 'BA', 'OW', 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4'}

# SDDL access-right codes and the mask bits they stand for.
_RIGHTS = {
    'GA': 0x10000000, 'GR': 0x80000000, 'GW': 0x40000000, 'GX': 0x20000000,
    'FA': 0x001F01FF, 'FR': 0x00120089, 'FW': 0x00120116, 'FX': 0x001200A0,
    'RC': 0x00020000, 'SD': 0x00010000, 'WD': 0x00040000, 'WO': 0x00080000,
    'CC': 0x1, 'DC': 0x2, 'LC': 0x4, 'SW': 0x8, 'RP': 0x10, 'WP': 0x20,
    'DT': 0x40, 'LO': 0x80, 'CR': 0x100,
    'KA': 0x000F003F, 'KR': 0x00020019, 'KW': 0x00020006, 'KX': 0x00020019,
}
_READ = 0x1 | 0x80000000 | 0x10000000                    # read data, generic read/all
_WRITE = (0x2 | 0x4 | 0x40000000 | 0x10000000            # write/append, generic write/all
          | 0x00040000 | 0x00080000)                      # change permissions or owner


@lru_cache(maxsize=1)
def my_sid() -> str:
    """This user's SID, from whoami (Windows only)."""
    out = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True,
                         text=True, check=True).stdout.strip()
    return out.rsplit(',', 1)[-1].strip().strip('"')


def make_private(path, directory: bool = False) -> None:
    """Let only this user (and SYSTEM, on Windows) read or change path."""
    path = str(path)
    if not WINDOWS:
        os.chmod(path, 0o700 if directory else 0o600)
        return
    grant = '(OI)(CI)(F)' if directory else '(F)'
    r = subprocess.run(['icacls', path, '/inheritance:r',
                        '/grant:r', f'*{my_sid()}:{grant}',
                        '/grant:r', f'*S-1-5-18:{grant}'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise OSError(f"could not make {path} private: "
                      f"{(r.stdout + r.stderr).strip() or 'icacls failed'}")


def _mask(rights: str) -> int:
    if rights.lower().startswith('0x'):
        return int(rights, 16)
    mask = 0
    for i in range(0, len(rights) - 1, 2):
        mask |= _RIGHTS.get(rights[i:i + 2], 0)
    return mask


def parse_sddl(sddl: str) -> List[Tuple[str, str, int]]:
    """The allow and deny entries of an SDDL string's access list, as
    (kind, account, mask): kind 'A' or 'D'.  Entries that only pass to what
    is inside a folder (inherit-only) are left out: they do not apply to it."""
    dacl = sddl.split('D:', 1)[-1].split('S:', 1)[0]
    out = []
    for ace in dacl.split('(')[1:]:
        parts = ace.split(')', 1)[0].split(';')
        if len(parts) < 6:
            continue
        kind, flags, rights, account = parts[0], parts[1], parts[2], parts[5]
        if kind not in ('A', 'D') or 'IO' in flags:
            continue
        out.append((kind, account, _mask(rights)))
    return out


def judge(entries: List[Tuple[str, str, int]], me: str) -> str:
    """'write', 'read' or '' — the most that accounts other than me and the
    trusted ones are allowed.  Deny entries are not weighed: an allow to
    Everyone with a deny to one user still lets the rest in."""
    worst = ''
    for kind, account, mask in entries:
        if kind != 'A' or account == me or account in _TRUSTED:
            continue
        if mask & _WRITE:
            return 'write'
        if mask & _READ:
            worst = 'read'
    return worst


def _sddl(path: str) -> Optional[str]:
    fd, tmp = tempfile.mkstemp(prefix='umm-acl-')
    os.close(fd)
    try:
        r = subprocess.run(['icacls', path, '/save', tmp], capture_output=True, text=True)
        if r.returncode != 0:
            return None
        with open(tmp, 'rb') as f:
            data = f.read()
        text = data.decode('utf-16-le', errors='replace').lstrip('﻿')
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return lines[1] if len(lines) > 1 else None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def others_can(path) -> str:
    """What users other than this one may do with path: 'write', 'read' or ''."""
    path = str(path)
    if not WINDOWS:
        mode = os.stat(path).st_mode & 0o777
        if mode & 0o022:
            return 'write'
        return 'read' if mode & 0o044 else ''
    sddl = _sddl(path)
    if sddl is None:
        return ''
    return judge(parse_sddl(sddl), my_sid())


def fix_hint(path, directory: bool = False) -> str:
    """The command that makes path private, for a warning."""
    if not WINDOWS:
        return f"chmod {'700' if directory else '600'} {path}"
    grant = '(OI)(CI)F' if directory else 'F'
    return f'icacls "{path}" /inheritance:r /grant:r "%USERNAME%:{grant}"'
