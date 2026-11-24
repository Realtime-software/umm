"""
umm.cli
=======
Standard command-line options for UMM agents.

Every agent built with this helper accepts the same long options:

    --router HOST[:PORT]   router to connect to (default: UMM_ROUTER, else localhost)
    --port N               router port (default: UMM_ROUTER, umm.conf, else 5300)
    --name NAME            process name on the bus
    --type N               the agent's own mtype (default: the agent's built-in one)
    --permanent            attach as a permanent agent: the router keeps its
                           messages while it is away; reconnect automatically
                           (the supervisor adds this for agents marked C)
    --key NAME             hold this sealing key (keys/seal/NAME.key), to seal
                           and open sealed fields; repeat for several
    --identity NAME        prove this identity when attaching through an
                           authenticating link (umm_link --auth, port 5310)
    --key-file FILE        its private key (default keys/NAME.key); with no
                           key file the identity is a password identity and
                           the password is asked for (or read from stdin)
    --debug                verbose logging
    --version              print the UMM version and exit

Agents with no mtype of their own (the parser, the match plugins) omit
``--type``.

Options are long-only (``-h`` for help is the one short form) and may not be
abbreviated, so ``--ty 5`` is an error rather than silently meaning
``--type 5``.  ``--type`` is what ``runumm`` passes for an agent's ``type =``
key in umm.conf.

    from umm.cli import standard_parser, parse_standard

    p = standard_parser('My agent', default_type=1234, default_name='MyAgent')
    p.add_argument('--my-option', ...)
    args = parse_standard(p)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import List, Optional

from .core.messages import DEFAULT_PORT, UMM_VERSION_STR


def _env_router_host() -> str:
    env = os.environ.get('UMM_ROUTER', '').strip()
    if not env:
        return 'localhost'
    host = env.rpartition(':')[0] if ':' in env else env
    return host.strip() or 'localhost'


def standard_parser(description: str, default_type: Optional[int],
                    default_name: str, type_option: bool = True,
                    **kwargs) -> argparse.ArgumentParser:
    """An ArgumentParser with the standard UMM agent options.

    ``default_type=None`` means the agent picks its own default mtype
    (``args.type`` is then None unless given).  ``type_option=False`` leaves
    ``--type`` out, for agents with no mtype of their own.
    """
    kwargs.setdefault('allow_abbrev', False)
    p = argparse.ArgumentParser(description=description, **kwargs)
    g = p.add_argument_group('standard UMM options')
    g.add_argument('--router', default=_env_router_host(), metavar='HOST[:PORT]',
                   help='Router to connect to (default: UMM_ROUTER, else localhost)')
    g.add_argument('--port', type=int, default=None,
                   help=f'Router port (default: from UMM_ROUTER or umm.conf, else {DEFAULT_PORT})')
    g.add_argument('--name', default=default_name,
                   help=f'Process name on the bus (default: {default_name})')
    if type_option:
        shown = default_type if default_type is not None else "the agent's built-in mtype"
        g.add_argument('--type', type=int, default=default_type, metavar='MTYPE',
                       help=f"This agent's mtype (default: {shown})")
    g.add_argument('--permanent', action='store_true',
                   help='Attach as a permanent agent (messages kept while away; '
                        'reconnects). Added by the supervisor for agents marked C.')
    g.add_argument('--key', metavar='NAME', action='append', default=[], dest='keys',
                   help='Hold this sealing key (keys/seal/NAME.key) to seal and open '
                        'sealed fields; repeat for several')
    g.add_argument('--fetch-keys', action='store_true',
                   help='With --identity: on connecting, ask the key service (umm_keys) for '
                        'the sealing keys this identity is granted')
    g.add_argument('--identity', metavar='NAME', default=None,
                   help='Prove this identity when attaching through an authenticating '
                        'link (umm_link --auth, normally port 5310)')
    g.add_argument('--key-file', metavar='FILE', default=None,
                   help="The identity's private key (default: keys/NAME.key)")
    g.add_argument('--debug', action='store_true', help='Verbose logging')
    g.add_argument('--version', action='store_true', help='Show version and exit')
    return p


def parse_standard(parser: argparse.ArgumentParser,
                   argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse, handle --version and --debug, and resolve the router address.

    Adds ``args.host`` and fills in ``args.port``.
    """
    args = parser.parse_args(argv)
    if args.version:
        print(UMM_VERSION_STR)
        sys.exit(0)

    host, port = args.router, args.port
    if ':' in host and not host.startswith('['):
        h, _, p = host.rpartition(':')
        if p.isdigit():
            host = h
            if port is None:
                port = int(p)
    args.host = host
    args.port = port if port is not None else DEFAULT_PORT

    logging.basicConfig(
        level=logging.WARNING,
        format='%(asctime)s %(levelname)-7s %(name)s: %(message)s',
    )
    if args.debug:                 # also when the agent configured logging first
        logging.getLogger().setLevel(logging.DEBUG)
    return args


def apply_permanent(agent, args: argparse.Namespace) -> None:
    """Honour ``--permanent``, ``--identity`` and ``--key-file`` on a (not yet
    connected) UMMAgent.  (Named for the first; every agent calls it.)"""
    if getattr(args, 'keys', None):
        try:
            agent.use_keys(args.keys)
        except (OSError, ValueError) as exc:
            print(f"{parser_prog()}: --key: {exc}", file=sys.stderr)
            sys.exit(2)
    if getattr(args, 'fetch_keys', False):
        if not getattr(args, 'identity', None):
            print(f"{parser_prog()}: --fetch-keys needs --identity NAME (and the authenticated "
                  f"port)", file=sys.stderr)
            sys.exit(2)
        agent.fetch_keys_on_connect = True
    if getattr(args, 'identity', None):
        key_file = getattr(args, 'key_file', None)
        try:
            if key_file is None and not os.path.exists(f'keys/{args.identity}.key'):
                # no key file: a password identity — ask for the password
                agent.use_identity(args.identity, password=read_password(args.identity))
            else:
                agent.use_identity(args.identity, key_file=key_file)
        except (OSError, ValueError) as exc:
            print(f"{parser_prog()}: --identity {args.identity}: cannot read its key: {exc}",
                  file=sys.stderr)
            sys.exit(2)
    if getattr(args, 'permanent', False):
        from .core.messages import AttachFlag
        agent.attach_flags = int(agent.attach_flags) | int(AttachFlag.PERM_KEEP_CONN)
        agent.reconnect = True


def parser_prog() -> str:
    return os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else 'umm'


def read_password(name: str, confirm: bool = False) -> str:
    """Ask for a password on the terminal, or read one line from stdin when
    it is not a terminal (``echo … | umm-send``).  ValueError if none."""
    import getpass
    if sys.stdin is not None and sys.stdin.isatty():
        pw = getpass.getpass(f"Password for {name}: ")
        if confirm and getpass.getpass("Again: ") != pw:
            raise ValueError("the passwords do not match")
    else:
        pw = (sys.stdin.readline() if sys.stdin is not None else '').rstrip('\r\n')
    if not pw:
        raise ValueError(f"no password for {name}, and no key file keys/{name}.key")
    return pw
