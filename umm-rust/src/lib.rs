//! A UMM agent in plain Rust.
//!
//! No dependencies: just `std::net::TcpStream` and big-endian byte packing.
//! Everything here follows the wire format in Volume 2 (Chapter 2, Appendix B,
//! Appendix E) and the steps in Volume 3, Chapter 11, so it doubles as a worked
//! example of writing a UMM agent in any language.
//!
//! ```no_run
//! use umm::{Agent, Field, Options};
//!
//! let opts = Options::from_args("RustAgent", 5001);
//! let mut agent = Agent::connect(&opts)?;
//! agent.subscribe(5001, 101, umm::CH_APP, &[], |msg, bus| {
//!     let tank = msg.int(0).unwrap_or(0);
//!     let on = msg.bool(0).unwrap_or(false);
//!     let _ = bus.publish(5001, 102, &[Field::int(tank).meta(4), Field::bool(on).meta(4)]);
//! })?;
//! agent.run()?;
//! # Ok::<(), std::io::Error>(())
//! ```
//!
//! [`Agent`] owns the receiving side and calls your closures; [`Bus`] is the
//! sending side. A `Bus` is cheap to clone and can be used from other threads,
//! so a gateway can publish from a device thread while `run()` dispatches.

pub mod ed25519;
pub mod seal;

use std::collections::HashMap;
use std::io::{self, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

// ── TLV type ids (Volume 2, Table 3.1) ───────────────────────────────────────
pub const TERM: u32 = 0;
pub const RAW: u32 = 1;
pub const INT: u32 = 2;
pub const UINT: u32 = 3;
pub const SHORT: u32 = 4;
pub const USHORT: u32 = 5;
pub const FLOAT: u32 = 6;
pub const BOOL: u32 = 7;
pub const CHAR: u32 = 8;
/// Also the container that wraps a message's payload.
pub const MSG: u32 = 11;
pub const ATTID: u32 = 12;
pub const LOGID: u32 = 15;
pub const ROUTERID: u32 = 17;
/// Meta of the RouterId a bridge adds to a copy: the router it came from.
pub const META_SOURCE_ROUTER: u32 = 1;
pub const JSON: u32 = 18;
pub const SUBSPEC: u32 = 19;
/// 32 flags, unsigned; matched with [`Op::And`], [`Op::Or`], [`Op::Nand`], [`Op::Nor`].
pub const BITS: u32 = 20;
/// Signed 64-bit integer: the Int for numbers past 32 bits.
pub const LONG: u32 = 22;

// ── Channels (Volume 2, Table 4.1) ───────────────────────────────────────────
pub const CH_ALL: u8 = 0;
pub const CH_APP: u8 = 1;
/// Where a bridge publishes what it forwards from another router (Volume 2, §8.10).
pub const CH_BRIDGE: u8 = 7;
/// Same meanings as [`CH_APP`], for requests and their replies: a request
/// asked on SERVICE is answered on SERVICE, keeping housekeeping off the app bus.
pub const CH_SERVICE: u8 = 8;
/// Only identities the router lists may send or subscribe here: see [`Bus::protected`].
pub const CH_PROTECTED: u8 = 9;
/// Video, and anything else as large and constant: the same meanings as
/// [`CH_APP`]. A subscription on [`CH_ALL`] does not receive it.
pub const CH_VIDEO: u8 = 10;

// ── Router control: mtype 1 (Volume 2, Table 7.2 / Appendix E.2) ─────────────
pub const MT_UMM: i32 = 1;
pub const ST_INIT: i32 = 0;
pub const ST_ATTACH: i32 = 1;
pub const ST_ATTACH_CONFIRM: i32 = 2;
pub const ST_PROTECTED_ACCESS: i32 = 60;
pub const ST_DETACH: i32 = 3;
pub const ST_REGISTER: i32 = 4;
pub const ST_SYS_ERROR: i32 = 100;
pub const ST_SYS_DENIED: i32 = 103;

// Identities (security, Security Guide, Chapter 12): meta words on Raw fields
pub const META_CHALLENGE: u32 = 0x5543_0001; // in INIT, from an authenticating link
pub const META_PROOF: u32 = 0x5543_0002;     // in ATTACH: the signed proof

pub const HEADER_SIZE: usize = 56;
pub const TLV_HEADER: usize = 16;
/// Volume 2, §5.5: a peer declaring more than this is not to be trusted.
pub const MAX_PAYLOAD: usize = 1024 * 1024;

/// Match operators for subscription criteria (Volume 2, Table 3.2).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum Op {
    Eq = 0,
    Ne = 1,
    Gt = 2,
    Lt = 3,
    Ge = 4,
    Le = 5,
    /// Bits: every bit in the mask is set (`value & mask == mask`).
    And = 14,
    /// Bits: at least one bit in the mask is set (`value & mask != 0`).
    Or = 15,
    /// Bits: at least one bit in the mask is clear (`value & mask != mask`).
    Nand = 16,
    /// Bits: no bit in the mask is set (`value & mask == 0`).
    Nor = 17,
    /// Present, but not compared.
    Ignore = 0xFFFF_FFFF,
}

/// The channel to answer `request` on: [`CH_SERVICE`] if it was asked there,
/// otherwise `default` (the reply's usual channel).
pub fn reply_channel(request: &Message, default: u8) -> u8 {
    if request.channel == CH_SERVICE { CH_SERVICE } else { default }
}

/// Values are padded to a 4-byte boundary on the wire.
fn pad(n: usize) -> usize {
    (4 - n % 4) % 4
}

fn err<T>(text: impl Into<String>) -> io::Result<T> {
    Err(io::Error::new(io::ErrorKind::InvalidData, text.into()))
}

// ═════════════════════════════════════════════════════════════════════════════
// Fields
// ═════════════════════════════════════════════════════════════════════════════

/// One typed field (a TLV). `value` holds the bytes as they travel, unpadded.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Field {
    pub type_id: u32,
    /// A match operator; used only in subscription criteria.
    pub match_word: u32,
    /// The semantic qualifier, e.g. 4 = index for an Int (umm/core/meta.py).
    pub meta: u32,
    pub value: Vec<u8>,
}

impl Field {
    pub fn new(type_id: u32, value: Vec<u8>) -> Field {
        Field { type_id, match_word: 0, meta: 0, value }
    }
    pub fn int(v: i32) -> Field { Field::new(INT, v.to_be_bytes().to_vec()) }
    pub fn uint(v: u32) -> Field { Field::new(UINT, v.to_be_bytes().to_vec()) }
    /// A set of 32 flags. In criteria, the value is the mask: `Field::bits(0b101).matching(Op::And)`.
    pub fn bits(v: u32) -> Field { Field::new(BITS, v.to_be_bytes().to_vec()) }
    pub fn float(v: f64) -> Field { Field::new(FLOAT, v.to_be_bytes().to_vec()) }
    pub fn long(v: i64) -> Field { Field::new(LONG, v.to_be_bytes().to_vec()) }
    /// Four bytes, 0 or 1, as the Python library sends it.
    pub fn bool(v: bool) -> Field { Field::new(BOOL, (v as u32).to_be_bytes().to_vec()) }
    /// UTF-8 text plus a NUL, which counts in the length.
    pub fn string(v: &str) -> Field {
        let mut b = v.as_bytes().to_vec();
        b.push(0);
        Field::new(CHAR, b)
    }
    pub fn raw(v: &[u8]) -> Field { Field::new(RAW, v.to_vec()) }
    /// A router id, `site.node`, as two 16-bit values. Put it first in the
    /// criteria of a channel-7 subscription to receive from a far router.
    pub fn router_id(site: u16, node: u16) -> Field {
        let mut b = site.to_be_bytes().to_vec();
        b.extend_from_slice(&node.to_be_bytes());
        Field::new(ROUTERID, b)
    }

    /// Set the meta word.
    pub fn meta(mut self, meta: u32) -> Field { self.meta = meta; self }
    /// Set the match operator, making this a subscription criterion.
    pub fn matching(mut self, op: Op) -> Field { self.match_word = op as u32; self }

    fn word(&self, i: usize) -> Option<[u8; 4]> {
        self.value.get(i..i + 4).map(|s| s.try_into().unwrap())
    }
    pub fn as_int(&self) -> Option<i32> { self.word(0).map(i32::from_be_bytes) }
    pub fn as_uint(&self) -> Option<u32> { self.word(0).map(u32::from_be_bytes) }
    pub fn as_long(&self) -> Option<i64> {
        self.value.get(..8).map(|s| i64::from_be_bytes(s.try_into().unwrap()))
    }
    pub fn as_float(&self) -> Option<f64> {
        self.value.get(..8).map(|s| f64::from_be_bytes(s.try_into().unwrap()))
    }
    /// Any non-zero byte is true: older C agents sent a single byte.
    pub fn as_bool(&self) -> bool { self.value.iter().any(|&b| b != 0) }
    /// Text, without the trailing NUL(s).
    pub fn as_str(&self) -> Option<&str> {
        let end = self.value.iter().rposition(|&b| b != 0).map_or(0, |i| i + 1);
        std::str::from_utf8(&self.value[..end]).ok()
    }
    pub fn as_router_id(&self) -> Option<(u16, u16)> {
        let v = self.value.get(..4)?;
        Some((u16::from_be_bytes([v[0], v[1]]), u16::from_be_bytes([v[2], v[3]])))
    }

    /// The wire form: type, match, meta, length, then the padded value.
    pub fn encode_into(&self, out: &mut Vec<u8>) {
        for w in [self.type_id, self.match_word, self.meta, self.value.len() as u32] {
            out.extend_from_slice(&w.to_be_bytes());
        }
        out.extend_from_slice(&self.value);
        out.resize(out.len() + pad(self.value.len()), 0);
    }
}

/// Encode fields back to back (a payload, or subscription criteria).
pub fn encode_fields(fields: &[Field]) -> Vec<u8> {
    let mut out = Vec::new();
    for f in fields {
        f.encode_into(&mut out);
    }
    out
}

/// Decode back-to-back fields, stopping at a terminator or the end.
pub fn decode_fields(bytes: &[u8]) -> Vec<Field> {
    let mut fields = Vec::new();
    let mut off = 0;
    let be = |o: usize| u32::from_be_bytes(bytes[o..o + 4].try_into().unwrap());
    while off + TLV_HEADER <= bytes.len() {
        let (type_id, match_word, meta, len) = (be(off), be(off + 4), be(off + 8), be(off + 12) as usize);
        if type_id == TERM {
            break;
        }
        off += TLV_HEADER;
        let end = (off + len).min(bytes.len());
        fields.push(Field { type_id, match_word, meta, value: bytes[off..end].to_vec() });
        off += len + pad(len);
    }
    fields
}

// ═════════════════════════════════════════════════════════════════════════════
// Messages
// ═════════════════════════════════════════════════════════════════════════════

/// A received message: the header fields an agent usually needs, and the payload.
#[derive(Clone, Debug)]
pub struct Message {
    pub mtype: i32,
    pub subtype: i32,
    pub channel: u8,
    pub flags: i32,
    /// The subscription that matched (0 = from the router itself).
    pub reg_id: i32,
    pub msg_id: i32,
    /// (router, attach id) of the sender.
    pub origin: (u32, u32),
    pub fields: Vec<Field>,
}

impl Message {
    /// The n-th field of the given type.
    pub fn field(&self, type_id: u32, n: usize) -> Option<&Field> {
        self.fields.iter().filter(|f| f.type_id == type_id).nth(n)
    }
    /// The n-th Int, counting only Ints.
    pub fn int(&self, n: usize) -> Option<i32> { self.field(INT, n)?.as_int() }
    pub fn uint(&self, n: usize) -> Option<u32> { self.field(UINT, n)?.as_uint() }
    /// The n-th Bits field, counting only Bits.
    pub fn bits(&self, n: usize) -> Option<u32> { self.field(BITS, n)?.as_uint() }
    pub fn float(&self, n: usize) -> Option<f64> { self.field(FLOAT, n)?.as_float() }
    pub fn long(&self, n: usize) -> Option<i64> { self.field(LONG, n)?.as_long() }
    pub fn bool(&self, n: usize) -> Option<bool> { self.field(BOOL, n).map(Field::as_bool) }
    pub fn string(&self, n: usize) -> Option<&str> { self.field(CHAR, n)?.as_str() }
    /// The far router a bridged message came from: its RouterId[source-router]
    /// (meta 1), which a bridge adds after the fields (or, from bridges before
    /// 2026-11-25, a RouterId first).
    pub fn from_router(&self) -> Option<(u16, u16)> {
        self.source_field().map(|i| self.fields[i].as_router_id()).flatten()
    }
    /// The fields as their sender wrote them: without a bridge's source router.
    pub fn original_fields(&self) -> &[Field] {
        match self.source_field() {
            Some(0) => &self.fields[1..],
            Some(i) => &self.fields[..i],
            None => &self.fields,
        }
    }
    fn source_field(&self) -> Option<usize> {
        let last = self.fields.len().checked_sub(1)?;
        let f = &self.fields[last];
        if f.type_id == ROUTERID && f.meta == META_SOURCE_ROUTER {
            return Some(last);
        }
        (self.fields[0].type_id == ROUTERID).then_some(0)
    }
}

// ═════════════════════════════════════════════════════════════════════════════
// Bus: the sending side
// ═════════════════════════════════════════════════════════════════════════════

struct Writer {
    sock: TcpStream,
    next_msg: i32,
}

/// The sending side of a connection. Clone it freely; clones share the socket.
#[derive(Clone)]
pub struct Bus {
    w: Arc<Mutex<Writer>>,
    attach_id: (u32, u32),
    /// Why CH_PROTECTED may not be used; empty if it may.
    protected_why: Arc<Mutex<String>>,
}

impl Bus {
    /// Publish a message. Nobody is named: the router delivers it to every
    /// subscription it matches.
    pub fn publish(&self, mtype: i32, subtype: i32, fields: &[Field]) -> io::Result<()> {
        self.send(mtype, subtype, fields, CH_APP, 0)
    }

    /// Publish on a particular channel.
    pub fn publish_on(&self, channel: u8, mtype: i32, subtype: i32, fields: &[Field]) -> io::Result<()> {
        self.send(mtype, subtype, fields, channel, 0)
    }

    /// Answer a request: on [`CH_SERVICE`] if it was asked there, otherwise
    /// on the app bus.
    pub fn reply(&self, request: &Message, mtype: i32, subtype: i32, fields: &[Field]) -> io::Result<()> {
        self.send(mtype, subtype, fields, reply_channel(request, CH_APP), 0)
    }

    /// May this agent send and subscribe on [`CH_PROTECTED`]? Only if the
    /// router is UMM 1.5 or later and said so. If not, doing so is an error
    /// and nothing is sent: an older router would hand the message to anyone.
    pub fn protected(&self) -> bool { self.protected_why().is_empty() }

    /// Why [`CH_PROTECTED`] may not be used; empty if it may.
    pub fn protected_why(&self) -> String {
        self.protected_why.lock().unwrap_or_else(|p| p.into_inner()).clone()
    }

    /// The (router, attach id) the router assigned to this connection.
    pub fn attach_id(&self) -> (u32, u32) { self.attach_id }

    /// Header (Volume 2, Table 2.1) + one payload TLV: the fields wrapped in a
    /// single Msg (type 11) TLV, or a lone terminator when there are none.
    fn send(&self, mtype: i32, subtype: i32, fields: &[Field], channel: u8, reg_id: i32) -> io::Result<()> {
        if channel == CH_PROTECTED && !self.protected() {
            return err(format!("channel {CH_PROTECTED} is protected: {}", self.protected_why()));
        }
        let payload = encode_fields(fields);
        if payload.len() > MAX_PAYLOAD {
            return err(format!("payload of {} bytes exceeds 1 MiB", payload.len()));
        }
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
        let mut w = self.w.lock().unwrap_or_else(|p| p.into_inner());
        let msg_id = w.next_msg;
        w.next_msg = w.next_msg.wrapping_add(1).max(1);

        let mut buf = Vec::with_capacity(HEADER_SIZE + TLV_HEADER + payload.len());
        buf.extend_from_slice(&[b'U', b'C', 1, 5]); // VersionId
        for _ in 0..2 {
            // AttachId, then Origin: the router overwrites both
            buf.extend_from_slice(&self.attach_id.0.to_be_bytes());
            buf.extend_from_slice(&self.attach_id.1.to_be_bytes());
        }
        buf.extend_from_slice(&(now.as_secs() as u32).to_be_bytes()); // UTime: secs,
        buf.extend_from_slice(&(now.subsec_millis() as u16).to_be_bytes()); // ms,
        buf.extend_from_slice(&[0, 0, 0, 0, 0, 0]); // tz, dst, 2 pad
        for v in [0, reg_id, msg_id, mtype, subtype] {
            // flags, RegId, MsgId, MsgType, MsgSubType
            buf.extend_from_slice(&v.to_be_bytes());
        }
        buf.extend_from_slice(&[channel, 0, 0, 0]); // Channel + 3 reserved
        debug_assert_eq!(buf.len(), HEADER_SIZE);
        if payload.is_empty() {
            Field::new(TERM, Vec::new()).encode_into(&mut buf);
        } else {
            Field::new(MSG, payload).encode_into(&mut buf);
        }
        w.sock.write_all(&buf)
    }
}

// ═════════════════════════════════════════════════════════════════════════════
// Agent: connect, subscribe, dispatch
// ═════════════════════════════════════════════════════════════════════════════

type Callback = Box<dyn FnMut(&Message, &Bus) + Send>;

/// A connection to the router: attaches, holds subscriptions, dispatches.
pub struct Agent {
    name: String,
    reader: TcpStream,
    bus: Bus,
    subs: HashMap<i32, Callback>,
    next_reg: i32,
    detached: bool,
    router_version: Option<(u8, u8)>,
}

impl Agent {
    /// Connect with the standard options (see [`Options`]).
    pub fn connect(opts: &Options) -> io::Result<Agent> {
        match &opts.identity {
            Some(id) => {
                let file = opts.key_file.clone().unwrap_or_else(|| format!("keys/{id}.key"));
                let key = read_key(&file)?;
                Agent::connect_as(&opts.host, opts.port, &opts.name, opts.mtype, Some((id, key)))
            }
            None => Agent::connect_to(&opts.host, opts.port, &opts.name, opts.mtype),
        }
    }

    /// Open the connection and attach (Volume 2, §1.1): the router sends INIT
    /// with our attach id, we send ATTACH, the router confirms.
    /// `mtype` is this agent's primary mtype (0 = none).
    pub fn connect_to(host: &str, port: u16, name: &str, mtype: i32) -> io::Result<Agent> {
        Agent::connect_as(host, port, name, mtype, None)
    }

    /// As [`Agent::connect_to`], proving an identity — `(name, private key)`
    /// — when the link asks for one (`umm_link --auth`, port 5310): the
    /// challenge in INIT is signed and the proof sent in ATTACH.
    pub fn connect_as(host: &str, port: u16, name: &str, mtype: i32,
                      identity: Option<(&str, [u8; 32])>) -> io::Result<Agent> {
        let timeout = Duration::from_secs(10);
        let addr = (host, port).to_socket_addrs()?.next()
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, format!("cannot resolve {host}")))?;
        let sock = TcpStream::connect_timeout(&addr, timeout)?;
        sock.set_nodelay(true)?;
        let writer = Writer { sock: sock.try_clone()?, next_msg: 1 };
        let mut agent = Agent {
            name: name.to_string(),
            reader: sock,
            bus: Bus { w: Arc::new(Mutex::new(writer)), attach_id: (0, 0),
                       protected_why: Arc::new(Mutex::new("not attached to a router".to_string())) },
            subs: HashMap::new(),
            next_reg: 1,
            detached: false,
            router_version: None,
        };

        let init = agent.read_until(timeout, |m| m.mtype == MT_UMM && m.subtype == ST_INIT)?;
        if let Some(f) = init.field(ATTID, 0) {
            if let (Some(r), Some(a)) = (f.word(0), f.word(4)) {
                agent.bus.attach_id = (u32::from_be_bytes(r), u32::from_be_bytes(a));
            }
        }

        let mut att = agent.bus.attach_id.0.to_be_bytes().to_vec();
        att.extend_from_slice(&agent.bus.attach_id.1.to_be_bytes());
        let mut logid = name.as_bytes().to_vec();
        logid.push(0); // process, login (the identity), password
        if let Some((id, _)) = identity {
            logid.extend_from_slice(id.as_bytes());
        }
        logid.extend_from_slice(&[0, 0]);
        let mut fields = vec![Field::new(ATTID, att), Field::new(LOGID, logid)];
        let challenge = init.fields.iter().find(|f| f.type_id == RAW && f.meta == META_CHALLENGE);
        if let (Some(ch), Some((id, key))) = (challenge, identity) {
            let (r, a) = agent.bus.attach_id;
            let proof = ed25519::sign(&key, &proof_message(&ch.value, r, a, id));
            fields.push(Field::raw(&proof).meta(META_PROOF));
        }
        if mtype != 0 {
            fields.push(Field::int(mtype));
        }
        agent.bus.send(MT_UMM, ST_ATTACH, &fields, CH_APP, 0)?;
        let reply = agent.read_until(timeout, |m| {
            m.mtype == MT_UMM && (m.subtype == ST_ATTACH_CONFIRM || m.subtype == ST_SYS_DENIED)
        })?;
        if reply.subtype == ST_SYS_DENIED {
            // an authenticating link says why
            return err(format!("the attach was refused: {}", reply.string(0).unwrap_or("")));
        }
        agent.note_protected(&reply);
        Ok(agent)
    }

    /// The router's answer about CH_PROTECTED, in AttachConfirm or ProtectedAccess.
    fn note_protected(&self, msg: &Message) {
        let answer = msg.fields.iter().filter(|f| f.type_id == CHAR)
            .filter_map(|f| f.as_str()).find_map(|t| t.strip_prefix("protected="));
        let (major, minor) = self.router_version.unwrap_or((0, 0));
        let why = if (major, minor) < (1, 5) {
            format!("this router is UMM {major}.{minor}, and the protected channel needs 1.5 or later")
        } else {
            match answer {
                Some("yes") => String::new(),
                Some(a) => a.split_once(", ").map_or("the router refuses it", |x| x.1).to_string(),
                None => "the router did not say whether this agent may use it".to_string(),
            }
        };
        *self.bus.protected_why.lock().unwrap_or_else(|p| p.into_inner()) = why;
    }

    /// The sending side, to keep or hand to another thread.
    pub fn bus(&self) -> Bus { self.bus.clone() }
    pub fn name(&self) -> &str { &self.name }

    /// Subscribe to (mtype, subtype) on a channel, with optional content
    /// criteria (fields made with `.matching(op)`). Subtype 0 means any.
    /// `callback` is called with each matching message. Returns the
    /// registration id.
    pub fn subscribe<F>(&mut self, mtype: i32, subtype: i32, channel: u8, criteria: &[Field], callback: F)
        -> io::Result<i32>
    where
        F: FnMut(&Message, &Bus) + Send + 'static,
    {
        let reg_id = self.next_reg;
        self.next_reg += 1;
        self.subs.insert(reg_id, Box::new(callback));
        let mut spec = mtype.to_be_bytes().to_vec();
        spec.extend_from_slice(&subtype.to_be_bytes());
        spec.extend_from_slice(&encode_fields(criteria));
        self.bus.send(MT_UMM, ST_REGISTER, &[Field::new(SUBSPEC, spec)], channel, reg_id)?;
        Ok(reg_id)
    }

    /// Subscribe to a request on the app bus and the SERVICE channel with one
    /// callback; answer it with [`Bus::reply`].  Returns both registration ids.
    pub fn subscribe_request<F>(&mut self, mtype: i32, subtype: i32, criteria: &[Field], callback: F)
        -> io::Result<(i32, i32)>
    where
        F: FnMut(&Message, &Bus) + Send + Clone + 'static,
    {
        let a = self.subscribe(mtype, subtype, CH_APP, criteria, callback.clone())?;
        let b = self.subscribe(mtype, subtype, CH_SERVICE, criteria, callback)?;
        Ok((a, b))
    }

    /// Receive and dispatch messages until the router closes the connection.
    pub fn run(&mut self) -> io::Result<()> {
        loop {
            match self.recv() {
                Ok(msg) => self.dispatch(&msg),
                Err(e) if matches!(e.kind(), io::ErrorKind::UnexpectedEof
                    | io::ErrorKind::ConnectionReset | io::ErrorKind::ConnectionAborted) => return Ok(()),
                Err(e) => return Err(e),
            }
        }
    }

    /// Read the next message without dispatching it, for agents that prefer a
    /// loop of their own to callbacks.
    pub fn recv(&mut self) -> io::Result<Message> {
        let mut h = [0u8; HEADER_SIZE];
        self.reader.read_exact(&mut h)?;
        if h[0] != b'U' || h[1] != b'C' {
            return err("not a UMM router");
        }
        // INIT, the first message, is the router's own
        self.router_version.get_or_insert((h[2], h[3]));
        let u32_at = |o: usize| u32::from_be_bytes(h[o..o + 4].try_into().unwrap());
        let i32_at = |o: usize| i32::from_be_bytes(h[o..o + 4].try_into().unwrap());
        let mut t = [0u8; TLV_HEADER];
        self.reader.read_exact(&mut t)?;
        let type_id = u32::from_be_bytes(t[0..4].try_into().unwrap());
        let len = u32::from_be_bytes(t[12..16].try_into().unwrap()) as usize;
        if len > MAX_PAYLOAD {
            return err(format!("router declared {len} bytes (limit {MAX_PAYLOAD})"));
        }
        let mut body = vec![0u8; len + pad(len)];
        self.reader.read_exact(&mut body)?;
        body.truncate(len);
        Ok(Message {
            origin: (u32_at(12), u32_at(16)),
            flags: i32_at(32),
            reg_id: i32_at(36),
            msg_id: i32_at(40),
            mtype: i32_at(44),
            subtype: i32_at(48),
            channel: h[52],
            fields: if type_id == MSG { decode_fields(&body) } else { Vec::new() },
        })
    }

    /// Call the subscription's callback, or report a router error.
    pub fn dispatch(&mut self, msg: &Message) {
        if msg.mtype == MT_UMM && msg.reg_id == 0 {
            // A control message from the router itself.
            if msg.subtype == ST_SYS_ERROR {
                eprintln!("[{}] router: {}", self.name, msg.string(0).unwrap_or("error"));
            } else if msg.subtype == ST_PROTECTED_ACCESS {
                self.note_protected(msg);
            }
            return;
        }
        if let Some(cb) = self.subs.get_mut(&msg.reg_id) {
            cb(msg, &self.bus);
        }
    }

    /// Leave the bus politely, then close the socket. Also done on drop.
    pub fn close(&mut self) {
        if !self.detached {
            self.detached = true;
            let _ = self.bus.send(MT_UMM, ST_DETACH, &[], CH_APP, 0);
            let _ = self.reader.shutdown(std::net::Shutdown::Both);
        }
    }

    fn read_until(&mut self, timeout: Duration, want: impl Fn(&Message) -> bool) -> io::Result<Message> {
        let deadline = Instant::now() + timeout;
        let result = loop {
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                break Err(io::Error::new(io::ErrorKind::TimedOut, "no reply from router"));
            }
            self.reader.set_read_timeout(Some(left))?;
            match self.recv() {
                Ok(m) if want(&m) => break Ok(m),
                Ok(m) => self.dispatch(&m),
                Err(e) => break Err(e),
            }
        };
        self.reader.set_read_timeout(None)?;
        result
    }
}

impl Drop for Agent {
    fn drop(&mut self) { self.close(); }
}

// ═════════════════════════════════════════════════════════════════════════════
// Standard options
// ═════════════════════════════════════════════════════════════════════════════

/// The standard agent options runumm passes (Volume 2, §8.13):
/// `--router HOST[:PORT] --port N --name NAME --type MTYPE [--debug]`.
/// `UMM_ROUTER=host:port` sets the default router, as for every UMM tool.
#[derive(Clone, Debug)]
pub struct Options {
    pub host: String,
    pub port: u16,
    pub name: String,
    pub mtype: i32,
    pub debug: bool,
    /// `--identity NAME`: prove it when attaching (umm_link --auth, port 5310)
    pub identity: Option<String>,
    /// `--key-file FILE`: its private key (default keys/NAME.key)
    pub key_file: Option<String>,
    /// `--key NAME` (repeatable): sealing keys, keys/seal/NAME.key —
    /// load them with [`seal::Keyring::from_options`]
    pub keys: Vec<String>,
    /// Arguments this parser did not recognise, for the agent's own use.
    pub rest: Vec<String>,
}

impl Options {
    /// The command line's options. `-h` or `--help` prints them and exits.
    pub fn from_args(default_name: &str, default_type: i32) -> Options {
        if std::env::args().skip(1).any(|a| a == "-h" || a == "--help") {
            let prog = std::env::args().next().unwrap_or_default();
            let prog = std::path::Path::new(&prog).file_name()
                .map(|p| p.to_string_lossy().into_owned()).unwrap_or(prog);
            println!("usage: {prog} [--router HOST[:PORT]] [--port N] [--name NAME] [--type N]\n\
                      {:w$} [--identity NAME] [--key-file FILE] [--key NAME]... [--debug]\n\n\
                      UMM agent {default_name} (mtype {default_type}), written in Rust.\n\n\
                      options:\n  \
                      --router HOST[:PORT]  the router (default localhost, or $UMM_ROUTER)\n  \
                      --port N              router port (default 5300)\n  \
                      --name NAME           name to attach with (default {default_name})\n  \
                      --type N              agent mtype (default {default_type})\n  \
                      --identity NAME       prove this identity when attaching (umm_link --auth)\n  \
                      --key-file FILE       the identity's private key (default keys/NAME.key)\n  \
                      --key NAME            a sealing key, keys/seal/NAME.key (repeatable)\n  \
                      --debug               print debug output\n  \
                      -h, --help            show this help and exit",
                     "", w = "usage: ".len() + prog.len() - 1);
            std::process::exit(0);
        }
        Options::parse(std::env::args().skip(1), default_name, default_type)
    }

    pub fn parse(args: impl IntoIterator<Item = String>, default_name: &str, default_type: i32) -> Options {
        let mut o = Options {
            host: "localhost".into(), port: 5300, name: default_name.into(),
            mtype: default_type, debug: false, identity: None, key_file: None, keys: Vec::new(),
            rest: Vec::new(),
        };
        if let Ok(r) = std::env::var("UMM_ROUTER") {
            o.set_router(&r);
        }
        let mut it = args.into_iter();
        while let Some(a) = it.next() {
            let (key, inline) = match a.split_once('=') {
                Some((k, v)) if k.starts_with("--") => (k.to_string(), Some(v.to_string())),
                _ => (a.clone(), None),
            };
            let val = |it: &mut dyn Iterator<Item = String>| inline.clone().or_else(|| it.next()).unwrap_or_default();
            match key.as_str() {
                "--router" => { let v = val(&mut it); o.set_router(&v) }
                "--port" => o.port = val(&mut it).parse().unwrap_or(o.port),
                "--name" => o.name = val(&mut it),
                "--type" => o.mtype = val(&mut it).parse().unwrap_or(o.mtype),
                "--debug" => o.debug = true,
                "--identity" => o.identity = Some(val(&mut it)),
                "--key-file" => o.key_file = Some(val(&mut it)),
                "--key" => o.keys.push(val(&mut it)),
                _ => o.rest.push(a),
            }
        }
        o
    }

    fn set_router(&mut self, r: &str) {
        match r.rsplit_once(':') {
            Some((h, p)) if p.parse::<u16>().is_ok() => {
                self.host = h.to_string();
                self.port = p.parse().unwrap();
            }
            _ => self.host = r.to_string(),
        }
    }
}

// ═════════════════════════════════════════════════════════════════════════════
// Tests that need no router (the interop tests are tests/test_rust_agent.py)
// ═════════════════════════════════════════════════════════════════════════════

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn int_field_wire_form() {
        let mut b = Vec::new();
        Field::int(-2).meta(4).encode_into(&mut b);
        assert_eq!(b, [0, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 4, 0, 0, 0, 4, 0xff, 0xff, 0xff, 0xfe]);
    }

    #[test]
    fn long_field_wire_form() {
        let mut b = Vec::new();
        Field::long(5_000_000_001).meta(7).encode_into(&mut b);
        assert_eq!(b, [0, 0, 0, 22, 0, 0, 0, 0, 0, 0, 0, 7, 0, 0, 0, 8,
                       0, 0, 0, 1, 0x2a, 0x05, 0xf2, 0x01]);
        let f = &decode_fields(&b)[0];
        assert_eq!(f.as_long(), Some(5_000_000_001));
        let mut c = Vec::new();
        Field::long(i64::MIN).encode_into(&mut c);
        assert_eq!(decode_fields(&c)[0].as_long(), Some(i64::MIN));
    }

    #[test]
    fn string_is_nul_terminated_and_padded() {
        let mut b = Vec::new();
        Field::string("tick").encode_into(&mut b);
        assert_eq!(&b[12..16], &[0, 0, 0, 5]); // NUL counts in the length
        assert_eq!(b.len(), 16 + 8); // padded to 8
        assert_eq!(decode_fields(&b)[0].as_str(), Some("tick"));
    }

    #[test]
    fn round_trip() {
        let fields = vec![
            Field::int(7).meta(4), Field::bool(true), Field::float(2.5),
            Field::string("héllo"), Field::uint(9).matching(Op::Ge), Field::router_id(1, 2),
            Field::bits(0x8000_0105).matching(Op::Nand),
        ];
        let back = decode_fields(&encode_fields(&fields));
        assert_eq!(back, fields);
        assert_eq!(back[2].as_float(), Some(2.5));
        assert_eq!(back[5].as_router_id(), Some((1, 2)));
    }

    #[test]
    fn decode_stops_at_terminator() {
        let mut b = encode_fields(&[Field::int(1)]);
        Field::new(TERM, vec![]).encode_into(&mut b);
        b.extend(encode_fields(&[Field::int(2)]));
        assert_eq!(decode_fields(&b).len(), 1);
    }

    #[test]
    fn one_byte_bool_reads_true() {
        assert!(Field::new(BOOL, vec![1]).as_bool());
        assert!(!Field::bool(false).as_bool());
    }

    #[test]
    fn options() {
        let a = |v: &[&str]| v.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        let o = Options::parse(a(&["--router", "pi:5400", "--name=P", "--type", "9", "-x"]), "D", 1);
        assert_eq!((o.host.as_str(), o.port, o.name.as_str(), o.mtype), ("pi", 5400, "P", 9));
        assert_eq!(o.rest, ["-x"]);
        let o = Options::parse(a(&["--router", "10.0.0.2", "--port", "6000"]), "D", 1);
        assert_eq!((o.host.as_str(), o.port), ("10.0.0.2", 6000));
    }
}


// ── identities (security, Security Guide, Chapter 12) ──────────────────────────────────────

/// What an agent signs to prove its identity (as umm.core.identity.proof_message).
pub fn proof_message(challenge: &[u8], router_id: u32, attach_id: u32, name: &str) -> Vec<u8> {
    let mut m = b"UMM-ATTACH\0".to_vec();
    m.extend_from_slice(challenge);
    m.extend_from_slice(&router_id.to_be_bytes());
    m.extend_from_slice(&attach_id.to_be_bytes());
    m.extend_from_slice(name.as_bytes());
    m
}

/// A private key file written by `runumm identity new NAME` (keys/NAME.key):
/// `ed25519:` and the 32-byte key in base64.
pub fn read_key(path: &str) -> io::Result<[u8; 32]> {
    let text = std::fs::read_to_string(path)?;
    let b64 = text.trim().strip_prefix("ed25519:")
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, format!("{path}: not an ed25519 key")))?;
    let raw = base64_decode(b64);
    raw.try_into().map_err(|_| io::Error::new(io::ErrorKind::InvalidData,
                                              format!("{path}: an ed25519 key is 32 bytes")))
}

pub(crate) fn base64_decode(s: &str) -> Vec<u8> {
    const A: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let (mut out, mut acc, mut n) = (Vec::new(), 0u32, 0);
    for c in s.bytes() {
        let Some(v) = A.iter().position(|&x| x == c) else { continue };
        acc = (acc << 6) | v as u32;
        n += 6;
        if n >= 8 {
            n -= 8;
            out.push((acc >> n) as u8);
            acc &= (1 << n) - 1;
        }
    }
    out
}
