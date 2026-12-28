"""Secure connections (https, mail) from a Python that has no certificates.

Python from python.org on a Mac comes without the list of authorities it
checks servers against, until its "Install Certificates" is run: until then
every https or mail connection fails.  use_certificates() has it use the list
that comes with pip, or the system's own."""

import os
import ssl


def use_certificates() -> str:
    """Call before the first connection.  Returns the file now used, or ''
    when Python has its own (or the user chose one): nothing is changed."""
    if os.environ.get('SSL_CERT_FILE') or os.environ.get('SSL_CERT_DIR'):
        return ''
    if os.name == 'nt':                      # Windows: Python asks the system
        return ''
    p = ssl.get_default_verify_paths()       # each is None when it isn't there
    if p.cafile or (p.capath and os.listdir(p.capath)):
        return ''
    found = []
    for module in ('certifi', 'pip._vendor.certifi'):
        try:
            found.append(__import__(module, fromlist=['where']).where())
        except Exception:
            pass
    for path in [*found, '/etc/ssl/cert.pem']:
        if os.path.isfile(path):
            os.environ['SSL_CERT_FILE'] = path
            return path
    return ''
