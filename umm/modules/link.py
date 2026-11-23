"""
umm.modules.link — umm_link
===========================
Let agents reach the router over links other than its own TCP port —
Bluetooth today, and the same way for anything else that carries a stream of
bytes.  A link plug-in: later ones add checks (authentication) to a link.

    python3 -m umm.modules.link --link-dir .pids --listen rfcomm:22
    python3 -m umm.modules.link --link-dir .pids --listen rfcomm:22 --listen tcp:5320

For every device that connects on a ``--listen`` link, umm_link opens a
connection to the router and copies bytes both ways, unchanged.  The device
speaks UMM itself — INIT, ATTACH, REGISTER, its own messages — so to the
router and every other agent it is simply another agent.

With ``--link-dir`` (the router's link directory; runumm passes it) devices
are connected through the router's link socket, and umm_link, on the link
control socket, tells the router facts about each one — ``link=rfcomm:22``,
``address=5C:1B:F4:98:47:95`` — which appear in ListAgents and are announced
as AgentFacts (UMM, 117).  A device cannot set facts about itself: its bytes
never reach the control socket.  Without ``--link-dir`` devices are connected
to the router's TCP port and no facts are recorded.

Links (repeat ``--listen`` for several):

    tcp:PORT[@HOST]   a TCP port (for testing, or to funnel agents through)
    rfcomm:CHANNEL    Bluetooth Classic RFCOMM, channel 1-30      (Linux)

Pick an RFCOMM channel nothing else uses: low channels are often taken by
the system's own services (on Raspberry Pi OS, channel 3 is the audio
headset profile).  22 is a good choice.

Bluetooth is Linux only (BlueZ).  Where the dbus and gi Python modules are
present (Raspberry Pi OS has them) an rfcomm link is registered with BlueZ as
a "UMM link" Serial Port service, so clients can find it — macOS will not
open an RFCOMM channel that has no service record.  Otherwise, or with
--no-sdp, it is a plain socket and nothing needs to be installed.  RFCOMM carries a stream of bytes, as
TCP does, so UMM's framing goes over it unchanged.  Bluetooth Low Energy
(L2CAP connection-oriented channels) is the next link to add: Python 3.7's
sockets cannot open one.

Messages (mtype 18 by default; ``--type`` moves it):

    101 DeviceConnected     out  Char link · Char address · AttId device
    102 DeviceDisconnected  out  Char link · Char address · AttId device
    103 Status              in   —
    104 StatusReply         out  reply to 103 · JSON connections

``address`` is the device's Bluetooth address (or ``ip:port`` for tcp);
``AttId`` is the attach id the router gave it.  Together they tie a UMM agent
to the hardware it runs on.

``--allow FILE`` accepts only the device addresses listed in FILE (one per
line, ``#`` comments); without it any device that can connect is relayed.

``--auth`` (security stage 3) requires every device to prove an identity
listed in identities.conf: a challenge in INIT, a signed proof in ATTACH
(umm.core.identity).  A refusal tells the device why (SysDenied), closes the
connection and publishes AuthFailed.

``--enroll always|window`` (with --auth) lets a device that is not listed
yet ask to join with a key pair it made itself.  It is not admitted: the
request is kept in enroll-pending.json beside identities.conf and published
as EnrollRequest with the key's fingerprint.  Once approved — runumm identity
approve NAME, or EnrollApprove from a privileged agent — its next attach
succeeds.  ``window`` takes requests only while an enrollment window is open
(runumm identity enroll --for 2m, or EnrollWindow).

    111 AuthFailed          out  Char link · Char address · Char name · Char reason
    113 EnrollRequest       out  Char name · Char fingerprint · Char link · Char address
    114 EnrollApprove       in   Char name · Char fingerprint · Char tier (optional)
    115 EnrollDeny          in   Char name · Char fingerprint
    116 Enrolled            out  Char name · Char fingerprint · Char tier · Char approved by
    117 EnrollWindow        in   Int seconds (0 closes)

114, 115 and 117 are acted on only from a privileged agent on this router
(its tier fact, asked of the router), whatever [permissions] says.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import struct
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from ..agent import UMMAgent, UMMConnectionError
from ..capability import (make_capability, register_capability_handler,
                          SubtypeSpec, TLVSpec)
from ..cli import standard_parser, parse_standard, apply_permanent
from ..core.messages import MType, UMMSubType
from ..core.tlv import TLV, TLV_ATTID, TLV_STRING, TLV_JSON, TLV_MSG, decode_all
from ..core import identity as idmod
from ..core.ed25519 import verify as ed_verify
from ..core.identity import (CHALLENGE_LEN, META_CHALLENGE, META_ENROLL, META_PROOF,
                             Identity, check_proof, load_identities, proof_message)
from ..core.messages import AttachId, Channel, UMMMsg
from ..core.tlv import TLV_INT
from ..mixins import HeartbeatMixin, ShutdownMixin, VersionMixin

logger = logging.getLogger(__name__)

ST_CONNECTED, ST_DISCONNECTED, ST_STATUS, ST_STATUS_REPLY = 101, 102, 103, 104
ST_AUTH_FAILED = 111            # out: Char link · Char address · Char name · Char reason
ST_ENROLL_REQUEST, ST_ENROLL_APPROVE, ST_ENROLL_DENY = 113, 114, 115
ST_ENROLLED, ST_ENROLL_WINDOW = 116, 117

HEADER = 56          # fixed message header
TLV_HDR = 16
MAX_PAYLOAD = 1024 * 1024


def capability(mtype: int, name: str):
    link = TLVSpec(TLV_STRING, 'link', 'The link the device came in on, e.g. "rfcomm:22".')
    addr = TLVSpec(TLV_STRING, 'address', "The device's address: Bluetooth address, or ip:port.")
    att = TLVSpec(TLV_ATTID, 'device', 'The attach id the router gave the device.')
    _name = TLVSpec(TLV_STRING, 'name', 'The identity name.')
    _why = TLVSpec(TLV_STRING, 'reason', 'Why it was refused.')
    _fp = TLVSpec(TLV_STRING, 'fingerprint', "The device key's fingerprint, e.g. 7F3A-91C2-04BD.")
    _tier = TLVSpec(TLV_STRING, 'tier', 'authenticated (default) or privileged.')
    return make_capability(
        what='Link', instance=name, mtype=mtype,
        description='Lets agents reach the router over other links (Bluetooth): '
                    'copies each connection to the router unchanged, and reports '
                    'which device is which agent.',
        subtypes=[
            SubtypeSpec(ST_CONNECTED, 'DeviceConnected', 'A device connected and attached.',
                        'out', output_tlvs=[link, addr, att]),
            SubtypeSpec(ST_DISCONNECTED, 'DeviceDisconnected', 'A device went away.',
                        'out', output_tlvs=[link, addr, att]),
            SubtypeSpec(ST_STATUS, 'Status', 'Ask for the current connections.', 'in',
                        response_subtype=ST_STATUS_REPLY),
            SubtypeSpec(ST_STATUS_REPLY, 'StatusReply', 'The listeners and connections.',
                        'out', output_tlvs=[TLVSpec(TLV_JSON, 'status', 'JSON document.')],
                        responds_to=ST_STATUS),
            SubtypeSpec(ST_AUTH_FAILED, 'AuthFailed', 'A device could not prove an identity '
                        '(--auth).', 'out', output_tlvs=[link, addr, _name, _why]),
            SubtypeSpec(ST_ENROLL_REQUEST, 'EnrollRequest', 'A device asks to join with a key '
                        'it made (--enroll); approve with EnrollApprove.', 'out',
                        output_tlvs=[_name, _fp, link, addr]),
            SubtypeSpec(ST_ENROLL_APPROVE, 'EnrollApprove', 'Admit a waiting device '
                        '(privileged agents only).', 'in', input_tlvs=[_name, _fp, _tier]),
            SubtypeSpec(ST_ENROLL_DENY, 'EnrollDeny', 'Drop a waiting request '
                        '(privileged agents only).', 'in', input_tlvs=[_name, _fp]),
            SubtypeSpec(ST_ENROLLED, 'Enrolled', 'A device was admitted.', 'out',
                        output_tlvs=[_name, _fp, _tier,
                                     TLVSpec(TLV_STRING, 'by', 'Who approved it.')]),
            SubtypeSpec(ST_ENROLL_WINDOW, 'EnrollWindow', 'Take requests for this many '
                        'seconds; 0 closes (privileged agents only).', 'in',
                        input_tlvs=[TLVSpec(TLV_INT, 'seconds', 'How long.')]),
        ],
        author='Philip Braham',
    )


# ── links ─────────────────────────────────────────────────────────────────────

class Link:
    """One --listen specification and its listening socket."""

    def __init__(self, spec: str) -> None:
        self.spec = spec
        kind, _, rest = spec.partition(':')
        self.kind = kind.lower()
        if not rest:
            raise ValueError(f"--listen {spec!r}: expected KIND:VALUE, e.g. rfcomm:22")
        if self.kind == 'tcp':
            port, _, host = rest.partition('@')
            self.family, self.proto = socket.AF_INET, 0
            self.addr = (host or '0.0.0.0', int(port))
        elif self.kind == 'rfcomm':
            if not hasattr(socket, 'AF_BLUETOOTH'):
                raise ValueError(f"--listen {spec!r}: Bluetooth sockets need Linux (BlueZ)")
            ch = int(rest)
            if not 1 <= ch <= 30:
                raise ValueError(f"--listen {spec!r}: RFCOMM channel must be 1-30")
            self.family, self.proto = socket.AF_BLUETOOTH, socket.BTPROTO_RFCOMM
            self.addr = (socket.BDADDR_ANY, ch)
        else:
            raise ValueError(f"--listen {spec!r}: unknown link {kind!r} (tcp, rfcomm)")
        self.sock: Optional[socket.socket] = None
        self.via = ''

    def describe(self) -> str:
        return f"{self.bound} ({self.via})" if self.via else self.bound

    def open(self) -> None:
        s = socket.socket(self.family, socket.SOCK_STREAM, self.proto)
        if self.kind == 'tcp':
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(self.addr)
        s.listen(8)
        self.sock = s

    @property
    def bound(self) -> str:
        """The spec with the real port (tcp:0 binds a free one)."""
        if self.kind == 'tcp' and self.sock is not None:
            return f"tcp:{self.sock.getsockname()[1]}"
        return self.spec

    def address(self, peer) -> str:
        """ip:port for tcp; the Bluetooth address (AA:BB:CC:DD:EE:FF) otherwise."""
        if self.kind == 'tcp':
            return f"{peer[0]}:{peer[1]}"
        return str(peer[0]).upper()


class BluezProfile:
    """An RFCOMM link served through BlueZ's ProfileManager (Linux, D-Bus).

    Registers a Serial Port profile on the link's channel.  BlueZ publishes
    the service record, listens on the channel itself, and passes each
    incoming connection to NewConnection as a file descriptor, which is
    relayed like any other.  Needs the dbus and gi (GLib) Python modules,
    which Raspberry Pi OS and most Linux desktops have.
    """

    SPP_UUID = '00001101-0000-1000-8000-00805f9b34fb'

    @staticmethod
    def available() -> bool:
        try:
            import dbus                      # noqa: F401
            import dbus.mainloop.glib        # noqa: F401
            from gi.repository import GLib   # noqa: F401
            return True
        except Exception:
            return False

    def __init__(self, relay: 'Relay', link: Link) -> None:
        self.relay, self.link = relay, link
        self.channel = link.addr[1]
        self.path = f'/net/braham/umm/link/rfcomm{self.channel}'

    def register(self) -> None:
        import dbus
        import dbus.service
        import dbus.mainloop.glib
        from gi.repository import GLib
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        bus = dbus.SystemBus()
        outer = self

        class _Profile(dbus.service.Object):
            @dbus.service.method('org.bluez.Profile1', in_signature='oha{sv}', out_signature='')
            def NewConnection(self, device, fd, props):
                address = str(device).rsplit('/dev_', 1)[-1].replace('_', ':').upper()
                sock = socket.socket(fileno=fd.take())
                sock.setblocking(True)
                outer.relay.incoming(outer.link, sock, address)

            @dbus.service.method('org.bluez.Profile1', in_signature='o', out_signature='')
            def RequestDisconnection(self, device):
                pass

            @dbus.service.method('org.bluez.Profile1', in_signature='', out_signature='')
            def Release(self):
                pass

        self._obj = _Profile(bus, self.path)
        manager = dbus.Interface(bus.get_object('org.bluez', '/org/bluez'),
                                 'org.bluez.ProfileManager1')
        manager.RegisterProfile(self.path, self.SPP_UUID, {
            'Name': 'UMM link',
            'Role': 'server',
            'Channel': dbus.UInt16(self.channel),
            'RequireAuthentication': False,
            'RequireAuthorization': False,
        })
        threading.Thread(target=GLib.MainLoop().run, daemon=True).start()


# ── one relayed connection ────────────────────────────────────────────────────

class Connection:

    def __init__(self, relay: 'Relay', link: Link, dev: socket.socket, address: str) -> None:
        self.relay, self.link, self.dev, self.address = relay, link, dev, address
        self.router: Optional[socket.socket] = None
        self.attach: Tuple[int, int] = (0, 0)
        self.identity: Optional[str] = None     # proven at attach (--auth)
        self.tier: Optional[str] = None
        self.since = time.time()
        self.bytes_in = self.bytes_out = 0
        self._closed = threading.Event()

    def describe(self) -> dict:
        return {'link': self.link.bound, 'address': self.address,
                'attach_id': f"{self.attach[0]}.{self.attach[1]}",
                'identity': self.identity, 'tier': self.tier,
                'since': self.since, 'to_router': self.bytes_in, 'to_device': self.bytes_out}

    def run(self) -> None:
        try:
            if self.relay.link_socket:
                # The router's link socket: it knows the device came through
                # a link plug-in, and will accept facts about it.
                self.router = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.router.settimeout(10)
                self.router.connect(self.relay.link_socket)
            else:
                self.router = socket.create_connection((self.relay.host, self.relay.port),
                                                       timeout=10)
                self.router.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.router.settimeout(None)
            first = self._read_message(self.router)      # the router's INIT
            if first is None:
                raise OSError('router closed before INIT')
            self.attach = self._attach_id(first)
        except OSError as exc:
            logger.warning("%s from %s: cannot reach the router at %s: %s",
                           self.link.bound, self.address, self.relay.router_where, exc)
            self.close()
            return
        try:
            if self.relay.auth:
                # Authenticate: challenge in the INIT, proof in the ATTACH.
                # Facts (identity, tier) go to the router before the ATTACH,
                # so the device is never attached without them.
                challenge = os.urandom(CHALLENGE_LEN)
                init = _with_challenge(first, challenge,
                                       idmod.install_salt(self.relay.args.identities))
                self.dev.sendall(init)
                self.bytes_out += len(init)
                self.dev.settimeout(15)
                attach = self._read_message(self.dev)
                self.dev.settimeout(None)
                ok, name, why = self.relay.check_attach(attach, challenge, self.attach,
                                                        self)
                if not ok:
                    self.relay.auth_failed(self, name, why)
                    self.tell_device(why)
                    self.close()
                    return
                self.identity, self.tier = name, self.relay.identities[name].tier
                self.relay.connected(self)
                self.router.sendall(attach)
                self.bytes_in += len(attach)
            else:
                self.dev.sendall(first)
                self.bytes_out += len(first)
                self.relay.connected(self)
        except (OSError, ValueError) as exc:
            logger.warning("%s from %s: %s", self.link.bound, self.address, exc)
            self.close()
            return
        t = threading.Thread(target=self._pump, args=(self.router, self.dev, 'out'), daemon=True)
        t.start()
        self._pump(self.dev, self.router, 'in')
        t.join(timeout=2)
        self.relay.disconnected(self)

    def tell_device(self, text: str) -> None:
        """Say why, before closing: SysDenied (UMM, 103), as the router would."""
        msg = UMMMsg(attach_id=AttachId(self.attach[0], self.attach[1]),
                     origin=AttachId(self.attach[0], 0),
                     mtype=int(MType.UMM), subtype=int(UMMSubType.SYS_DENIED),
                     channel=int(Channel.APP),
                     tdata=TLV(type_id=TLV_MSG, value=_text(text).encode()))
        try:
            self.dev.sendall(msg.encode())
            time.sleep(0.1)                 # let it arrive before the close
        except OSError:
            pass

    def _pump(self, src: socket.socket, dst: socket.socket, direction: str) -> None:
        try:
            while not self._closed.is_set():
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
                if direction == 'in':
                    self.bytes_in += len(data)
                else:
                    self.bytes_out += len(data)
        except OSError:
            pass
        self.close()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        for s in (self.dev, self.router):
            if s is None:
                continue
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    @staticmethod
    def _read_exact(s: socket.socket, n: int) -> Optional[bytes]:
        buf = b''
        while len(buf) < n:
            chunk = s.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _read_message(self, s: socket.socket) -> Optional[bytes]:
        head = self._read_exact(s, HEADER + TLV_HDR)
        if head is None:
            return None
        length = struct.unpack('!I', head[HEADER + 12:HEADER + 16])[0]
        if length > MAX_PAYLOAD:
            raise OSError(f'router declared {length} bytes')
        body = self._read_exact(s, length + (4 - length % 4) % 4) if length else b''
        return None if body is None else head + body

    @staticmethod
    def _attach_id(msg: bytes) -> Tuple[int, int]:
        """The AttId in the router's INIT (router id, attach id)."""
        try:
            outer_type = struct.unpack('!I', msg[HEADER:HEADER + 4])[0]
            length = struct.unpack('!I', msg[HEADER + 12:HEADER + 16])[0]
            if outer_type == TLV_MSG:
                for t in decode_all(msg[HEADER + TLV_HDR:HEADER + TLV_HDR + length]):
                    if t.type_id == TLV_ATTID and len(t.value) >= 8:
                        return struct.unpack('!II', t.value[:8])
        except Exception:
            pass
        return (0, 0)


# ── the relay agent ───────────────────────────────────────────────────────────

class Relay(VersionMixin, ShutdownMixin, HeartbeatMixin):

    def __init__(self, args) -> None:
        self.args = args
        self.mtype = args.type
        self.host, self.port = args.host, args.port
        self.links = [Link(spec) for spec in args.listen]
        self.allow: Optional[set] = self._load_allow(args.allow) if args.allow else None
        self.auth = bool(args.auth)
        self.identities = {}
        if self.auth:
            if not args.link_dir:
                raise ValueError("--auth needs --link-dir: the proven identity is recorded "
                                 "with the router as facts")
            self.identities = load_identities(args.identities)
        self.enroll = args.enroll
        if self.enroll != 'off' and not self.auth:
            raise ValueError("--enroll needs --auth")
        self.pending_file = idmod.pending_path(args.identities)
        self.window_file = idmod.window_path(args.identities)
        self._lists: List[list] = []                  # ListAgents replies
        self._lists_cv = threading.Condition()
        self.conns: List[Connection] = []
        self.lock = threading.Lock()
        self.agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                              agent_mtype=self.mtype, reconnect=True)
        apply_permanent(self.agent, args)
        # The router's link sockets, if we were given its link directory:
        # devices go through link.sock, and this agent attaches on
        # link-control.sock so the router accepts our facts.
        self.link_socket: Optional[str] = None
        if args.link_dir:
            if not hasattr(socket, 'AF_UNIX'):
                raise ValueError("--link-dir needs Unix sockets, which this platform lacks")
            self.link_socket = os.path.join(args.link_dir, 'link.sock')
            self.agent.unix_path = os.path.join(args.link_dir, 'link-control.sock')
        self.router_where = self.link_socket or f"{self.host}:{self.port}"

    @staticmethod
    def _load_allow(path: str) -> set:
        with open(path, encoding='utf-8') as f:
            return {ln.split('#', 1)[0].strip().upper() for ln in f
                    if ln.split('#', 1)[0].strip()}

    def start(self) -> None:
        a = self.agent
        a.connect()
        a.register_request(self.mtype, ST_STATUS, self._on_status)   # app bus and SERVICE
        register_capability_handler(a, capability(self.mtype, self.args.name))
        self.register_version_handler(a, self.mtype)
        self.register_shutdown_handler(a, self.mtype)
        self.register_heartbeat_handler(a, self.mtype)
        if self.enroll != 'off':
            for st, fn in ((ST_ENROLL_APPROVE, self._on_approve),
                           (ST_ENROLL_DENY, self._on_deny),
                           (ST_ENROLL_WINDOW, self._on_window)):
                a.register_request(self.mtype, st, self._privileged(fn))
            a.register(int(MType.UMM), int(UMMSubType.LIST_AGENTS_RESPONSE),
                       self._on_list, channel=int(Channel.SERVICE))
        for link in self.links:
            # RFCOMM through BlueZ when it is there: BlueZ publishes a Serial
            # Port service record (macOS will not open a channel without one)
            # and hands each connection over.  Otherwise a plain socket.
            if link.kind == 'rfcomm' and not self.args.no_sdp and BluezProfile.available():
                BluezProfile(self, link).register()
                link.via = 'BlueZ, with a service record'
                continue
            link.open()
            threading.Thread(target=self._accept, args=(link,), daemon=True).start()
        logger.info("umm_link on mtype %d: %s -> router %s%s%s", self.mtype,
                    ', '.join(l.describe() for l in self.links), self.router_where,
                    '' if self.link_socket else ' (no --link-dir: facts are not recorded)',
                    '' if self.allow is None else f" ({len(self.allow)} allowed device(s))")
        print("listening: " + ' '.join(l.bound for l in self.links), flush=True)

    def _accept(self, link: Link) -> None:
        while True:
            try:
                dev, peer = link.sock.accept()
            except OSError:
                return
            self.incoming(link, dev, link.address(peer))

    def incoming(self, link: Link, dev: socket.socket, address: str) -> None:
        """A device has connected on a link: check it, then relay it."""
        # A tcp entry may name the host alone (127.0.0.1) or host:port
        host = address.rsplit(':', 1)[0] if link.kind == 'tcp' else address
        if self.allow is not None and address.upper() not in self.allow \
                and host.upper() not in self.allow:
            logger.warning("REFUSED %s from %s: not in the allow list", link.bound, address)
            dev.close()
            return
        conn = Connection(self, link, dev, address)
        threading.Thread(target=conn.run, daemon=True).start()

    # called from Connection
    def connected(self, conn: Connection) -> None:
        with self.lock:
            self.conns.append(conn)
        logger.info("%s from %s is attach %d.%d", conn.link.bound, conn.address, *conn.attach)
        self._facts(conn)
        self._event(ST_CONNECTED, conn)

    def disconnected(self, conn: Connection) -> None:
        with self.lock:
            if conn in self.conns:
                self.conns.remove(conn)
        logger.info("%s from %s (attach %d.%d) disconnected", conn.link.bound, conn.address,
                    *conn.attach)
        self._event(ST_DISCONNECTED, conn)

    def _facts(self, conn: Connection) -> None:
        """Tell the router what we know about the device (AttachFacts, UMM 116)."""
        if not self.link_socket:
            return
        facts = [f"link={conn.link.bound}", f"address={conn.address}"]
        if conn.identity:
            facts += [f"identity={conn.identity}", f"tier={conn.tier}"]
        try:
            self.agent.send(int(MType.UMM), int(UMMSubType.ATTACH_FACTS), [
                TLV(type_id=TLV_ATTID, value=struct.pack('!II', *conn.attach))]
                + [_text(f) for f in facts])
        except Exception as exc:
            logger.warning("facts for attach %d.%d not sent: %s", *conn.attach, exc)

    # ── authentication (--auth) ───────────────────────────────────────────────

    def check_attach(self, attach: Optional[bytes], challenge: bytes,
                     att: Tuple[int, int],
                     conn: Optional[Connection] = None) -> Tuple[bool, str, str]:
        """(ok, identity name, reason) for the device's ATTACH."""
        if attach is None:
            return False, '', 'closed before attaching'
        mtype, subtype = struct.unpack('!ii', attach[44:52])
        if mtype != int(MType.UMM) or subtype != int(UMMSubType.ATTACH):
            return False, '', f'first message was ({mtype},{subtype}), not ATTACH'
        length = struct.unpack('!I', attach[HEADER + 12:HEADER + 16])[0]
        name, proof, offered = '', None, None
        for t in decode_all(attach[HEADER + TLV_HDR:HEADER + TLV_HDR + length]):
            if t.type_id == 15:                     # LogId: process \0 login \0 password
                parts = bytes(t.value).split(b'\x00')
                name = parts[1].decode('utf-8', 'replace') if len(parts) > 1 else ''
            elif t.type_id == 1 and t.meta == META_PROOF:
                proof = bytes(t.value)
            elif t.type_id == 1 and t.meta == META_ENROLL:
                offered = bytes(t.value)
        if not name:
            return False, '', 'no identity given'
        if proof is None:
            return False, name, 'no proof of identity'
        try:
            self.identities = load_identities(self.args.identities)   # picks up new ones
        except (OSError, ValueError) as exc:
            return False, name, f'cannot read {self.args.identities}: {exc}'
        if name not in self.identities:
            if offered is not None and self.enroll != 'off' and conn is not None:
                return False, name, self._enroll_request(conn, name, offered, proof,
                                                         challenge, att)
            return False, name, 'unknown identity'
        if offered is not None and offered != self.identities[name].public:
            return False, name, 'name already taken'
        if not check_proof(self.identities[name], challenge, att[0], att[1], name, proof):
            return False, name, 'proof does not match'
        return True, name, ''

    # ── enrollment (--enroll) ─────────────────────────────────────────────────

    def accepting(self) -> bool:
        return self.enroll == 'always' or (self.enroll == 'window' and
                                           idmod.window_left(self.window_file) > 0)

    def _enroll_request(self, conn: Connection, name: str, public: bytes, proof: bytes,
                        challenge: bytes, att: Tuple[int, int]) -> str:
        """A device offering a new key: record the request.  Returns the
        reason the device is told (it is not admitted either way)."""
        if not idmod.valid_name(name):
            return 'not a valid identity name'
        if len(public) != 32 or not ed_verify(public, proof_message(challenge, att[0],
                                                                    att[1], name), proof):
            return 'enrollment proof does not match its key'
        if not self.accepting():
            return 'unknown identity (enrollment is closed)'
        fp = idmod.fingerprint(public)
        with self.lock:
            r = idmod.add_pending(self.pending_file, name, public, conn.link.bound,
                                  conn.address, by=self.args.name)
        if r is None:
            return 'too many enrollment requests waiting'
        if r['new']:
            logger.warning("ENROLL request from %s on %s: '%s', fingerprint %s — approve with: "
                           "runumm identity approve %s", conn.address, conn.link.bound,
                           name, fp, name)
            try:
                self.agent.send(self.mtype, ST_ENROLL_REQUEST, [
                    _text(name), _text(fp), _text(conn.link.bound), _text(conn.address)])
            except Exception as exc:
                logger.debug("EnrollRequest not sent: %s", exc)
        return f'enrollment requested, fingerprint {fp} — waiting for approval'

    def _privileged(self, fn):
        """Act on fn(msg, approver) only for a privileged agent on this router.
        Asks the router for the sender's facts (ListAgents), off the agent's
        own thread so the reply can arrive."""
        def handler(msg):
            def check():
                who = self._sender_facts(msg)
                if who is None or who.get('tier') != 'privileged':
                    logger.warning("IGNORED (%d,%d) from attach %d.%d: needs a privileged "
                                   "identity (sender is %s)", msg.mtype, msg.subtype,
                                   msg.origin.router, msg.origin.id,
                                   (who or {}).get('tier', 'unknown'))
                    return
                try:
                    fn(msg, who.get('identity', ''))
                except Exception as exc:
                    logger.warning("(%d,%d): %s", msg.mtype, msg.subtype, exc)
            threading.Thread(target=check, daemon=True).start()
        return handler

    def _on_list(self, msg) -> None:
        if msg.origin.id != 0:                  # only the router's answer counts
            return
        try:
            doc = json.loads(decode_all(msg.tdata.value)[0].value.rstrip(b'\x00'))
        except Exception:
            return
        with self._lists_cv:
            self._lists.append(doc.get('agents', []))
            self._lists_cv.notify_all()

    def _sender_facts(self, msg) -> Optional[dict]:
        if msg.origin.router != self.agent.attach_id.router:
            return None                          # from beyond a bridge: never
        with self._lists_cv:
            n = len(self._lists)
            self.agent.send(int(MType.UMM), int(UMMSubType.LIST_AGENTS),
                            channel=int(Channel.SERVICE))
            if not self._lists_cv.wait_for(lambda: len(self._lists) > n, timeout=5):
                return None
            agents = self._lists[-1]
            del self._lists[:-1]
        for a in agents:
            if a.get('attach_id') == msg.origin.id:
                return a.get('facts', {})
        return None

    @staticmethod
    def _texts(msg) -> List[str]:
        try:
            return [bytes(t.value).rstrip(b'\x00').decode('utf-8', 'replace')
                    for t in decode_all(msg.tdata.value) if t.type_id == TLV_STRING]
        except Exception:
            return []

    def _mine(self, name: str, fp: str) -> bool:
        """A request this umm_link recorded (several may share the files)."""
        return any(r.get('by') == self.args.name
                   for r in idmod.find_pending(self.pending_file, name, fp))

    def _on_approve(self, msg, approver: str) -> None:
        t = self._texts(msg) + ['', '', '']
        name, fp, tier = t[0], t[1], t[2] or 'authenticated'
        if not self._mine(name, fp):
            return
        with self.lock:
            ident = idmod.approve(self.args.identities, name, fp or None, tier)
        fp = idmod.fingerprint(ident.public)
        logger.warning("ENROLLED '%s' (%s) as %s, approved by %s", name, fp, tier,
                       approver or 'a privileged agent')
        self.agent.send(self.mtype, ST_ENROLLED,
                        [_text(name), _text(fp), _text(tier), _text(approver)])

    def _on_deny(self, msg, approver: str) -> None:
        t = self._texts(msg) + ['', '']
        if not self._mine(t[0], t[1]):
            return
        with self.lock:
            gone = idmod.remove_pending(self.pending_file, t[0], t[1] or None)
        for r in gone:
            logger.warning("ENROLL request '%s' (%s) denied by %s", r['name'],
                           r['fingerprint'], approver or 'a privileged agent')

    def _on_window(self, msg, approver: str) -> None:
        secs = 0
        for t in decode_all(msg.tdata.value):
            if t.type_id == TLV_INT:
                secs = struct.unpack('!i', t.value[:4])[0]
                break
        secs = max(0, min(secs, 24 * 3600))
        idmod.open_window(self.window_file, secs)
        logger.warning("Enrollment window %s by %s", f"open for {secs}s" if secs else 'closed',
                       approver or 'a privileged agent')

    def auth_failed(self, conn: Connection, name: str, why: str) -> None:
        logger.warning("AUTH FAILED %s from %s%s: %s", conn.link.bound, conn.address,
                       f" as '{name}'" if name else '', why)
        try:
            self.agent.send(self.mtype, ST_AUTH_FAILED,
                            [_text(conn.link.bound), _text(conn.address), _text(name), _text(why)])
        except Exception as exc:
            logger.debug("AuthFailed not sent: %s", exc)

    def _event(self, subtype: int, conn: Connection) -> None:
        try:
            self.agent.send(self.mtype, subtype, [
                _text(conn.link.bound), _text(conn.address),
                TLV(type_id=TLV_ATTID, value=struct.pack('!II', *conn.attach))])
        except Exception as exc:                    # router briefly away: just log
            logger.debug("event not sent: %s", exc)

    def _on_status(self, msg) -> None:
        with self.lock:
            doc = {'listening': [l.bound for l in self.links],
                   'router': f"{self.host}:{self.port}",
                   'allow_list': None if self.allow is None else sorted(self.allow),
                   'auth': self.auth, 'enroll': self.enroll,
                   'enroll_window': round(idmod.window_left(self.window_file)),
                   'pending': [{k: r[k] for k in ('name', 'fingerprint', 'link', 'address')}
                               for r in idmod.load_pending(self.pending_file)]
                              if self.enroll != 'off' else [],
                   'connections': [c.describe() for c in self.conns]}
        self.agent.reply(msg, self.mtype, ST_STATUS_REPLY,
                        [TLV(type_id=TLV_JSON, value=json.dumps(doc).encode() + b'\x00')])

    def run(self) -> None:
        self.agent.run()


def _with_challenge(init: bytes, challenge: bytes, salt: Optional[bytes] = None) -> bytes:
    """The router's INIT with a Challenge field (and, if this installation
    has password identities, its Salt) added to its payload."""
    length = struct.unpack('!I', init[HEADER + 12:HEADER + 16])[0]
    inner = init[HEADER + TLV_HDR:HEADER + TLV_HDR + length]
    inner += TLV(type_id=1, value=challenge, meta=META_CHALLENGE).encode()
    if salt:
        inner += TLV(type_id=1, value=salt, meta=idmod.META_SALT).encode()
    return init[:HEADER] + TLV(type_id=TLV_MSG, value=inner).encode()


def _text(s: str) -> TLV:
    return TLV(type_id=TLV_STRING, value=s.encode('utf-8', 'replace') + b'\x00')


def main(argv=None) -> int:
    p = standard_parser('Let agents reach the router over Bluetooth and other links '
                        '(umm_link).', default_type=int(MType.LINK), default_name='umm_link')
    p.add_argument('--listen', action='append', default=[], metavar='KIND:VALUE',
                   help='A link to accept devices on: tcp:PORT[@HOST] or rfcomm:CHANNEL '
                        '(repeatable)')
    p.add_argument('--link-dir', metavar='DIR',
                   help="The router's link directory (runumm passes it): devices are "
                        "connected through its link socket and their facts recorded")
    p.add_argument('--allow', metavar='FILE',
                   help='Accept only the device addresses listed in FILE')
    p.add_argument('--auth', action='store_true',
                   help='Require every device to prove an identity listed in the identities '
                        'file (security stage 3): a challenge in INIT, a signed proof in ATTACH')
    p.add_argument('--identities', default='identities.conf', metavar='FILE',
                   help='Identities for --auth (default: identities.conf, beside umm.conf)')
    p.add_argument('--enroll', choices=('off', 'always', 'window'), default='off',
                   help='With --auth: let an unlisted device ask to join with a key it made; '
                        'admitted only once approved (runumm identity approve NAME).  window: '
                        'only while an enrollment window is open (runumm identity enroll)')
    p.add_argument('--no-sdp', action='store_true',
                   help='For rfcomm links, use a plain socket rather than registering '
                        'a Serial Port service with BlueZ (macOS clients need the record)')
    args = parse_standard(p, argv)
    logger.setLevel(logging.INFO)
    if not args.listen:
        print("umm_link: give at least one --listen, e.g. --listen rfcomm:22", file=sys.stderr)
        return 2
    try:
        relay = Relay(args)
    except (ValueError, OSError) as exc:
        print(f"umm_link: {exc}", file=sys.stderr)
        return 2
    try:
        relay.start()
    except UMMConnectionError as exc:
        print(f"umm_link: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"umm_link: cannot listen: {exc}", file=sys.stderr)
        return 1
    try:
        relay.run()
    except KeyboardInterrupt:
        pass
    return 0


def _main() -> None:
    sys.exit(main())


if __name__ == '__main__':
    _main()
