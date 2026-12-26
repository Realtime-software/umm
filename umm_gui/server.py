"""
umm_gui/server.py
=================
GUI server — serves gui.html and bridges the browser to the UMM router.

The browser connects via WebSocket and sends/receives JSON.
This server translates JSON commands to UMM calls via UMMAgent.

Run::
    python3 umm_gui/server.py --router localhost --port 5300 --gui-port 8765
    Open http://localhost:8765
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

if sys.platform == 'win32' and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

try:
    import websockets
except ImportError:
    print("ERROR: websockets module not found.")
    print(f"       Python executable: {sys.executable}")
    print( "       Install it with:  ./runumm setup   (Windows: runumm setup)")
    print( "       or by hand, into the Python that runs this script:")
    print(f"       {sys.executable} -m pip install websockets")
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).parent.parent))

from umm.agent import UMMAgent
from umm.core.tlv import TLV, TLVBuffer, decode_all, TLV_TERM, TLV_INT, TLV_MSG, TLV_STRING, TLV_SUBSPEC
from umm.core.tlv import USER_TYPE_MIN, opaque_label, grouped_hex, printable_text
from umm.core.meta import meta_registry
from umm.core.messages import MType, Channel, UMM_VERSION_STR, DEFAULT_PORT, AttachFlag
SVC = int(Channel.SERVICE)     # the console's own queries and their answers
from umm.core.registry import registry
from umm.types.builtin import BUILTIN_TYPES       # Bool, Int, Char, UTime etc.
from umm.types.manufacturing import MANUFACTURING_TYPES
from umm.modules.timer import ST_REQUEST as _ST_TIMER_REQUEST

for _cls in BUILTIN_TYPES:
    registry.register_class(_cls)

logger = logging.getLogger(__name__)

for _cls in MANUFACTURING_TYPES:
    registry.register_class(_cls)

from umm.core.meta import MetaRegistry as _MetaRegistry
from umm.library import load_library_names as _load_library_names
from umm.names import NameRegistry as _NameRegistry, channel_subtype_name
from umm.project import load_project as _load_project

_NAMES_ROOT = Path(__file__).resolve().parents[1]
_names = _NameRegistry()
_own_metas = dict(meta_registry._table)      # the field words UMM itself has
_extra_names: List[str] = []                 # --names and --project
_extra_projects: List[str] = []


def names_files() -> List[Path]:
    """The files message and field names come from, the last winning:
    umm_names.conf in the working directory (as the parser reads it),
    project.conf beside umm.conf, and the supplied examples' and media
    agents' own (radio.conf, chess.conf, ...), so the agents page shows and
    sends their fields by name without --project."""
    site = next((p for p in (Path('umm_names.conf'), Path('names.conf')) if p.exists()), None)
    return ([site] if site else []) + [p for p in (_NAMES_ROOT / 'project.conf',) if p.exists()] \
        + sorted([*(_NAMES_ROOT / 'examples').glob('*/*.conf'),
                  *(_NAMES_ROOT / 'media').glob('*/*.conf')])


def names_key() -> tuple:
    """Changes when any of the names files, or the confs' agents, change."""
    out = []
    lib = _NAMES_ROOT / 'library'
    for p in [*names_files(), *sorted([*lib.glob('*/*.conf'), *lib.glob('*/*.json')]),
              *map(Path, _extra_names + _extra_projects), *(c for c in _conf_paths() if c)]:
        try:
            st = p.stat()
            out.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:                      # gone, or being saved
            out.append((str(p), 0, 0))
    return tuple(out)


def read_names():
    """(names, field words) read afresh; a file that cannot be read raises
    if it is one of the site's own."""
    names, metas = _NameRegistry(), _MetaRegistry()
    names.load_capabilities()
    metas._table = dict(_own_metas)
    for f in names_files():
        try:
            if f.name in ('umm_names.conf', 'names.conf'):
                names.load_file(str(f))
            else:
                _load_project(f, names=names, metas=metas)
        except Exception as exc:
            if f.resolve().parent == _NAMES_ROOT:
                raise ValueError(f'{f.name}: {exc}') from exc
            logger.debug("names in %s not loaded: %s", f, exc)
    # Agent Library entries' names (library/*/names.conf), each only inside
    # its own mtypes, so their messages show by name without --project.
    try:
        for w in _load_library_names(_NAMES_ROOT, names, metas=metas):
            logger.warning("%s", w)
    except Exception as exc:
        logger.debug("library names not loaded: %s", exc)
    for f in _extra_names:
        names.load_file(f)
    for pf in _extra_projects:
        for w in _load_project(pf, names=names, metas=metas)[2]:
            logger.warning('project %s: %s', pf, w)
    return names, metas


def use_names(names, metas) -> None:
    """Show messages by these names from now on.  Whole tables change at
    once: a message arriving meanwhile is shown by the old or the new."""
    _names._mtype, _names._subtype = names._mtype, names._subtype
    meta_registry._table = metas._table
    from umm.tools import send as _send
    _send._NAMES = None                      # the forms' own: read when next needed


use_names(*read_names())


# ── the confs runumm uses: agents that are not running, kept capabilities ──
# runumm passes its confs in UMM_CONFIG and UMM_LOCAL_CONF (export_mode);
# without them (the console started by hand), umm.conf beside umm_gui.
_ROOT = Path(__file__).resolve().parents[1]
CAP_KEEP_MAX = 256 * 1024
_configured_cache: Dict[str, Any] = {'key': None, 'agents': []}


def _conf_paths():
    conf = Path(os.environ.get('UMM_CONFIG') or _ROOT / 'umm.conf')
    local = os.environ.get('UMM_LOCAL_CONF')
    local_p = Path(local) if local else conf.parent / 'umm.local.conf'
    return conf, (local_p if local_p.exists() else None)


def caps_dir() -> Path:
    return _conf_paths()[0].parent / '.pids' / 'caps'


def configured_agents() -> List[Dict[str, Any]]:
    """The agents in the confs that run in the background (not the router,
    the console, nor the tools opened in a terminal); mtype None where the
    confs leave it to the module."""
    conf, local = _conf_paths()
    try:
        key = tuple((str(p), p.stat().st_mtime) for p in (conf, local) if p)
    except OSError:
        return []
    if _configured_cache['key'] == key:
        return _configured_cache['agents']
    out: List[Dict[str, Any]] = []
    try:
        if str(_ROOT) not in sys.path:
            sys.path.insert(0, str(_ROOT))
        from umm_ctl import parse_config
        cfg = parse_config(conf, local)
        for a in cfg.agents.values():
            # an agent with no type here takes its module's own: found by
            # its name on the bus
            if a.is_router or a.foreground or a.module == 'umm_gui.server':
                continue
            out.append({'name': a.name, 'display_name': a.display_name,
                        'mtype': a.agent_type, 'library': getattr(a, 'library', None)})
    except Exception as exc:
        logger.debug("confs not read: %s", exc)
    _configured_cache.update(key=key, agents=out)
    return out


def keep_capability(mtype: int, data: Optional[str]) -> None:
    """An agent's capability as it last gave it, in .pids/caps/MTYPE.json,
    so its messages can be shown while it is not running."""
    if not data or mtype <= 0 or len(data) > CAP_KEEP_MAX:
        return
    try:
        json.loads(data)
        d = caps_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / f'{int(mtype)}.json'
        if path.exists() and path.read_text(encoding='utf-8') == data:
            return
        tmp = path.with_suffix('.tmp')
        tmp.write_text(data, encoding='utf-8')
        os.replace(tmp, path)
    except (OSError, ValueError) as exc:
        logger.debug("capability %s not kept: %s", mtype, exc)


def kept_capability(mtype: int) -> Optional[bytes]:
    try:
        return (caps_dir() / f'{int(mtype)}.json').read_bytes()
    except OSError:
        return None


def parse_message_line(line: str):
    """(mtype, subtype, channel, tlvs) from a message written as for the send
    tool: 'Timer,Request UTime[start] 21:00 Int 1 Msg{Relay,RelayRequest ...}'.
    Names come from the same files as the send tool's, and the examples'.
    ValueError if it is not a message."""
    import contextlib, io
    from umm.tools import send as _send
    if _send._NAMES is None:
        projects = [str(c) for c in sorted(
            (Path(__file__).resolve().parents[1] / 'examples').glob('*/*.conf'))]
        with contextlib.redirect_stdout(io.StringIO()):
            _send._setup_names(None, (), projects)
    tokens = _send._split_line(line.strip())
    if not tokens:
        raise ValueError("empty message")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):              # send prints as it parses
        mtype, subtype, channel = _send._msg_head(tokens[0])
        tlvs = _send.parse_tlv_args(tokens[1:])
    warnings = [l.strip() for l in out.getvalue().splitlines() if 'WARNING' in l]
    if warnings:
        raise ValueError(warnings[0].replace('WARNING: ', ''))
    return mtype, subtype, channel, tlvs

def _same_origin(origin: Optional[str], host: Optional[str]) -> bool:
    """True if a WebSocket request comes from one of this console's own pages.

    Browsers send Origin (the page's scheme://host:port) and Host (the
    address they connected to); a page served by this console has the two
    equal.  No Origin means a program, not a browser page: allowed.  The
    value "null" (a page opened from a file, or a sandboxed frame) is not.
    """
    if not origin:
        return True
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ('http', 'https') or not parts.netloc or not host:
        return False
    return parts.netloc.lower() == host.strip().lower()


def _mtype_name(mtype: int) -> str:
    return _names.mtype_name(mtype)

def _subtype_name(mtype: int, subtype: int, channel: int = 0) -> str:
    # a system message that means something only on its own channel
    # (a Confirm, a DebugMsg, a heartbeat Ping): see channel_subtype_name
    if channel > 1:
        ch_name = channel_subtype_name(channel, mtype, subtype)
        if ch_name:
            return ch_name
    n = _names.subtype_name(mtype, subtype)
    return n if n is not None else str(subtype)

RAW_SHOWN = 256      # a Raw field longer than this is shown as its size


def format_tlv(tlv: TLV) -> Dict[str, Any]:
    handler   = registry.get_by_id(tlv.type_id)
    type_name = handler.TYPE_NAME if handler else f"Type{tlv.type_id}"
    op_text   = ""
    if tlv.match != 0 and handler:
        op_map  = getattr(handler, 'OP_TEXT', {})
        # Only store a named symbol; leave empty for raw numbers so the
        # GUI can render them as {n} using the match integer directly.
        _rev = {v: k for k, v in op_map.items()}
        op_text = _rev.get(tlv.match, '')
    meta_val  = tlv.meta
    meta_name = meta_registry.name(tlv.type_id, meta_val) if meta_val else ""
    value_text = ""
    if tlv.value:
        if tlv.type_id == TLV_MSG:
            try:
                val = tlv.value
                # A message inside a message: mtype(4) subtype(4) channel(2)
                # flags(2), then its fields
                if len(val) >= 12:
                    import struct as _s
                    inner_mtype, inner_sub, inner_ch = _s.unpack_from('!iiH', val)
                    remainder = val[12:]
                    children = []
                    if remainder:
                        try:
                            children = [format_tlv(c) for c in decode_all(remainder)]
                        except Exception:
                            pass
                    # Format mtype/subtype as readable name
                    inner_name = _names.full_name(inner_mtype, inner_sub)
                    if inner_ch != 1:
                        inner_name += f" ch={inner_ch}"
                    return {"type_id":tlv.type_id,"type_name":"Msg","match":tlv.match,"meta":meta_val,"meta_name":meta_name,
                            "op":op_text,
                            "value":inner_name,
                            "children":children}
                else:
                    # Short Msg — try plain TLV decode
                    children = [format_tlv(c) for c in decode_all(val)]
                    return {"type_id":tlv.type_id,"type_name":"Msg","match":tlv.match,"meta":meta_val,"meta_name":meta_name,
                            "op":op_text,"value":"","children":children}
            except Exception:
                pass
        if tlv.type_id == TLV_SUBSPEC and len(tlv.value) >= 8:
            # A subscription spec (in a Register): mtype(4) subtype(4), then
            # the fields a message must match
            try:
                import struct as _s
                s_mtype, s_sub = _s.unpack_from('!ii', tlv.value)
                children = []
                if len(tlv.value) > 8:
                    try:
                        children = [format_tlv(c) for c in decode_all(tlv.value[8:])]
                    except Exception:
                        pass
                return {"type_id":tlv.type_id,"type_name":"SubSpec","match":tlv.match,"meta":meta_val,"meta_name":meta_name,
                        "op":op_text,"value":_names.full_name(s_mtype, s_sub),
                        "children":children}
            except Exception:
                pass
        if tlv.type_id == 1 and len(tlv.value) > RAW_SHOWN:
            # a large Raw field (audio, an image): its size, not its bytes, so a
            # browser is not sent hundreds of kilobytes of hex for every message
            value_text = f"({len(tlv.value):,} bytes)"
        elif handler:
            try:
                value_text = handler.to_text(handler.unpack(tlv.value))
            except Exception:
                value_text = tlv.value.hex()
        else:
            # A type nothing here knows: its size, with its bytes for the
            # tooltip.  Never read as text from UMM's user range up; below
            # it, only when it is plain text.
            s = None if tlv.type_id >= USER_TYPE_MIN else printable_text(tlv.value)
            if s is not None:
                value_text = s
            else:
                value_text = opaque_label(tlv.type_id, len(tlv.value))
                return {"type_id":tlv.type_id,"type_name":type_name,"match":tlv.match,"meta":meta_val,
                        "meta_name":meta_name,"op":op_text,"value":value_text,"children":[],
                        "hex":grouped_hex(tlv.value, RAW_SHOWN)}
    return {"type_id":tlv.type_id,"type_name":type_name,"match":tlv.match,"meta":meta_val,"meta_name":meta_name,
            "op":op_text,"value":value_text,"children":[]}

def format_msg(msg) -> Dict[str, Any]:
    tlvs = []
    if msg.tdata.value:
        try:
            tlvs = [format_tlv(t) for t in decode_all(msg.tdata.value)]
        except Exception:
            pass
    return {
        "ts":           time.strftime("%H:%M:%S"),
        "ts_ms":        int(time.time() * 1000),
        "mtype":        msg.mtype,
        "subtype":      msg.subtype,
        "channel":      msg.channel,
        "mtype_name":   _mtype_name(msg.mtype),
        "subtype_name": _subtype_name(msg.mtype, msg.subtype, msg.channel),
        "attach_id":    f"{msg.attach_id.router}.{msg.attach_id.id}",
        "origin":       f"{msg.origin.router}.{msg.origin.id}",
        "reg_id":       msg.reg_id,
        "msg_id":       msg.msg_id,
        "flags":        msg.flags,
        "tlvs":         tlvs,
    }

def build_tlvs(specs: list) -> bytes:
    buf = TLVBuffer()
    for spec in specs:
        type_id  = int(spec["type_id"])
        match    = int(spec.get("match", spec.get("mword", 0)))  # accept legacy mword key
        meta     = int(spec.get("meta", 0))
        val_text = str(spec.get("value", ""))
        handler  = registry.get_by_id(type_id)
        if type_id == TLV_MSG:
            # A message inside the message, typed as on send's command line:
            # "mtype,subtype [fields]"
            if not val_text.strip():
                raise ValueError("Msg needs a message: mtype,subtype [fields]")
            from umm.tools.send import parse_inner
            import contextlib, io
            with contextlib.redirect_stdout(io.StringIO()):     # send prints as it parses
                value_bytes = parse_inner(val_text)
        elif spec.get("exact"):
            # A Char as it is: from_text would take the quotes off its ends
            value_bytes = val_text.encode() + b'\x00'
        elif handler and val_text:
            try:
                value_bytes = handler.pack(handler.from_text(val_text))
            except Exception:
                value_bytes = val_text.encode() + b'\x00'
        elif val_text:
            value_bytes = val_text.encode() + b'\x00'
        else:
            value_bytes = b''
        buf.add(TLV(type_id=type_id, value=value_bytes, match=match, meta=meta))
    return buf.encode()

class ClientSession:
    """Per-WebSocket UMM session.

    Each browser tab gets its **own** UMMAgent — its own attach_id and TCP
    connection to the router — so it is a fully independent UMM agent, exactly
    like a native client (see umm/proxy.py).  This is what allows several GUI
    consoles, the conveyor GUI and the tank GUI to run at the same time without
    the router's per-attach subscription de-duplication collapsing their
    identical subscriptions into one.

    All per-client state (the agent, its subscriptions, pending one-shot query
    state) lives here rather than on the shared server.
    """

    def __init__(self, server: 'GUIServer', ws, name: str) -> None:
        self.server = server
        self.ws     = ws
        self.name   = name
        self.agent: Optional[UMMAgent] = None
        self.regs:  Dict[int, Dict]    = {}     # reg_id → registration info
        self.msg_count = 0
        # Transient one-shot query reg_ids — tracked so we can unregister before
        # re-registering (avoids router dedup silently ignoring the new reg_id).
        self._query_regs: Dict[str, int] = {}
        # Pending capability requests: msg_id → (target_mtype, Event, result[])
        self._cap_pending: Dict[Any, tuple] = {}
        self._list_agents_pending: Optional[tuple] = None
        self._list_types_pending:  Optional[tuple] = None
        # Security: where the browser is, and who it has logged in as
        self.remote   = False                 # not on this machine
        self.identity: Optional[str] = None   # logged in as (a password identity)
        self.unlocked = False                 # Open mode: gave the console password
        self._proof_wait: Optional[tuple] = None   # (Event, [proof]) during a login
        self.login_error = ''

    @property
    def connected(self) -> bool:
        return self.agent is not None and self.agent._attached

    # ── response handlers (per-session) ───────────────────────────────────────
    def _on_capability_response(self, msg) -> None:
        import struct as _struct
        corr_msg_id = None
        json_str    = None
        if msg.tdata.value:
            try:
                for tlv in decode_all(msg.tdata.value):
                    if tlv.type_id == 16 and len(tlv.value) >= 12:
                        # MsgRef: router(4) agent(4) msg_id(4)
                        _, _, corr_msg_id = _struct.unpack_from('!III', tlv.value, 0)
                    elif tlv.type_id == TLV_STRING:
                        json_str = tlv.value.rstrip(b'\x00').decode('utf-8')
            except Exception as exc:
                logger.warning("_on_capability_response parse error: %s", exc)
        key = None if corr_msg_id is None else corr_msg_id
        pending = self._cap_pending.get(key)
        if pending is not None:
            _mtype, evt, result = pending
            result[0] = json_str
            evt.set()

    def _on_list_agents_response(self, msg) -> None:
        if self._list_agents_pending is None:
            return
        evt, result = self._list_agents_pending
        if msg.tdata.value:
            try:
                for tlv in decode_all(msg.tdata.value):
                    if tlv.type_id == TLV_STRING:
                        result[0] = tlv.value.rstrip(b'\x00').decode('utf-8')
                        break
            except Exception as exc:
                logger.warning("list_agents parse error: %s", exc)
        evt.set()

    def _on_list_types_response(self, msg) -> None:
        if self._list_types_pending is None:
            return
        evt, result = self._list_types_pending
        if msg.tdata.value:
            try:
                for tlv in decode_all(msg.tdata.value):
                    if tlv.type_id == TLV_STRING:
                        result[0] = tlv.value.rstrip(b'\x00').decode('utf-8')
                        break
            except Exception as exc:
                logger.warning("list_types parse error: %s", exc)
        evt.set()

    # ── message delivery callback ─────────────────────────────────────────────
    def make_message_callback(self) -> Any:
        """Return a UMM callback that delivers messages to *this* client's ws."""
        srv = self.server
        ws  = self.ws

        def _on_msg(msg) -> None:
            if ws not in srv._clients:
                return   # client already gone — drop silently
            self.msg_count += 1
            data = format_msg(msg)
            if srv._loop and srv._loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    srv._send_to(ws, {"type": "message", "data": data,
                                      "count": self.msg_count}),
                    srv._loop)

        return _on_msg

    # ── agent lifecycle ───────────────────────────────────────────────────────
    def connect_agent(self, identity: Optional[str] = None, prover=None) -> bool:
        """Connect this session's own UMMAgent to the router (synchronous).

        With an identity (a console login), connect to the authenticated
        port, with ``prover`` asking the browser to sign the challenge.  The
        old agent is kept until the new one is attached, so a failed login
        leaves the session as it was."""
        srv = self.server
        old = self.agent
        if identity is None:
            self.identity = None
        if old and identity is None:
            try:
                old.disconnect()
            except Exception:
                pass

        def _on_reconnect():
            """Tell this one client to re-register after its agent reconnects."""
            if srv._loop and srv._loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    srv._send_to(self.ws, {
                        "type":      "status",
                        "connected": True,
                        "router":    f"{srv.umm_host}:{srv.umm_port}",
                        "attach_id": str(self.agent.attach_id.id) if self.agent else "—",
                        "types":     registry.directory_entries(),
                        "registrations": [],
                        "msg_count": 0,
                    }),
                    srv._loop)

        agent = UMMAgent(
            host=srv.umm_host, port=srv.auth_port if identity else srv.umm_port,
            process_name=self.name + (f"@{identity}" if identity else ''),
            agent_mtype=srv.mtype,
            # an observer: counted apart from real receivers (receiver counts),
            # and a slow tab loses old messages rather than its connection
            flags=int(AttachFlag.MONITOR) |
                  (int(AttachFlag.PERM_KEEP_CONN) if srv.permanent else 0),
            # a login is not repeated by itself: the browser would have to sign again
            reconnect=identity is None,
            on_reconnect=_on_reconnect)
        if identity:
            agent.use_identity(identity, prover=prover)
        agent.on_denied = self._on_denied
        try:
            ok = agent.connect()
        except Exception as exc:
            if identity is None:
                raise
            self.login_error = agent.denials[-1] if agent.denials else str(exc)
            return False
        if identity:
            if not ok:
                self.login_error = agent.denials[-1] if agent.denials else 'not accepted'
                return False
            if old:
                try:
                    old.disconnect()
                except Exception:
                    pass
        self.agent = agent
        if ok:
            logger.info("Session %s attached as %d", self.name, self.agent.attach_id.id)
            self._register_capability()   # mixin handlers only — no deadlock risk
        return ok

    def _register_capability(self) -> None:
        """Register capability/version/debug/shutdown mixin handlers on this agent."""
        from umm.capability import make_capability, register_capability_handler
        from umm.mixins import DebugMixin, VersionMixin, ShutdownMixin

        cap = make_capability(
            what        = 'UMMGui',
            mtype       = self.server.mtype,
            description = 'UMM GUI console server — WebSocket bridge and HTTP file server.',
            version     = '1.0.0',
            author      = 'Philip Braham',
            subtypes    = [],
        )
        register_capability_handler(self.agent, cap)

        dbg = DebugMixin()
        dbg.register_debug_handler(self.agent, self.server.mtype)

        ver = VersionMixin()
        ver.AGENT_VERSION = '1.0.0'
        ver.GROUP_VERSION = '1.0.0'
        ver.register_version_handler(self.agent, self.server.mtype)

        sdn = ShutdownMixin()
        sdn.register_shutdown_handler(self.agent, self.server.mtype)

    async def register_permanent_subs(self) -> None:
        """Register this session's capability/list/version response handlers.

        _async_register must run on the agent's own event loop (the agent's
        StreamWriter belongs to that loop), so each registration is scheduled
        there and awaited.
        """
        from umm.core.messages import UMMSubType as _ST

        agent_loop = self.agent._loop
        if not agent_loop or not agent_loop.is_running():
            logger.error("register_permanent_subs: agent loop not running")
            return

        def _reg_sync(mtype, subtype, callback, channel=1):
            fut = asyncio.run_coroutine_threadsafe(
                self.agent._async_register(
                    mtype, subtype, callback, None, 0, channel=channel),
                agent_loop)
            try:
                reg_id = fut.result(timeout=5.0)
                logger.info("Permanent sub registered: (%d,%d) ch=%d reg_id=%d",
                            mtype, subtype, channel, reg_id)
            except Exception as exc:
                logger.error("Failed permanent sub (%d,%d): %s", mtype, subtype, exc)

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, lambda: (
            _reg_sync(int(MType.UMM), int(_ST.CAPABILITY_RESPONSE),
                      self._on_capability_response, channel=4),
            # asked on the SERVICE channel, so the app bus stays quiet
            _reg_sync(int(MType.UMM), int(_ST.LIST_AGENTS_RESPONSE),
                      self._on_list_agents_response, channel=SVC),
            _reg_sync(int(MType.UMM), int(_ST.LIST_TYPES_RESPONSE),
                      self._on_list_types_response, channel=SVC),
        ))

    def _on_denied(self, text: str) -> None:
        """Show the person what the router refused (SysDenied)."""
        srv = self.server
        if srv._loop and srv._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                srv._send_to(self.ws, {"type": "error", "msg": f"Refused: {text}"}), srv._loop)

    def browser_prover(self, challenge, salt, router_id, attach_id, name) -> bytes:
        """Ask the browser to sign the login challenge (runs off the event loop).
        The password stays in the browser: it derives the key and signs."""
        srv = self.server
        if not salt:
            raise ValueError("this UMM system has no password identities")
        ev, box = threading.Event(), []
        self._proof_wait = (ev, box)
        asyncio.run_coroutine_threadsafe(srv._send_to(self.ws, {
            "type": "login_challenge", "name": name,
            "challenge": base64.b64encode(challenge).decode(),
            "salt": base64.b64encode(salt).decode(),
            "router_id": router_id, "attach_id": attach_id}), srv._loop)
        ev.wait(timeout=12)               # umm_link waits 15 s for the ATTACH
        self._proof_wait = None
        if not box:
            raise ValueError("the browser did not answer in time")
        return box[0]

    async def resubscribe(self, old_regs: Dict[int, Dict]) -> None:
        """Make this session's subscriptions again on its (new) agent."""
        self.regs = {}
        loop = asyncio.get_event_loop()
        for info in old_regs.values():
            match_list = None
            enc = build_tlvs(info.get("match_tlvs") or [])
            if enc:
                try:
                    match_list = list(decode_all(enc))
                except Exception:
                    pass
            reg_id = await loop.run_in_executor(None, lambda i=info, m=match_list:
                self.agent.register(mtype=i["mtype"], subtype=i["subtype"],
                                    callback=self.make_message_callback(),
                                    match_tlvs=m, channel=i["channel"]))
            self.regs[reg_id] = dict(info, reg_id=reg_id)

    def disconnect_agent(self) -> None:
        if self.agent:
            try:
                self.agent.disconnect()
            except Exception:
                pass
            self.agent = None


class GUIServer:
    def __init__(self, umm_host: str, umm_port: int, gui_port: int,
                 mtype: int = int(MType.GUI), permanent: bool = False,
                 gui_host: str = 'localhost', auth_port: int = 5310,
                 mode: str = 'restricted', password_hash: str = '') -> None:
        self.umm_host  = umm_host
        self.umm_port  = umm_port
        self.gui_port  = gui_port
        self.gui_host  = gui_host     # interface the console listens on
        self.auth_port = auth_port    # the authenticated link, for console logins
        # Open mode (security design §11): no identities; a remote console has
        # full control, unless a console password is set and not yet given
        self.mode      = mode
        self.password_hash = password_hash if mode == 'open' else ''
        self.mtype     = mtype        # each browser session's agent uses this
        self.permanent = permanent
        # One ClientSession per connected WebSocket.
        self._clients: Dict[Any, ClientSession] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._session_counter = 0

    async def _send_to(self, ws, data: dict) -> None:
        """Send a JSON message to a single WebSocket, ignoring send errors."""
        try:
            await ws.send(json.dumps(data))
        except Exception:
            pass

    @staticmethod
    def _names_doc() -> dict:
        return {
            # meta word names by type id, so pages can show Int[index], not Int[4]
            "metas":         {str(t): {str(m): n for m, n in meta_registry.entries_for_type(t)}
                              for t in sorted({t for t, _, _ in meta_registry.all_entries()})},
            # mtype and subtype names (the supplied agents', project.conf and
            # the examples'), so panels can show and take names
            "names":         {"mtypes":   {str(m): n for m, n in _names._mtype.items() if m > 0},
                              "subtypes": {f"{m},{s}": n for (m, s), n in _names._subtype.items()
                                           if m > 0}},
            # the agents in the confs, so the Agents page can say which are not running
            "configured":    configured_agents(),
        }

    async def watch_names(self, every: float = 2.0) -> None:
        """A new agent's names, and the agent itself, show without a restart:
        when a names file or a conf changes, read them again and tell the
        open pages.  A file that cannot be read leaves the names as they were."""
        loop = asyncio.get_event_loop()
        key = await loop.run_in_executor(None, names_key)
        while True:
            await asyncio.sleep(every)
            try:
                now = await loop.run_in_executor(None, names_key)
                if now == key:
                    continue
                key = now
                use_names(*await loop.run_in_executor(None, read_names))
                for ws in list(self._clients):
                    await self._send_to(ws, {"type": "names", **self._names_doc()})
            except Exception as exc:
                logger.warning("names not read again: %s", exc)

    async def handle_ws(self, ws, path=None) -> None:
        # `path` is passed positionally by legacy websockets (<=10.x, Python 3.7)
        # and omitted by modern websockets (>=11); accept and ignore it so the
        # handler works on both.
        self._session_counter += 1
        session = ClientSession(self, ws, name=f"UMMGui#{self._session_counter}")
        peer = (getattr(ws, 'remote_address', None) or ('',))[0] or ''
        session.remote = peer not in ('127.0.0.1', '::1', 'localhost') \
            and not peer.startswith('::ffff:127.')
        self._clients[ws] = session

        # Each client connects its own agent to the router.
        ok = await asyncio.get_event_loop().run_in_executor(
            None, session.connect_agent)
        if ok:
            await session.register_permanent_subs()

        await ws.send(json.dumps({
            "type":          "status",
            "connected":     session.connected,
            "router":        f"{self.umm_host}:{self.umm_port}",
            "attach_id":     str(session.agent.attach_id.id) if session.connected else "—",
            "types":         registry.directory_entries(),
            "registrations": [],
            "msg_count":     0,
            **self._names_doc(),
            **self._who(session),
        }))
        try:
            async for raw in ws:
                try:
                    await self.handle_cmd(json.loads(raw), session)
                except Exception as exc:
                    logger.exception("Command error: %s", exc)
        except Exception:
            pass
        finally:
            self._clients.pop(ws, None)
            # Tearing down the agent unregisters every subscription this client
            # owned, at the router, in one step.
            session.disconnect_agent()
            logger.info("Session %s closed (%d subscription(s))",
                        session.name, len(session.regs))

    # Commands that act on the bus.  From another machine they need a login;
    # "connect" (which moves the whole console server to another router) is
    # never taken from another machine.
    ACTING = {"send", "send_text", "timer", "system_shutdown", "set_debug", "set_log_level",
              "connect", "disconnect"}

    def _who(self, session: 'ClientSession') -> dict:
        return {"identity": session.identity, "remote": session.remote,
                "watch_only": self._watch_only(session),
                "mode": self.mode, "password": bool(self.password_hash),
                "unlocked": session.unlocked}

    def _watch_only(self, session: 'ClientSession') -> bool:
        """A console that may watch but not act: from another machine, without
        a login (Restricted) or without the console password (Open, if set)."""
        if not session.remote:
            return False
        if self.mode == 'open':
            return bool(self.password_hash) and not session.unlocked
        return not session.identity

    async def _unlock(self, session: 'ClientSession', password: str) -> None:
        """Open mode: check the console password against its hash."""
        from umm.core.console_password import check
        if not self.password_hash:
            await self._send_to(session.ws, {"type": "unlock_result", "ok": True,
                                             "msg": "no console password is set"})
            return
        good = await asyncio.get_event_loop().run_in_executor(
            None, check, password, self.password_hash)
        if not good:
            logger.warning("Session %s: wrong console password", session.name)
            await asyncio.sleep(1.0)          # slows guessing
            await self._send_to(session.ws, {"type": "unlock_result", "ok": False,
                                             "msg": "wrong password"})
            return
        session.unlocked = True
        logger.info("Session %s unlocked with the console password", session.name)
        await self._send_to(session.ws, {"type": "unlock_result", "ok": True})
        await self._send_status(session, session.connected)

    async def handle_cmd(self, cmd: dict, session: 'ClientSession') -> None:
        action = cmd.get("action")
        logger.info("handle_cmd[%s]: action=%s", session.name, action)
        ws    = session.ws
        agent = session.agent

        if action == "login_proof":
            wait = session._proof_wait
            if wait:
                try:
                    wait[1].append(base64.b64decode(cmd.get("proof", "")))
                except Exception:
                    pass
                wait[0].set()
            return
        if action == "unlock":
            asyncio.ensure_future(self._unlock(session, str(cmd.get("password", ""))))
            return
        if action == "lock":
            session.unlocked = False
            await self._send_status(session, session.connected)
            return
        if action in ("login", "logout") and self.mode == 'open':
            await self._send_to(ws, {"type": "login_result", "ok": False, "msg":
                "UMM is in Open mode: there are no identities to log in as"})
            return
        if action == "login":
            # run beside the command loop: it must go on reading, to receive
            # the browser's login_proof while the login waits for it
            asyncio.ensure_future(self._login(session, str(cmd.get("name", "")).strip()))
            return
        if action == "logout":
            old = dict(session.regs)
            session.identity = None
            ok = await asyncio.get_event_loop().run_in_executor(None, session.connect_agent)
            if ok:
                await session.register_permanent_subs()
                await session.resubscribe(old)
            await self._send_status(session, ok)
            return
        if action in self.ACTING and session.remote and \
                (action in ("connect", "disconnect") or self._watch_only(session)):
            await self._send_to(ws, {"type": "error", "msg":
                "The router can only be changed from the console's own machine"
                if action in ("connect", "disconnect") else
                "This console is on another machine: give the console password to send messages"
                if self.mode == 'open' else
                "This console is on another machine: log in to send messages"})
            return

        if action == "connect":
            host = cmd.get("host", self.umm_host)
            port = int(cmd.get("port", self.umm_port))
            self.umm_host = host
            self.umm_port = port
            ok = await asyncio.get_event_loop().run_in_executor(
                None, session.connect_agent)
            session.regs = {}
            session.msg_count = 0
            session._query_regs = {}
            session._cap_pending = {}
            session._list_agents_pending = None
            session._list_types_pending  = None
            if ok:
                await session.register_permanent_subs()
            await self._send_to(ws, {
                "type": "status", "connected": ok,
                "router": f"{host}:{port}",
                "attach_id": str(session.agent.attach_id.id) if ok else "—",
                "types": registry.directory_entries(),
                "registrations": [], "msg_count": 0,
            })

        elif action == "disconnect":
            session.disconnect_agent()
            session.regs = {}
            session.msg_count = 0
            await self._send_to(ws, {
                "type": "status",
                "router": f"{self.umm_host}:{self.umm_port}",
                "attach_id": "—", "types": [], "registrations": [], "msg_count": 0,
            })

        elif action == "send":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            mtype    = int(cmd["mtype"])
            subtype  = int(cmd["subtype"])
            channel  = int(cmd.get("channel", -1))   # -1 → agent default (app bus)
            flags    = int(cmd.get("flags", 0))      # MsgFlag bits, e.g. 2 = CONFIRM_RTR
            try:
                tlvs_enc = build_tlvs(cmd.get("tlvs", []))
            except ValueError as exc:
                await ws.send(json.dumps({"type":"error","msg":f"Not sent: {exc}"}))
                return
            tlv_list = None
            if tlvs_enc:
                try:
                    tlv_list = list(decode_all(tlvs_enc))
                except Exception:
                    pass
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: agent.send(mtype=mtype, subtype=subtype, tlvs=tlv_list,
                                         flags=flags, channel=channel))
            await ws.send(json.dumps({"type":"sent","mtype":mtype,"subtype":subtype}))

        elif action == "send_text":
            # A message written as for the send tool (the agents page's panels)
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            line = str(cmd.get("line", ""))
            try:
                mtype, subtype, channel, tlvs = parse_message_line(line)
            except (ValueError, SystemExit) as exc:
                await ws.send(json.dumps({"type": "send_text_result", "ok": False,
                                          "id": cmd.get("id"), "line": line,
                                          "msg": f"Not sent: {exc}"}))
                return
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: agent.send(mtype=mtype, subtype=subtype, tlvs=tlvs or None,
                                         channel=channel if channel else -1))
            await ws.send(json.dumps({"type": "send_text_result", "ok": True,
                                      "id": cmd.get("id"), "line": line,
                                      "mtype": mtype, "subtype": subtype}))

        elif action == "register":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            mtype       = int(cmd["mtype"])
            subtype     = int(cmd["subtype"])
            channel     = int(cmd.get("channel", 0))  # 0 = ALL channels wildcard
            match_specs = cmd.get("match_tlvs", [])
            match_enc   = build_tlvs(match_specs)
            match_list  = None
            if match_enc:
                try:
                    match_list = list(decode_all(match_enc))
                except Exception:
                    pass
            desc = cmd.get("desc", f"{mtype},{subtype}")
            dont_send_self = bool(cmd.get('dont_send_self', True))

            reg_id = await asyncio.get_event_loop().run_in_executor(
                None, lambda: agent.register(
                    mtype=mtype, subtype=subtype,
                    callback=session.make_message_callback(),
                    match_tlvs=match_list,
                    channel=channel,
                    dont_send_self=dont_send_self,
                ))
            session.regs[reg_id] = {
                "reg_id":reg_id,"mtype":mtype,"subtype":subtype,
                "channel":channel,
                "desc":desc,"match_tlvs":match_specs,
            }
            await ws.send(json.dumps({
                "type":"registered","reg_id":reg_id,
                "registration":session.regs[reg_id],
            }))

        elif action == "unregister":
            reg_id = int(cmd["reg_id"])
            if reg_id not in session.regs:
                await ws.send(json.dumps({"type":"error","msg":"Cannot unregister: not owned by this client"}))
                return
            if agent:
                agent.unregister(reg_id)
            session.regs.pop(reg_id, None)
            await ws.send(json.dumps({"type":"unregistered","reg_id":reg_id}))

        elif action == "timer":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            import math as _math

            def _f(v, d):
                try: r=float(v); return r if _math.isfinite(r) else d
                except: return d
            def _i(v, d):
                try: return int(v)
                except: return d

            interval       = _f(cmd.get("interval"),      5.0)
            count          = _i(cmd.get("count"),          0)
            delay          = _f(cmd.get("delay"),          0.0)
            target_mtype   = _i(cmd.get("target_mtype"),  20)
            target_subtype = _i(cmd.get("target_subtype"), 1)
            timer_mtype    = _i(cmd.get("timer_mtype"),   int(MType.TIMER))
            if interval <= 0: interval = 5.0
            if count < 0: count = 0

            def _send_timer():
                import struct as _s
                from umm.core.tlv import TLV, TLVBuffer, TLV_INT, TLV_MSG
                tlvs_enc = build_tlvs(cmd.get("tlvs", []))
                inner = _s.pack('!iiHH', target_mtype, target_subtype, 1, 0) + tlvs_enc
                buf = TLVBuffer()
                buf.add(TLV(type_id=9,     value=_s.pack('!IHhhxx', int(interval), int((interval%1)*1000), 0, 0)))
                buf.add(TLV(type_id=TLV_INT, value=_s.pack('!i', count)))
                # The start delay as UTime[start]: a second plain UTime would be
                # read as the interval.  0 starts at once.
                from umm.core.meta import UTIME_META_START
                delay_s = max(delay, 0.0)
                buf.add(TLV(type_id=9, meta=UTIME_META_START,
                            value=_s.pack('!IHhhxx', int(delay_s), int((delay_s%1)*1000), 0, 0)))
                buf.add(TLV(type_id=TLV_MSG, value=inner))
                from umm.core.tlv import decode_all as _da
                tlvs = list(_da(buf.encode()))
                agent.send(mtype=timer_mtype, subtype=101, tlvs=tlvs)

            await asyncio.get_event_loop().run_in_executor(None, _send_timer)
            await ws.send(json.dumps({"type":"sent","mtype":timer_mtype,"subtype":101,
                "msg":f"Timer: every {interval}s → {target_mtype},{target_subtype}"}))

        elif action == "list_agents":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return

            import threading as _threading
            from umm.core.messages import UMMSubType as _ST
            from umm.core.tlv import TLV_JSON as _TLV_JSON

            MT_SUPERVISOR            = 12
            ST_AGENT_STATUS          = 104
            ST_AGENT_STATUS_RESPONSE = 105

            got_agents    = _threading.Event()
            got_sup       = _threading.Event()
            result_agents = [None]
            result_sup    = [None]

            session._list_agents_pending = (got_agents, result_agents)

            _sup_reg_id = [None]
            def _on_sup_status(msg):
                try:
                    for tlv in decode_all(msg.tdata.value):
                        if tlv.type_id == _TLV_JSON:
                            result_sup[0] = tlv.value.rstrip(b'\x00').decode()
                            break
                except Exception:
                    pass
                finally:
                    if _sup_reg_id[0] is not None:
                        try: agent.unregister(_sup_reg_id[0])
                        except Exception: pass
                    got_sup.set()

            try:
                _sup_reg_id[0] = agent.register(
                    MT_SUPERVISOR, ST_AGENT_STATUS_RESPONSE, _on_sup_status, channel=SVC)
                agent.send(mtype=MT_SUPERVISOR, subtype=ST_AGENT_STATUS, tlvs=[], channel=SVC)
            except Exception:
                got_sup.set()   # don't block if supervisor isn't running

            agent.send(mtype=MType.UMM, subtype=_ST.LIST_AGENTS, channel=SVC)

            def wait_and_reply():
                triggered = got_agents.wait(timeout=3.0)
                session._list_agents_pending = None
                if not triggered:
                    logger.warning("list_agents: timed out waiting for response")
                got_sup.wait(timeout=2.0)
                fut = asyncio.run_coroutine_threadsafe(
                    ws.send(json.dumps({
                        "type": "list_agents_response",
                        "data": result_agents[0],
                        "supervisor": result_sup[0],
                    })),
                    self._loop,
                )
                try:
                    fut.result(timeout=5.0)
                except Exception as exc:
                    logger.warning("list_agents ws.send failed: %s", exc)
            _threading.Thread(target=wait_and_reply, daemon=True).start()

        elif action == "list_types":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return

            import threading as _threading
            from umm.core.messages import UMMSubType as _ST

            got    = _threading.Event()
            result = [None]
            session._list_types_pending = (got, result)

            agent.send(mtype=MType.UMM, subtype=_ST.LIST_TYPES, channel=SVC)

            def wait_and_reply():
                triggered = got.wait(timeout=3.0)
                session._list_types_pending = None
                if not triggered:
                    logger.warning("list_types: timed out waiting for response")
                fut = asyncio.run_coroutine_threadsafe(
                    ws.send(json.dumps({
                        "type": "list_types_response",
                        "data": result[0],
                    })),
                    self._loop,
                )
                try:
                    fut.result(timeout=5.0)
                except Exception as exc:
                    logger.warning("list_types ws.send failed: %s", exc)
            _threading.Thread(target=wait_and_reply, daemon=True).start()

        elif action == "get_capability":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            target_mtype = int(cmd.get("mtype", 0))
            if target_mtype <= 0:
                await ws.send(json.dumps({"type":"error","msg":"Invalid mtype"}))
                return

            import threading as _threading
            from umm.capability import ST_CAPABILITY_QUERY
            from umm.core.registry import registry as _reg

            got    = _threading.Event()
            result = [None]

            int_type = _reg.get_by_id(2)
            query_msg_id = agent._next_msg_id()
            key = None if target_mtype == int(MType.UMM) else query_msg_id

            session._cap_pending[key] = (target_mtype, got, result)

            query_tlvs = [int_type.make_tlv(target_mtype)] if int_type else []
            await agent._async_send(
                int(MType.UMM), ST_CAPABILITY_QUERY, query_tlvs, 0,
                msg_id=query_msg_id, channel=1)

            def wait_and_reply():
                triggered = got.wait(timeout=3.0)
                session._cap_pending.pop(key, None)
                payload = json.dumps({
                    "type": "capability_response",
                    "mtype": target_mtype,
                    "data": result[0],
                })
                logger.info("capability: triggered=%s result=%s",
                            triggered, result[0] is not None)
                keep_capability(target_mtype, result[0])
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        ws.send(payload), self._loop)
                    fut.result(timeout=5.0)
                except Exception as exc:
                    logger.warning("capability ws.send failed: %s", exc)
            _threading.Thread(target=wait_and_reply, daemon=True).start()

        elif action == "get_version":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            target_mtype = int(cmd.get("mtype", int(MType.UMM)))

            import threading as _threading
            from umm.core.messages import UMMSubType as _UMMSubType

            got    = _threading.Event()
            result = [None]

            def on_version(msg):
                from umm.core.tlv import decode_all, TLV_INT, TLV_STRING
                tlvs = list(decode_all(msg.tdata.value))
                resp_mtype = None
                version_json = None
                for tlv in tlvs:
                    if tlv.type_id == TLV_INT and resp_mtype is None:
                        import struct as _st
                        resp_mtype = _st.unpack('!i', tlv.value)[0]
                    elif tlv.type_id == TLV_STRING and version_json is None:
                        version_json = tlv.value.rstrip(b'\x00').decode('utf-8', errors='replace')
                if resp_mtype == target_mtype:
                    result[0] = version_json
                    got.set()

            stale = session._query_regs.pop('get_version', None)
            if stale and agent:
                try:
                    await asyncio.get_event_loop().run_in_executor(
                        None, lambda: agent.unregister(stale))
                except Exception:
                    pass

            ver_reg_id = await asyncio.get_event_loop().run_in_executor(
                None, lambda: agent.register(
                    mtype=int(MType.UMM), subtype=int(_UMMSubType.VERSION_RESPONSE),
                    callback=on_version, match_tlvs=[], flags=0,
                    channel=int(Channel.APP)))
            session._query_regs['get_version'] = ver_reg_id

            await asyncio.get_event_loop().run_in_executor(
                None, lambda: agent.send(
                    mtype=int(MType.UMM), subtype=int(_UMMSubType.VERSION_REQUEST),
                    tlvs=[], flags=0, channel=int(Channel.APP)))

            def wait_and_reply():
                triggered = got.wait(timeout=3.0)
                session._query_regs.pop('get_version', None)
                try:
                    agent.unregister(ver_reg_id)
                except Exception:
                    pass
                payload = json.dumps({
                    "type":    "version_result",
                    "mtype":   target_mtype,
                    "version": result[0] if triggered else None,
                    "timeout": not triggered,
                })
                try:
                    fut = asyncio.run_coroutine_threadsafe(ws.send(payload), self._loop)
                    fut.result(timeout=5.0)
                except Exception as exc:
                    logger.warning("version ws.send failed: %s", exc)
            _threading.Thread(target=wait_and_reply, daemon=True).start()

        elif action == "system_shutdown":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            from umm.core.messages import UMMSubType as _UMMSubType
            from umm.core.tlv import TLV as _TLV, TLV_INT, TLV_STRING
            import struct as _struct
            delay   = max(0, int(cmd.get("delay", 0)))
            message = str(cmd.get("message", "")).strip()
            tlvs = [_TLV(type_id=TLV_INT, value=_struct.pack('!i', delay))]
            if message:
                tlvs.append(_TLV(type_id=TLV_STRING,
                                 value=message.encode('utf-8') + b'\x00'))
            await agent._async_send(
                int(MType.UMM), int(_UMMSubType.SYSTEM_SHUTDOWN),
                tlvs, 0, channel=int(Channel.APP))

        elif action == "subscribe_debug":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            source_mtype = int(cmd.get("source_mtype", 0))  # 0 = all agents

            from umm.core.registry import registry as _reg
            from umm.types._base import MatchOp as _MatchOp

            int_type = _reg.get_by_id(2)

            match_tlvs = None
            if source_mtype > 0 and int_type:
                match_tlvs = [int_type.make_subscription_tlv(source_mtype, _MatchOp.EQ)]

            reg_id = await asyncio.get_event_loop().run_in_executor(
                None, lambda: agent.register(
                    mtype=int(MType.UMM), subtype=1,
                    callback=session.make_message_callback(),
                    match_tlvs=match_tlvs, flags=0,
                    channel=int(Channel.DEBUG)))
            session.regs[reg_id] = {
                "reg_id": reg_id, "mtype": int(MType.UMM), "subtype": 1,
                "channel": int(Channel.DEBUG),
                "desc": f"Debug ch3({'mtype='+str(source_mtype) if source_mtype else 'all'})",
                "match_tlvs": [],
            }
            await ws.send(json.dumps({"type":"registered","reg_id":reg_id,
                                       "registration":session.regs[reg_id]}))
            await ws.send(json.dumps({"type":"debug_subscribed",
                                      "reg_id":reg_id,
                                      "source_mtype":source_mtype}))

        elif action == "set_debug":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            target_mtype = int(cmd.get("mtype", 0))
            enable       = bool(cmd.get("enable", True))
            if target_mtype <= 0:
                await ws.send(json.dumps({"type":"error","msg":"Invalid mtype"}))
                return
            from umm.core.registry import registry as _reg
            from umm.core.messages import ReservedSubType as _RST
            bool_type = _reg.get_by_id(7)
            if bool_type is None:
                logger.error("set_debug: Bool type not in registry")
                await ws.send(json.dumps({"type":"error","msg":"Bool type not registered"}))
                return
            tlv = bool_type.make_tlv(enable)
            subtype_val = int(_RST.SET_DEBUG)
            logger.info("set_debug: sending mtype=%d subtype=%d enable=%s",
                        target_mtype, subtype_val, enable)
            def _do_send():
                try:
                    agent.send(mtype=target_mtype, subtype=subtype_val, tlvs=[tlv])
                    logger.info("set_debug: sent OK")
                except Exception as exc:
                    logger.error("set_debug: send failed: %s", exc)
            await asyncio.get_event_loop().run_in_executor(None, _do_send)
            await ws.send(json.dumps({"type":"debug_set","mtype":target_mtype,"enable":enable}))

        elif action == "set_log_level":
            if not session.connected:
                await ws.send(json.dumps({"type":"error","msg":"Not connected"}))
                return
            target_mtype = int(cmd.get("mtype", 0))
            level        = int(cmd.get("level", 2))   # 0=DEBUG 1=INFO 2=WARN 3=ERROR
            if target_mtype <= 0:
                await ws.send(json.dumps({"type":"error","msg":"Invalid mtype"}))
                return
            level = max(0, min(3, level))
            from umm.core.registry import registry as _reg
            from umm.core.messages import ReservedSubType as _RST
            int_type = _reg.get_by_id(2)
            if int_type is None:
                await ws.send(json.dumps({"type":"error","msg":"Int type not registered"}))
                return
            tlv = int_type.make_tlv(level)
            subtype_val = int(_RST.SET_LOG_LEVEL)
            logger.info("set_log_level: mtype=%d subtype=%d level=%d",
                        target_mtype, subtype_val, level)
            def _do_send_level():
                try:
                    agent.send(mtype=target_mtype, subtype=subtype_val, tlvs=[tlv])
                except Exception as exc:
                    logger.error("set_log_level: send failed: %s", exc)
            await asyncio.get_event_loop().run_in_executor(None, _do_send_level)
            await ws.send(json.dumps({"type":"log_level_set","mtype":target_mtype,"level":level}))

        elif action == "clear_log":
            session.msg_count = 0
            await self._send_to(ws, {"type": "cleared"})

    async def _send_status(self, session: 'ClientSession', ok: bool) -> None:
        await self._send_to(session.ws, {
            "type": "status", "connected": ok,
            "router": f"{self.umm_host}:{self.auth_port if session.identity else self.umm_port}",
            "attach_id": str(session.agent.attach_id.id) if ok and session.agent else "—",
            "types": registry.directory_entries(),
            "registrations": list(session.regs.values()), "msg_count": session.msg_count,
            **self._who(session)})

    async def _login(self, session: 'ClientSession', name: str) -> None:
        """Log in as a password identity: a new connection on the authenticated
        port, whose challenge the browser signs.  On success it replaces the
        session's connection, keeping its subscriptions."""
        from umm.core.identity import valid_name
        if not valid_name(name):
            await self._send_to(session.ws, {"type": "login_result", "ok": False,
                                             "msg": "not a valid identity name"})
            return
        old = dict(session.regs)
        session.login_error = ''
        ok = await asyncio.get_event_loop().run_in_executor(
            None, lambda: session.connect_agent(identity=name,
                                                prover=session.browser_prover))
        if not ok:
            logger.warning("Console login as %s refused: %s", name, session.login_error)
            await self._send_to(session.ws, {"type": "login_result", "ok": False,
                                             "msg": session.login_error or 'not accepted'})
            return
        session.identity = name
        logger.info("Session %s logged in as %s", session.name, name)
        await session.register_permanent_subs()
        await session.resubscribe(old)
        await self._send_to(session.ws, {"type": "login_result", "ok": True, "identity": name})
        await self._send_status(session, True)

    async def serve(self) -> None:
        self._loop = asyncio.get_event_loop()

        html_path        = Path(__file__).parent / 'gui.html'
        fb_path          = Path(__file__).parent / 'feed_browser.html'
        conv_path        = Path(__file__).parent / 'conveyor.html'
        tank_path        = Path(__file__).parent / 'tank_gui.html'
        chess_path       = Path(__file__).parent / 'chess.html'
        from umm.capability import BUILTIN_CAPABILITIES

        # ── websockets API compatibility ──────────────────────────────────────
        # The HTTP-serving hook differs across websockets versions, and crucially
        # the *reply type* must match the calling convention used for THIS call:
        #   • legacy server (websockets.legacy — what websockets.serve uses up to
        #     v13, and the only line that supports Python 3.7, e.g. a Pi running
        #     websockets 11.x) calls  process_request(path, request_headers):
        #     request_headers IS a Headers object, and the reply is an
        #     (HTTPStatus, headers, body) tuple, unpacked via AbortHandshake(*reply).
        #   • new asyncio server (websockets.serve in v14+, e.g. the dev Mac) calls
        #     process_request(connection, request): use request.path / .headers,
        #     and the reply is a websockets.http11.Response.
        # Note: websockets.http11.Response EXISTS in v11/12 too, so we must NOT
        # decide the reply type from imports — only from how this call was made.
        from http import HTTPStatus as _HTTPStatus

        async def process_request(*args):
            """Serve plain HTTP GETs; return None to let a WebSocket upgrade proceed."""
            # Modern call passes a Request object (has .path and .headers);
            # legacy call passes (path_str, Headers).
            req = args[1] if len(args) >= 2 else None
            modern = req is not None and hasattr(req, 'headers') and hasattr(req, 'path')
            if modern:
                headers  = req.headers
                raw_path = req.path
            else:
                raw_path = args[0]
                headers  = args[1]

            def respond(content: bytes, status: int = 200,
                        content_type: str = 'text/html; charset=utf-8'):
                hdrs = [
                    ('Content-Type',   content_type),
                    ('Content-Length', str(len(content))),
                    ('Cache-Control',  'no-store, no-cache, must-revalidate'),
                ]
                if content_type.startswith('text/html'):
                    # framed only by its own pages and this machine's (the UMM
                    # Manager shows the Agents page's panels): not by any web
                    # site, which could trick clicks on it
                    hdrs.append(('Content-Security-Policy',
                                 "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*"))
                if modern:
                    from websockets.http11 import Response
                    from websockets.datastructures import Headers
                    return Response(status, _HTTPStatus(status).phrase,
                                    Headers(hdrs), content)
                return (_HTTPStatus(status), hdrs, content)   # legacy tuple form

            if (headers.get('Upgrade', '') or '').lower() == 'websocket':
                # A browser names the page that opened the connection.  Only
                # this console's own pages may connect: otherwise any web site
                # the user visits could drive the bus through their browser.
                # (Non-browser clients send no Origin and are let through.)
                if not _same_origin(headers.get('Origin'), headers.get('Host')):
                    logger.warning("console: refused a connection from %s",
                                   headers.get('Origin'))
                    return respond(b'Forbidden: open the console from its own address\n',
                                   403, 'text/plain; charset=utf-8')
                return None

            path = raw_path.split('?')[0]

            def html_response(content: bytes, status: int = 200):
                return respond(content, status, 'text/html; charset=utf-8')

            def json_response(content: bytes):
                return respond(content, 200, 'application/json')

            if path in ('/', '/index.html', '/gui.html'):
                if html_path.exists():
                    return html_response(html_path.read_bytes())
                return html_response(b'<h1>gui.html not found</h1>', 404)

            elif path == '/umm_crypto.js':
                js = Path(__file__).parent / 'umm_crypto.js'
                if js.exists():
                    return respond(js.read_bytes(), 200, 'application/javascript; charset=utf-8')
                return html_response(b'<h1>umm_crypto.js not found</h1>', 404)

            elif path in ('/feed', '/feed_browser.html', '/feeds'):
                if fb_path.exists():
                    return html_response(fb_path.read_bytes())
                return html_response(b'<h1>feed_browser.html not found</h1>', 404)

            elif path in ('/conveyor.html', '/conveyor'):
                if conv_path.exists():
                    return html_response(conv_path.read_bytes())
                return html_response(b'<h1>conveyor.html not found</h1>', 404)

            elif path in ('/tank_gui.html', '/tank'):
                if tank_path.exists():
                    return html_response(tank_path.read_bytes())
                return html_response(b'<h1>tank_gui.html not found</h1>', 404)

            elif path in ('/chess.html', '/chess'):
                if chess_path.exists():
                    return html_response(chess_path.read_bytes())
                return html_response(b'<h1>chess.html not found</h1>', 404)

            elif path in ('/agents', '/agents.html'):
                page = Path(__file__).parent / 'agents.html'
                if page.exists():
                    return html_response(page.read_bytes())
                return html_response(b'<h1>agents.html not found</h1>', 404)

            elif path == '/panels/index.json':
                # the agents page's panels: one .js file each in umm_gui/panels
                pdir = Path(__file__).parent / 'panels'
                names = sorted(f.stem for f in pdir.glob('*.js')) if pdir.is_dir() else []
                return json_response(json.dumps(names).encode())

            elif path.startswith('/panels/') and path.endswith('.js'):
                pdir = (Path(__file__).parent / 'panels').resolve()
                candidate = (pdir / path[len('/panels/'):]).resolve()
                if candidate.parent == pdir and candidate.exists():
                    return respond(candidate.read_bytes(), 200,
                                   'application/javascript; charset=utf-8')
                return html_response(b'<h1>Not found</h1>', 404)

            elif path in ('/capabilities', '/capability_viewer.html'):
                # what each agent takes and sends is on the Agents page (its
                # tab); the old address goes there
                return html_response(b'<!DOCTYPE html><meta http-equiv="refresh" content="0; url=/agents">'
                                     b'<script>location.replace("/agents")</script>'
                                     b'<a href="/agents">The Agents page</a>')

            elif path.startswith('/kept-capability/'):
                # what an agent that is not running took when it last ran
                try:
                    body = kept_capability(int(path.split('/')[-1]))
                except ValueError:
                    body = None
                # null when there is none yet (not 404: the page asks routinely)
                return json_response(body or b'null')

            elif path.startswith('/capability/'):
                try:
                    mtype = int(path.split('/')[-1])
                    cap   = BUILTIN_CAPABILITIES.get(mtype)
                    if cap:
                        body = cap.to_json().encode()
                        return json_response(body)
                except (ValueError, AttributeError):
                    pass
                return html_response(b'<h1>Not found</h1>', 404)

            # Generic fallback: serve any other *.html that exists in the GUI
            # directory, so a new GUI page works without needing its own route.
            # Any non-WebSocket GET that matches nothing gets a clean 404 — it
            # must NOT fall through to the WebSocket handler, which rejects a
            # plain browser GET with the confusing "invalid Connection header:
            # keep-alive" error.
            gui_dir = Path(__file__).parent.resolve()
            if path.endswith('.html'):
                candidate = (gui_dir / path.lstrip('/')).resolve()
                if candidate.parent == gui_dir and candidate.exists():
                    return html_response(candidate.read_bytes())
            return html_response(b'<h1>404 Not Found</h1>', 404)

        # 'all' (or '') means every interface; anything else is one address.
        bind = None if self.gui_host in ('', 'all', '*') else self.gui_host
        local = bind in ('localhost', '127.0.0.1', '::1')
        print(f"\nUMM GUI ready  ->  http://localhost:{self.gui_port}"
              f"   (websockets {getattr(websockets, '__version__', '?')})")
        if local:
            where = 'this machine only (gui_host = localhost)'
        elif self.mode == 'open':
            where = (f"{bind or 'every interface'} — Open mode: other machines may use it"
                     + (" after giving the console password" if self.password_hash
                        else ", with no password"))
        else:
            where = (f"{bind or 'every interface'} — open to the network: other machines may "
                     f"watch, and act only after logging in with a password identity")
        print(f"Mode           ->  {self.mode.capitalize()}")
        print("Listening on   ->  " + where)
        print(f"UMM Router     ->  {self.umm_host}:{self.umm_port}")
        print("Each browser tab connects as its own UMM agent.\n")

        async with websockets.serve(self.handle_ws, bind, self.gui_port,
                                    process_request=process_request,
                                    reuse_address=True):
            await self.watch_names()


def main() -> None:
    import argparse
    logging.basicConfig(level=logging.WARNING,
                        format='%(levelname)s %(name)s: %(message)s')
    from umm.cli import standard_parser, parse_standard, apply_permanent
    p = standard_parser('UMM GUI Server', default_type=int(MType.GUI),
                        default_name='UMMGui')
    p.add_argument('--gui-port', type=int, default=8765)
    p.add_argument('--auth-port', type=int, default=5310, metavar='N',
                   help='The authenticated link (umm_link --auth) used for console logins')
    p.add_argument('--gui-host', default='localhost', metavar='HOST',
                   help="Interface the console listens on (default: localhost, this "
                        "machine only; 'all' for every interface)")
    import os
    p.add_argument('--mode', choices=['open', 'restricted'],
                   default='open' if os.environ.get('UMM_RESTRICTED_MODE', '').strip().lower()
                   == 'open' else 'restricted',
                   help='Open: no logins, a remote console has full control (unless '
                        '--password-file); Restricted: remote consoles watch until they '
                        'log in with a password identity')
    p.add_argument('--password-file', metavar='FILE',
                   default=os.environ.get('UMM_CONSOLE_PASSWORD_FILE') or None,
                   help='Open mode: the console password\'s scrypt hash '
                        '(runumm console-password makes it)')
    p.add_argument('--names',    default=None,
                   help='Extra names file to load (in addition to umm_names.conf)')
    p.add_argument('--project',  default=None, action='append', metavar='FILE',
                   help='Consolidated project file: [names] and [meta] apply '
                        'to the GUI message display (project.conf at the '
                        'project root is always loaded first; last file wins). '
                        'e.g. --project examples/chess/chess.conf')
    args = parse_standard(p)
    if args.version:
        print(UMM_VERSION_STR)
        return
    if args.names or args.project:
        _extra_names.extend([args.names] if args.names else [])
        _extra_projects.extend(args.project or [])
        use_names(*read_names())
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
    password_hash = ''
    if args.password_file:
        from umm.core.console_password import valid
        try:
            password_hash = Path(args.password_file).read_text(encoding='utf-8').strip()
        except OSError as exc:
            p.error(f"--password-file: {exc}")
        if not valid(password_hash):
            p.error(f"--password-file {args.password_file}: not a console password hash "
                    f"(runumm console-password makes one)")
    server = GUIServer(args.host, args.port, args.gui_port,
                       mtype=args.type, permanent=args.permanent,
                       gui_host=args.gui_host, auth_port=args.auth_port,
                       mode=args.mode, password_hash=password_hash)
    try:
        asyncio.run(server.serve())
    except KeyboardInterrupt:
        print("\nGUI server stopped.")


if __name__ == '__main__':
    main()
