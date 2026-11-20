# Universal Message Manager (UMM)

## Volume 2 — The UMM System — Reference

Philip Braham · © 2026 Philip Braham. All rights reserved.

> **UMM documentation:** [Startup Guide](UMM_Startup_Guide.md) · [Volume 1 — Introduction](UMM_Vol1_Introduction.md) · [Volume 2 — Reference](UMM_Vol2_Reference.md) · [Volume 3 — Developer Guide](UMM_Vol3_Developer_Guide.md) · [Teaching Projects](UMM_Teaching_Projects.md)

---

# 1 Architecture and the Attach Model

This volume is the reference for how a UMM system behaves. It describes what the system guarantees — the wire format, the type catalogue, the channels, the matching rules, the router, and the standard services — in language-neutral terms. The companion Volume 3 describes how to write agents against these guarantees. A reader new to UMM should read Volume 1 first; the concepts there are assumed here.

A UMM system is a single **router** and the **agents** attached to it. The router is a process that listens on a host and TCP port; an agent is any program that opens a connection to that port and *attaches*. Once attached, an agent registers subscriptions and exchanges messages. The router holds no application logic — it routes — and agents hold no reference to one another. The bus is their only shared dependency.

## 1.1 Attaching and Detaching

Attachment is a short handshake on the reserved router-control message type (mtype `UMM = 1`):

- The agent sends an `Attach` message (subtype `1`), carrying its attach flags and login information.
- The router replies with `AttachConfirm` (subtype `2`), assigning the agent an **attach identifier**.
- The agent registers its subscriptions and begins publishing and receiving.
- To leave, the agent sends `Detach` (subtype `3`); the router releases its subscriptions.

An **attach identifier** (the `AttId` type) is a pair — a router id and an attach id — that uniquely names an attached agent. Every message carries an `Origin` field with the sender’s attach identifier, so a receiver always knows where a message came from even though the sender never names a recipient. The router fills in the attach id and `Origin` itself from the connection the message arrived on; whatever the sender put there is replaced (§5.6).

## 1.2 Membership Lifecycle

So that tools and agents can track who is on the bus, the router publishes lifecycle messages (again on mtype `UMM`) as membership changes: `AgentAttached` (subtype `7`), `AgentDetached` (`8`), and `AgentReattached` (`9`). The last supports reconnection: an agent that drops and returns is recognised rather than treated as new. A router supports up to 1024 simultaneous attachments.

## 1.3 What the Router Guarantees

The behavioural contract, in brief, is:

- A message published by an attached agent is delivered to every agent whose subscription matches it — channel, type, subtype, and content (Chapter 6).
- Delivery within a single router preserves the order in which one sender’s messages were submitted.
- A slow or stalled receiver delays only its own deliveries; it never holds up the sender or other receivers (§5.4).
- The sender is never told which agents received a message, unless it requests confirmation (§7.4).
- Type-specific match logic for text and coordinates is delegated to plugins (§5.3); all other matching is performed in the router core.

# 2 The Message and TLV Wire Format

A UMM message is a fixed-size header followed by a typed payload. Every multi-byte field is in **network byte order** (big-endian). This chapter specifies the layout exactly; Appendix C condenses it to a single page.

## 2.1 The Fixed Header

The header is 56 bytes:

| **Field** | **Bytes** | **Contents** |
|---|---|---|
| VersionId | 4 | ummIdent, msgVersion, major, minor (one byte each) |
| AttachId | 8 | Sender attach id: router_id (4) + id (4) |
| Origin | 8 | Originating attach id: router_id (4) + id (4) |
| UTime | 12 | secs (4) + ms (2) + timezone (2) + dst (2) + pad (2) |
| Flags | 4 | Message / attach / request flags |
| RegId | 4 | Registration id (0 for router messages) |
| MsgId | 4 | Message sequence id |
| Mtype | 4 | Message type (Chapter 7, Appendix A) |
| SubType | 4 | Message sub-type |
| Channel | 1 | Logical channel (Chapter 4) |
| Reserved | 3 | Must be zero on send; ignored on receive |

*Table 2.1 — The 56-byte fixed message header.*

The header is followed by the **payload** (“TData”): a sequence of TLVs terminated by a terminator TLV. An empty payload is just the terminator, so the smallest possible payload is a single 16-byte TLV header with type `TERM` and length 0.

## 2.2 The TLV

Each field of a payload is a **TLV** — a 16-byte header followed by its value:

| **Word** | **Bytes** | **Meaning** |
|---|---|---|
| Type | 4 | The TLV type id (Chapter 3). |
| Match | 4 | Comparison operator in a subscription; sender-defined in a message (Chapter 6). |
| Meta | 4 | Type-scoped semantic qualifier; 0 = unqualified (Chapter 3). |
| Length | 4 | Length of the value in bytes. |

*Table 2.2 — The 16-byte TLV header. The value follows immediately.*

Because the length is explicit in the header, values are self-delimiting: a reader never has to scan for a terminator within a value; the length in the header delimits it. (The String/Char type additionally stores a trailing NUL, but the router relies on the header length, not the terminator.) A payload ends at the first TLV whose type is `TERM` (type 0, length 0).

# 3 The Type System

Every TLV names its type in the first header word. UMM ships a **standard catalogue** of types, each with a fixed numeric id and a defined encoding, so that any agent can decode any message. The catalogue below is the set built in to UMM, but it is **not a closed list**: an application can define and register types of its own, which then travel on the bus and are decoded exactly like the built-in ones (§3.3).

## 3.1 The Built-in Type Catalogue

| **Type** | **ID** | **Encoding** |
|---|---|---|
| Term | 0 | Payload terminator (no value) |
| Raw | 1 | Uninterpreted bytes |
| Int | 2 | 32-bit signed integer, big-endian |
| UInt | 3 | 32-bit unsigned integer, big-endian |
| Short | 4 | 16-bit signed integer, big-endian |
| UShort | 5 | 16-bit unsigned integer, big-endian |
| Float | 6 | 64-bit IEEE-754 double, big-endian |
| Bool | 7 | Boolean (single byte) |
| Char | 8 | UTF-8 text, null-terminated |
| UTime | 9 | Timestamp: secs, ms, timezone, dst |
| MDNum | 10 | Numeric metadata field |
| Msg | 11 | A complete message embedded as a value |
| AttId | 12 | Attach identifier: router_id (4) + id (4) |
| CoOrd | 13 | 2D (two doubles) or 3D (three doubles), big-endian |
| LogId | 15 | Log identifier |
| MsgRef | 16 | Message reference: router_id (4) + attach_id (4) + msg_id (4) |
| RouterId | 17 | Router identity (site.node) |
| JSON | 18 | UTF-8 JSON text (wire-identical to String) |
| SubSpec | 19 | Subscription spec: mtype + subtype + match bytes |

*Table 3.1 — The TLV types built in to UMM, with their on-the-wire encodings. This is the standard set, not a fixed limit (§3.3).*

The types above are those shipped as standard; they are examples of what a type can be, not the only ones possible. An application is free to add its own — a `ConveyorSpeed`, a `Postcode` — alongside them, and a UMM system commonly carries a mix of built-in and application-defined types on the same bus.  (Type id 14, formerly Fname, has been retired; use Char with a filename meta instead.)

## 3.2 The Match and Meta Words

**The match word** gives a TLV in a subscription its comparison operator, and its meaning is *scoped to the type*. For the numeric types the operators are the six in Table 3.2; for text and coordinates the operators are richer and are listed with the matching rules in Chapter 6 and Appendix D. In a published (non-subscription) message the match word is not used by the router.

| **Operator** | **Value** | **Meaning** |
|---|---|---|
| `=` | 0 | equal |
| `!=` | 1 | not equal |
| `>` | 2 | greater than |
| `<` | 3 | less than |
| `>=` | 4 | greater than or equal |
| `<=` | 5 | less than or equal |
| `ignore` | 0xFFFFFFFF | wildcard — matches any value (positional slot skipped) |

*Table 3.2 — Numeric match operators (the in-core operators for Int, Float and the other scalar types).*

The meta word is a semantic qualifier carried with a value, recording what it means — a temperature, a filename, a sort code. A meta of 0 means “unqualified” and always matches. Beyond labelling a value, the meta word enables keyed matching: a subscription can select a field by its (type, meta) key rather than by its position (§6.3). meta is scoped to the base type — the router keys on the (type, meta) pair, so a number is independent from one type to the next — and the built-in words reuse the low numbers per type. The recommended convention for new meta words, however, is one number for one concept: where a concept can arrive in several encodings the same number and name are reused across those types (the cross-type semantic words, by convention in the 50–99 band) rather than giving one number different meanings on different types.

## 3.3 Custom Types

Defining a type is a small, well-defined task. You assign it an unused type id, decide how its value is encoded and decoded, and — if it needs richer matching than equality — give it a set of match operators. In code this is a subclass of the base type that supplies the pack, unpack, and (optionally) match logic, registered with the system’s **type registry**. Registering it with the central **type directory** service (§8) as well lets other agents and tools — the parser, the console — discover the type at runtime and display its values by name rather than as raw bytes. From the bus’s point of view a custom type is indistinguishable from a built-in one: it has an id, an encoding, and optional operators, and the router routes it the same way. Volume 3 gives the full procedure with code.

# 4 Channels

Every message travels on a numbered **channel**, a single byte in the message header. Channels separate classes of traffic so that infrastructure does not interfere with application data, and so that high-volume streams can be isolated. This chapter is the authoritative channel reference; Volume 1 introduced the idea informally.

| **Channel** | **No.** | **Carries** |
|---|---|---|
| ALL | 0 | Subscription wildcard — matches any channel. Never used as a send channel. |
| APP | 1 | Application bus — all ordinary application traffic. |
| CONFIRM | 2 | Delivery confirmations and error responses. |
| DEBUG | 3 | Runtime debug output from agents. |
| META | 4 | Capability and version query responses. |
| HEARTBEAT | 5 | Supervisor liveness ping / pong. |
| SUPERVISOR | 6 | Supervisor control messages. |
| BRIDGE | 7 | Bridged traffic: copies a bridge forwards for remote subscriptions and ForwardRequests, each prefixed with its source router's RouterId (§8.10). |
| (reserved) | 8–10 | Reserved for future system use. |
| (user) | 11–127 | Available for application use. |
| SIM | 128–255 | Simulation and test scaffolding; SIM+N for named sub-channels. |

*Table 4.1 — The channel namespace.*

Two points govern how channels behave in subscriptions. First, a subscription on channel `0` (ALL) matches traffic on *any* channel; a subscription on any other channel matches only that channel. Second, channels are a practical tool for load management: a high-frequency stream — timing pulses, encoder ticks — can be carried on its own channel (or a `SIM+N` sub-channel) so that agents watching the application bus are not flooded. The convention is that simulation channels (128 and above) are invisible to default application views.

# 5 The Router

The router is the only privileged process in a UMM system, yet it is deliberately small: it accepts attachments, stores subscriptions, and dispatches messages. It contains no application logic and — through the plugin mechanism — as little type logic as possible.

## 5.1 The Subscription Store

Subscriptions are held in a table indexed by channel, then by mtype, then by subtype, with each cell holding a list of registrations. This lets the router reduce any message to a small candidate set in a few lookups rather than scanning every subscription, then apply content matching (Chapter 6) only to those candidates.

## 5.2 The Dispatch Path

For each message it receives, the router:

- decodes the fixed header and reads the channel, mtype, and subtype;
- looks up candidate subscriptions in the store (including channel-0 wildcard subscriptions);
- applies each candidate’s content criteria to the payload — numeric and positional logic in the core, text and coordinate logic via plugins;
- delivers a copy to every matching agent, and issues any requested confirmations.

## 5.3 The Plugin Port and Match Delegation

Matching logic for text (type Char) and coordinates (type CoOrd) is not built into the router. Instead the router exposes a plugin port to which external match plugins connect, each declaring the type it handles. When the router needs to compare a TLV of that type, it asks the plugin. Two plugins ship with UMM — one for text, one for coordinates — and the dispatch sequence above falls back to them transparently.

The benefit is that the comparison logic that changes most — new string operators (regex, locale-aware collation, better phonetics), new spatial operators (polygon containment, nearest-N, bearing) — can be added or replaced without touching the router core. The core stays small, stable, and independent of any particular comparison algorithm. New operators are assigned the next free match-word value for their type and implemented in the plugin (see Volume 3).

## 5.4 Per-Client Queues and Slow Agents

The router never waits for one agent on behalf of another. Each connection has its own outbound queue, written to the socket by a task of its own; delivering a message only adds it to the receiver's queue. An agent that stops reading — a blocking callback, a paused debugger, a terminal that has stopped scrolling — therefore delays only its own messages, never the sender or the other receivers. Each receiver still gets one sender's messages in the order they were sent.

Two limits bound how far behind a receiver may fall:

- **Queue limit** (`--max-queue`, default 10 000 messages). When a receiver's queue is full, an agent attached with the `MONITOR` flag (the parser attaches this way) loses its oldest queued message and stays attached; any other agent is disconnected and its subscriptions are released. A permanent agent (`PERM_KEEP_CONN`) keeps the unsent backlog in its offline queue, as it would for any disconnect.
- **Write timeout** (`--write-timeout`, default 30 seconds; `0` turns it off). A receiver that reads nothing for this long is disconnected, even when traffic is too light to fill its queue.

A disconnection is logged as `Disconnecting client N (name): …`. An agent can avoid both limits by keeping its callbacks quick (Volume 3, §1.5).

The C router does not yet have per-client queues: it sends to each receiver in turn, so a stalled receiver holds up its dispatch loop. Use the Python router where receivers may stall.

## 5.5 Size Limits

- **Message payload — 1 MiB.** The payload (the TData value) of any message is limited to 1 MiB: `MAX_MSG_SIZE` in `umm/core/messages.py`, `UMM_MAX_MSG_SIZE` in the C library, and `--max-msg-size` on the Python router. A peer that declares a larger payload is disconnected — the declared length cannot be trusted, so the stream cannot be brought back into step by skipping it. The Python agent library refuses to send an oversize message, raising `ValueError`. If you change the limit, change it in both the Python and C sources.
- **C buffers — 32 KiB.** The C router and C/COBOL agents use 32 KiB buffers (`UMM_MAX_BUFF_SIZE`). A message between 32 KiB and 1 MiB is read in full and discarded, the event is logged, and the connection stays up.
- **Offline queue.** A permanent agent's offline queue holds at most `--max-offline-queue` messages (default 10 000) on the Python router, 256 on the C router. Beyond that the oldest are discarded, and the number lost is logged when the agent re-attaches.

## 5.6 Basic Message Checks

UMM is built for a closed network and has no authentication: any agent — a GUI, a parser, a test tool — may attach and leave freely. Both routers do refuse messages that only a confused tool or a spoofing client would send:

- **The router sets the sender.** The attach id and `Origin` of every incoming message are replaced with the identity of the connection it arrived on, so they cannot be forged or left stale after a reconnect. (Delivery confirmations are routed by `Origin`.)
- **Attach first.** Until a connection has attached it may send only `Attach` or `Detach`. A second `Attach` on the same connection is ignored.
- **Router-only messages.** On the app bus (channel 1) a client may not send the `(UMM, subtype)` messages that only the router sends: `Init`, `AttachConfirm`, the lifecycle events `AgentAttached`/`AgentDetached`/`AgentReattached` (the supervisor and watchdog act on these), `StatusResponse`, `MatchResult`, `SysError`/`SysInfo`/`SysWarn`/`SysDenied`, and the `List…Response` replies. Other channels reuse these subtype numbers for other protocols and are not restricted.
- **Router control lives on channel 1.** `Attach`, `Detach` and the router's queries are recognised only on the app bus. `Register` and `Unregister` are recognised on any channel, because their channel field is the subscription's channel. A `(UMM, 1)` message on another channel is therefore an ordinary message, not an `Attach`.
- **Not a UMM peer.** A message whose version bytes are not `'U'`, `'C'` — a web browser pointed at the router port, say — closes the connection.

A refused message is dropped, logged as `… dropped: <reason>`, and the sender receives a `SysError` (UMM, 100) saying why. With `--checks warn` violations are logged but still delivered — useful while bringing an older agent onto the bus. Subscribing on channel 0 is unaffected.

## 5.7 Router Options

The Python router (`umm.router`) accepts:

| **Option** | **Default** | **Meaning** |
|---|---|---|
| `--port N` | 5300 | TCP port for agents. |
| `--host ADDR` | all interfaces | Bind address. |
| `--id SITE.NODE` | `1.1`, or `UMM_ROUTER_ID` | Router identity. `runumm` passes one derived from the host's IP address. |
| `--name NAME` | `UMMRouter` | Name used in logs and replies. |
| `--typedir DIR` | — | Extra directory of TLV type definitions (repeatable). |
| `--plugin-port N` | port + 1 | Port for match plugins; `-1` disables. |
| `--max-queue N` | 10000 | Messages that may wait for one receiver (§5.4). |
| `--write-timeout S` | 30 | Seconds a receiver may read nothing before it is disconnected; `0` = never (§5.4). |
| `--max-msg-size B` | 1048576 | Largest payload accepted (§5.5). |
| `--max-offline-queue N` | 10000 | Messages kept for an offline permanent agent (§5.5). |
| `--checks MODE` | `enforce` | `enforce` or `warn` (§5.6). |
| `--debug` | off | Verbose logging. |

The C router (`umm-c/build/umm_router_bin`) accepts `--port`, `--host` (or `--router`), `--id`, `--name`, `--unix PATH` (also listen on a UNIX socket) and `--checks`. Under `runumm`, router options go on the `options =` line of `[agent.router]` in `umm.conf` (Appendix E.2).

# 6 Subscriptions and Content Matching

This chapter is the authoritative statement of how the router decides whether a message matches a subscription. It is the heart of UMM’s routing, so it is given in full.

## 6.1 What a Subscription Is

A subscription names a `channel`, an `mtype`, a `subtype`, and an optional list of **content criteria** — TLVs whose match words carry comparison operators. The router records it against the agent’s attachment and evaluates every published message against it until the agent unsubscribes or detaches.

## 6.2 The Matching Order

A message matches a subscription when all of the following hold, checked in order:

- **Channel.** The subscription’s channel equals the message’s, or the subscription is on channel 0 (ALL).
- **Type and subtype.** The mtype and subtype match. (A subtype of 0 in a subscription is the convention for “any subtype”.)
- **Content.** Every content criterion is satisfied against the message’s payload, by the rules below.

A subscription with no content criteria matches on channel, type, and subtype alone — the common case.

## 6.3 Positional and Keyed Matching

Each content criterion carries a `meta` word, and that word decides how the criterion is located in the message:

**Positional (meta = 0).** The criterion is tested against the message field in the same position: the first zero-meta criterion against the first payload field, the second against the second, and so on. This is the default and the historical behaviour. A criterion whose match word is `ignore` skips its slot and always passes.

**Keyed (meta ≠ 0).** The criterion is tested against the message field carrying the same `(type, meta)` key, wherever it appears in the payload — position is irrelevant. Several criteria sharing one key therefore combine against that single field, so a *range* is expressed as two criteria on the same key:

```
Int meta=K >= lo      # lower bound
Int meta=K <= hi      # upper bound   -> matches lo <= field <= hi
```

All criteria within one subscription are combined with **AND** — every one must pass. An **OR** is expressed as two separate subscriptions. (A range must be kept within a single subscription: because the same message can match more than one of an agent’s subscriptions, splitting a range across two would let each half match independently and defeat the intent.)

Finally, the **meta word is optional**. A message or subscription that never sets it leaves it 0, and matching is then *purely positional* — the behaviour of earlier UMM versions, and all that many systems ever need. The meta word is ignored unless it is deliberately set; keyed matching is there when you want it, not an overhead when you don’t.

## 6.4 Operators by Type

The numeric operators (Table 3.2) apply to the scalar types and are evaluated in the router core. Text and coordinate matching is richer and is delegated to external plugins (§5.3); the operators they provide are:

### Text (String / Char) operators

| **Operator** | **Match** | **Behaviour** |
|---|---|---|
| `=` | 0 | Exact match |
| `!=` | 1 | Not equal |
| `CI=` | 2 | Case-insensitive equal |
| `CI!=` | 3 | Case-insensitive not equal |
| `*!=` | 5 | Wildcard does not match |
| `contains` | 6 | Case-insensitive substring |
| `*=` | 7 | Wildcard (*, ?, [seq]), case-insensitive |
| `soundslike` | 8 | Phonetic match (first letter + consonant skeleton) |

*Table 6.1 — Text match operators, provided by the string-match plugin.*

### Coordinate (CoOrd) operators

A coordinate value is two big-endian doubles (2D) or three (3D). The subscription value supplies the operands:

| **Operator** | **Match** | **Subscription value** | **Behaviour** |
|---|---|---|---|
| `=` | 0 | (x, y) or (x, y, z) | Exact equality |
| `!=` | 1 | (x, y) or (x, y, z) | Not equal |
| `within` | 11 | (cx, cy, radius) | Point within a 2D circle |
| `within3d` | 12 | (cx, cy, cz, radius) | Point within a 3D sphere |
| `bbox` | 13 | (x1, y1, x2, y2) | Point inside a 2D bounding box |

*Table 6.2 — Coordinate match operators, provided by the coord-match plugin.*

## 6.5 Delivery

When a message matches, the router delivers a copy to the subscribing agent, which runs the callback registered for that subscription. The publisher is not told who received the message. A sender that needs assurance can set a confirmation flag and receive a response on the CONFIRM channel (§7.4): a router confirmation reporting how many subscribers matched, and/or a per-receiver acknowledgement, each correlated to the original by a message reference. The confirmation message's exact payload is catalogued in Appendix F.

# 7 Standard Services and the System mtype Range

Message types 1–99 are reserved for UMM itself. Within that range, the router-control type and a handful of standard subtypes define the services every system relies on. Application types begin at 100, and 1000 upward is free for users (Appendix A).

## 7.1 The System mtype Range

| **mtype** | **Name** | **Role** |
|---|---|---|
| 1 | UMM | Router control (attach, detach, lifecycle) — reserved |
| 2 | TIMER | Timer service |
| 3 | COMMAND | Command processor |
| 4 | METADATA | Metadata service |
| 5 | FSM | Finite state machine |
| 6 | FILESEND | File send |
| 7 | FILERECV | File receive |
| 8 | DATABASE | Database logging |
| 9 | MICROBILL | Micro-billing |
| 10 | TYPEDIR | Type directory service |
| 11 | BRIDGE | Inter-router bridge |
| 12 | SUPERVISOR | Process management and watchdog |
| 13 | GUI | GUI console server |
| 14 | FEED | RSS/Atom feed service — source lifecycle (added / removed / error / status) |
| 15 | FEED_ITEM | RSS/Atom feed service — one message per new feed item |
| 16 | MS | umm_ms — standard input as messages (§8.12) |
| 17 | CMD | umm_cmd — runs command lines (§8.12) |
| 20 | UTILITY | Used for miscellaneous information messages |

*Table 7.1 — Standard system message types. 18–19 and 21–99 remain reserved for future additions.*

Reserving a type does not mean every system runs it. The router and the control protocol (§7.2–§7.5) are always present, but most of the numbered services are **optional** — the database logger, the inter-router bridge, the RSS/Atom feed agent and the rest are started only when a system needs them. Chapter 8 describes what each does on the bus.

## 7.2 Attach and Lifecycle Control

On mtype `UMM (1)`, the control subtypes are:

| **Subtype** | **Name** | **Direction / meaning** |
|---|---|---|
| 1 | Attach | Agent → router: attach, with flags and login |
| 2 | AttachConfirm | Router → agent: attach accepted, attach id assigned |
| 3 | Detach | Agent → router: leave the bus |
| 7 | AgentAttached | Router → all: an agent joined |
| 8 | AgentDetached | Router → all: an agent left |
| 9 | AgentReattached | Router → all: an agent reconnected |

*Table 7.2 — Router-control subtypes on mtype 1 (UMM).*

## 7.3 Agent Control: Capability, Version, Debug, Shutdown

Any agent can be asked to describe or manage itself through a small set of reserved subtypes. A query is sent to the agent; its response is published on the META channel. Each query and its response is catalogued in Appendix F.

| **Subtype** | **Name** | **Effect** |
|---|---|---|
| 1 | GetCapability | Agent replies with its capability (message set) on the META channel |
| 2 | GetVersion | Agent replies with its version on the META channel |
| 3 | SetDebug | Bool(enable): agent turns debug output on/off, published to the DEBUG channel |
| 4 | Shutdown | Agent shuts down gracefully (disconnects and exits) |

*Table 7.3 — Reserved agent-control subtypes.*

The router describes itself the same way. A `CapabilityQuery` (UMM, 51) with `Int(1)` — or with no payload, which asks every agent — is answered by the router with its own descriptor on the META channel: every router message it handles or sends, with request/reply pairs marked, and notes on its message checks and limits. The C router lists the subset it implements, in the same words. The descriptor is the authoritative, machine-readable form of Appendix F.2; `tests/test_router_capability.py` checks that each router does what it advertises.

## 7.4 Confirmations and Errors

A sender may request confirmation of delivery via a message flag. Responses arrive on the CONFIRM channel, each carrying the source mtype and a `MsgRef` correlating the response to the original message:

| **Subtype** | **Name** | **Meaning** |
|---|---|---|
| 1 | Error | Error response: source mtype, message ref, error code, description |
| 2 | RouterConfirm | The router accepted the message; reports the receiver count |
| 3 | ReceiverAck | A subscribing agent received the message |
| 4 | AppAck | An application-level acknowledgement |

*Table 7.4 — Confirmation and error subtypes on the CONFIRM channel. Their exact payloads are in Appendix F.*

## 7.5 Heartbeat and Supervision

The supervisor monitors agent liveness with a ping/pong exchange on the HEARTBEAT channel: the supervisor sends `Ping` carrying a sequence number, and a healthy agent echoes it back as `Pong` with the same number. An agent that fails to answer can be restarted according to its configured policy. The supervisor, its configuration, and agent policies are covered from the author’s side in Volume 3.

# 8 Service Modules

## 8.1 Overview

Beyond the router and the control protocol, UMM ships a set of ready-made agents. Each is an ordinary agent — it attaches and uses the bus like any other — so this chapter describes what each one does *on the bus*, at the protocol level. How to run them was shown in Volume 1; how to write your own is Volume 3.

| **Module** | **mtype** | **What it does on the bus** |
|---|---|---|
| **Timer** | 2 | Sends scheduled and repeating messages on request. A client sends a timer request naming the message to fire and the interval; the timer agent republishes it on schedule until cancelled. |
| **Type directory** | 10 | The central registry of known TLV types. Agents register and look up type definitions so that tools can render custom types by name. |
| **Database** | 8 | Subscribes to configured message types and writes each to a relational database (SQLite via an adapter interface). Write-only at present; a logging and audit sink. |
| **Bridge** | 11 | Connects two routers so an agent on one side can receive messages published on the other — by remote subscription or ForwardRequest — delivered on channel 7 and tagged with the source router (§8.10). |
| **Feed** | 14 / 15 | Polls RSS/Atom feeds and publishes each new item as a message (mtype 15); source lifecycle events go on mtype 14. |
| **Parser** | — | A diagnostic subscriber: decodes and prints bus traffic in human-readable form, resolving type, subtype, and meta names. Its display names and colours are configured per project in a project file (Volume 1, Appendix F). |
| **Send** | — | A client that publishes messages on demand — interactively, from a scripted file, or by replaying a recorded session; the scriptable counterpart to the console’s Send tab. |
| **umm_ms** | 16 | Publishes its standard input — typically a command's output piped into it — one message per line (§8.12). |
| **umm_cmd** | 17 | Runs command lines it receives and reports start, exit and errors; with umm_ms, runs a command on any node and returns the output (§8.12). |
| **String / coord match** | — | External match plugins that handle text and coordinate comparison for the router (§5.3). |

*Table 8.1 — The standard service modules.*

Most of these agents have a fixed primary mtype — the timer on 2, the FSM on 5, the database on 8 — and that is what they use when there is a single one of each on the bus. A larger system, though, often runs **several instances of the same service**, one per project or machine, and they must not collide: two timers both answering requests on mtype 2 would each pick up the other's clients. A service instance is therefore given a **project-scoped mtype** at launch with `--type N` (written `type = N` in `umm.conf`), which relocates the agent's identity — and the mtype on which it receives requests and control messages — into the project's own range.

The convention is that each project reserves a block of mtypes around a base — the tank project at 5000, the sorting project at 1000. A project's database takes the base plus the database's own default of 8 (tank 5008, sorting 1008); its timers and FSMs, of which a project may run several, take small per-project sub-ranges — timers at base + 50, 51, … (tank 5050; sorting 1050, 1051) and FSMs at base + 55, 56, … (tank 5055; sorting 1055, 1056). The timer, FSM and database all accept `--type`. The override applies per process, so each project-scoped instance runs as its own process — which is how the supervisor and `runumm` launch them — and `runumm validate` checks the configured `type` values for clashes. The default mtype is given for each agent below; substitute the project-scoped value wherever a project runs its own instance. The exact payload of every service message named in this chapter — each request and the replies it draws — is catalogued in Appendix F.3.

## 8.2 The Timer

The timer (mtype 2) sends messages on a schedule on behalf of other agents. It holds no configuration file: a timer is told what to do entirely through messages. A client publishes a timer request — `TimerRequest` (subtype 101) — carrying the message to fire (a nested `Msg` TLV), an optional `UTime` interval and an optional `Int` repeat count, and the timer replies with `TimerConfirmed` (103) giving a reference number, or `TimerError` (104) on a bad request. A one-shot timer omits the interval; a repeating timer gives an interval and a count, where a count of `0` means repeat forever. A running timer is cancelled by publishing `TimerCancel` (102) with its reference number.

Because the timer takes no file, its only configuration is at launch — the router to attach to and a name:

```
python3 -m umm.modules.timer --router localhost --port 5300 --name timer
```

A project that needs its own timer gives it a project-scoped mtype with `--type` — the tank project's timer runs as `--type 5050` so its requests and confirmations stay clear of the core timer on 2. The full request and response wire layout is given in the timer reference; see Volume 3 for the client-side helper that builds these messages.

## 8.3 The Type Directory

The type directory (mtype 10) is the network's registry of TLV types. It is itself an ordinary agent — it attaches, subscribes and publishes like any other — so more than one can run (for example a plant-local directory alongside a company-wide one), and any client may subscribe to be told when a new type is registered. The built-in types are always known without the directory; the directory exists so that **custom** application types can be looked up by name across the bus, which is what lets tools such as the console render an unfamiliar type by its registered name rather than as raw bytes.

Like the timer, the type directory is configured only at launch:

```
python3 -m umm.modules.typedir --router localhost --port 5300 --name typedir
```

The `--min-id` option (default 100) sets the lowest type id handed out for dynamic registration, keeping application types clear of the built-in range. One or more `--typedir FILE` options preload type definitions from a file at startup.

## 8.4 The Watchdog

The watchdog is a liveness monitor. It subscribes to the router's lifecycle notifications and, when an agent it has been told to watch detaches unexpectedly, it can restart that agent and raise an operator alert. It is the lightweight alternative to the supervisor (§8.7) for the case where you only want to react to a specific agent disappearing rather than manage the whole stack.

A watched agent is named by its mtype, with an optional restart command:

```
python3 -m umm.modules.watchdog --router localhost --port 5300 \
    --watch 1002 "runumm start conveyor" \
    --alert-mtype 1001 --alert-subtype 199
```

`--watch` may be repeated, once per agent. `--alert-mtype` (0 disables alerts) and `--alert-subtype` (default 199, the operator-message convention) control where the watchdog publishes its alert when a watched agent goes down.

## 8.5 The FSM and the .fsm Language

Many control agents are naturally a state machine: in a given state, certain messages cause an action and a move to another state. The FSM module (mtype 5) lets such an agent be written as a plain-text `.fsm` file rather than code. The file is loaded at launch and the module runs as a normal agent, subscribing to the messages that trigger its transitions and publishing the messages each transition sends. The tank-level controller in Volume 1 and the sorting machine's controllers are all `.fsm` files.

A file is a list of `STATE` blocks; within a state, each `NEXT_STATE` block names a transition, listing the `RCV_MSG` lines that trigger it (with optional content criteria) and the `SND_MSG` lines to publish when it fires. The tank controller, in full:

```
STATE Start
    NEXT_STATE Filling
        RCV_MSG  5000,102 Float <= 20      # level low
        SND_MSG  5001,101 Bool True        # pump on
STATE Filling
    NEXT_STATE Emptying
        RCV_MSG  5000,102 Float >= 80      # level high
        SND_MSG  5001,101 Bool False       # pump off
STATE Emptying
    NEXT_STATE Filling
        RCV_MSG  5000,102 Float <= 20
        SND_MSG  5001,101 Bool True
```

A `RCV_MSG` criterion is an ordinary content match: `Float <= 20` compares the message's first `Float` field positionally, exactly as a subscription does (Chapter 6). To match a field by key rather than position, add a `meta=` qualifier — `Int meta=100 >= 0` — and several criteria sharing a meta then AND together on the one field, which is how a range is expressed. A state can be a **tuple** of independent dimensions — `STATE (Idle, Running, BinsOK)` — so that, say, an emergency stop can force one dimension without enumerating every combination of the others; the `SAME` keyword in a `NEXT_STATE` tuple leaves a dimension unchanged. A single `.fsm` can also run as several independent machines, one per unit, each filtered to its own identifier.

At launch the FSM requires its config file:

```
python3 -m umm.modules.fsm --config examples/tankLevel/tankLevel.fsm
```

Once running it answers control messages on mtype 5: `Force` (101) to force a state, `Restart` (102) to reload the file, and `Status` (103), to which it replies with `StateInfo` (104). A project FSM is given a project-scoped mtype with `--type` — on, say, 5055 rather than the default 5 — and then receives its control messages there. The complete `.fsm` grammar — every directive, the operator syntax, tuples and `SAME`, `INITIAL_STATE`, the `SUBSCRIPTIONS` directive and the pass-through `SND_MSG` form — is given in Appendix E.5.

## 8.6 The Database

The database agent (mtype 8) subscribes to configured message types and writes each matching message to a row in a relational database. It is, in effect, a logging and audit sink that any other agent can feed simply by publishing. SQLite is the default and needs nothing installed; PostgreSQL and MySQL are available when the corresponding driver is present.

What the agent records is defined by a configuration file, `database.conf`. A `[database]` section selects the backend and connection; each `[table.<name>]` section subscribes to one `(mtype, subtype)` pair and maps the message's TLV fields to SQL columns. A minimal example that logs a temperature reading:

```
[database]
backend = sqlite
path    = umm_data.db

[table.temperature_readings]
mtype   = 100
subtype = 1
columns =
    Float  -> value_celsius   REAL
    UShort -> alarm_level     INTEGER
    UTime  -> sensor_time     TEXT
```

Every row also gets a set of automatic columns the agent adds for you — an auto-increment `id`, the wall-clock arrival time `received_at`, the origin router `origin_site` and `origin_node`, and the message `msg_id` — so you never declare those. Where a message carries several TLVs of the same type, a meta-word qualifier in the column spec (`Char[0]`, `Char[1]`) picks the right one; without it the first TLV of that type wins, in arrival order. A subtype of `0` is a wildcard that captures every subtype of the mtype.

The agent is launched with its config file. The UMM distribution includes a pre-built `umm_data.db` (at the project root) with all demo tables already created and no records, so the demos run without any setup step. If you need a fresh database or are setting up your own tables, run the agent once with `--create-tables` so it issues `CREATE TABLE IF NOT EXISTS` for each mapping before normal use:

```
python3 -m umm.modules.database --config database.conf --create-tables   # only needed for new tables
python3 -m umm.modules.database --config database.conf                    # thereafter
```

A comprehensive description of SQL is beyond the scope of these manuals. The following gives enough to inspect what the demos have recorded. Connect with any SQLite client — the command-line `sqlite3` tool or a graphical browser such as DB Browser for SQLite — and open `umm_data.db` from the project root. To list all tables:

```
sqlite3 umm_data.db .tables
```

Most recent tank level readings (tank demo, table `tank_level_readings`):

```
SELECT received_at, tank_number, level_percent
FROM   tank_level_readings
ORDER  BY id DESC LIMIT 20;
```

Count pump start events per tank:

```
SELECT tank_number, COUNT(*) AS pump_starts
FROM   pump_start_events GROUP BY tank_number;
```

Most recent scan results (sorting demo, table `parcel_scans`):

```
SELECT received_at, sort_code, bin_number
FROM   parcel_scans ORDER BY id DESC LIMIT 20;
```

Every row gets automatic columns regardless of which demo: `id` (auto-increment primary key), `received_at` (UTC arrival time), `origin_site` and `origin_node` (the router that the message came from), and `msg_id`. The full set of tables and their columns is defined in the demo’s database config file (Appendix E.4).

With `--notify` the agent publishes a `RecordSaved` (101) message after each successful insert, which is off by default. A project running its own database gives it a project-scoped mtype with `--type` — the tank project's database attaches on 5008 rather than the default 8. The full file format — every backend's connection keys, the complete column-spec grammar and the auto-column set — is in Appendix E.4.

## 8.7 The Supervisor

The supervisor (mtype 12) starts the agents that make up a system, watches them, and restarts them according to a per-agent policy. It is the component that turns a set of separate programs into a managed stack. It reads `supervisor.conf`, one `Start` directive per line, each naming a command to run and an optional policy.

```
Start "python3 -m umm.modules.timer   --router {router} --port {port} --name timer"    E
Start "python3 -m umm.modules.typedir --router {router} --port {port} --name typedir"  E
Start "python3 umm_gui/server.py       --router {router} --port {port} --gui-port 8765"
Start "python3 -m umm.tools.send --file init.conf --router {router} --port {port}"      O
```

The `{router}` and `{port}` placeholders are substituted at launch with the host and port the supervisor itself connected to, so the same file works wherever it is deployed. The policy flags are:

| **Flag** | **Meaning** |
|---|---|
| `C` | CRITICAL — attaches with `PERM_KEEP_CONN` so the router stores messages for the agent while it is down; restarted on detach. |
| `E` | ESSENTIAL — restarted on detach, but the router does not store messages while it is down. |
| `H <secs>` | HEARTBEAT — the supervisor pings the agent every `<secs>` seconds; two missed replies are treated as dead and the agent is restarted. Combinable with C or E. |
| `O` | ONESHOT — runs once and exits; exiting is normal, not a failure (used for the startup script). Must be last in the file. |

`C` and `E` are mutually exclusive. An agent with no flag is started once and not monitored. When an agent does fail, the supervisor restarts it with an exponential backoff — 2 s, 4 s, 8 s, capped at 60 s — and after a number of failed attempts (five by default, set with `--max-restarts`) declares it dead and stops trying. The supervisor publishes lifecycle events as agents start, stop and fail, and accepts `StartAgent`, `StopAgent` and `RestartAgent` messages so the running stack can be controlled from the bus.

```
python3 -m umm.modules.supervisor --router localhost --port 5300 --config supervisor.conf
```

The complete `supervisor.conf` grammar is in Appendix E.3. In normal use you do not invoke the supervisor by hand — the start script and `runumm` (Volume 1) launch it for you from the system configuration described next.

## 8.8 The Parser

The parser is a diagnostic subscriber: it decodes the traffic on the bus and prints it in human-readable form, resolving mtype, subtype, type and meta words to names. It is the single most useful tool while developing, and it is purely an observer — it publishes nothing and changes nothing.

By default the parser subscribes to everything; flags narrow what it shows. `--channel N` (repeatable) restricts it to particular channels and `--exclude-channel N` hides them; `--mtype N` (repeatable) and `--subtype N` filter by type. `--heading` prints a column header, `--flags` shows non-zero message flags, `--hex` and `--raw` dump payloads, and `--record FILE` captures the session for later replay by the send tool.

```
runumm start parser                   # watch everything
runumm start parser --channel 1       # application bus only, hide infrastructure
runumm start parser —help                 # display options
```

What the parser is **named and coloured** by is, in turn, configurable. Display names for application mtypes and subtypes, readable labels for application meta words, and the colour rules for the output all live in a project file, loaded with `--project`:

```
runumm start parser --project examples/tankLevel/tank.conf
```

An installation-wide `project.conf` at the project root is always loaded first, then each `--project` file layers on top, last wins. The file's `[names]`, `[meta]` and `[colors]` sections, their precedence, and the legacy `parser.conf` and `umm_names.conf` files are documented in full in Appendix E.6.

## 8.9 The Feed Agent

The feed agent (mtype 14 for source control, mtype 15 for items) polls RSS and Atom feeds and republishes each new item as a UMM message, turning an external news source into bus traffic. It requires the `feedparser` package. Its `feed.conf` holds only connection-level defaults — the default poll interval, how long a seen item is remembered to suppress duplicates, and the HTTP user-agent. The feed **sources** themselves are not in the file: they are added at runtime by publishing `AddFeed` (mtype 14, subtype 201) messages carrying the source name, URL and optional poll interval, and removed with `RemoveFeed` (202). The usual way to supply the initial list is the startup script (Appendix E.8). See Appendix E.7 for the `feed.conf` keys.

## 8.10 The Bridge and the Match Plugins

### The bridge

The **bridge** (`umm.modules.bridge`) connects two routers, A and B, so that an agent on either can receive messages published on the other. It is a layer on top of UMM messaging: an ordinary agent on each router (mtype 11 on A and 111 on B by default), configured entirely by the messages it receives. The routers know nothing about it.

**Remote subscriptions.** An agent asks for another router's messages by subscribing on channel 7 (BRIDGE) with a `RouterId` TLV *first* in its criteria, followed by any ordinary criteria. The bridge mirrors the subscription — without the RouterId — onto the far router's app bus. Each matching message is published back on channel 7 with the source router's `RouterId` TLV in front of the original payload, so the requester's criteria line up exactly and it can see where the message came from. A RouterId of `0.0` means "whichever router is across this bridge"; a subscription naming a router that is not across the bridge is not mirrored. Volume 3, Chapter 10 shows the code.

The channel the subscription is made on decides where the bridge looks and where it answers:

| **Subscribed on** | **Mirrored on the far router** | **Copies published locally on** |
|---|---|---|
| 7 (BRIDGE) — recommended | 1 (app bus) | 7 |
| 0 (all channels) | 0 | 7 |
| any other channel N | N | N |

Channel 7 keeps remote traffic off the local app bus, so local agents that subscribe to the same mtype never see it.

**ForwardRequest.** As an alternative to a remote subscription, an agent can send `ForwardRequest` (subtype 101) to the bridge's mtype with `Int(mtype) Int(subtype)` (0 = any). Matching messages from the far router's app bus then arrive on channel 7, tagged the same way, and the bridge replies `ForwardAck` (102) with the far router's id. A repeated request is ignored; `ForwardCancel` (108) with the same payload stops it, and so does the requester detaching.

**How the bridge keeps track.** The router's own subscription table is the truth. The bridge listens for `Register`, `Unregister` and `AgentDetached` notifications on each router. Each one prompts it to ask that router for the agent's current subscriptions — `ListSubs` with an `Int(attach_id)` filter (Appendix F.2) — and bring its mirrors into line. It also re-reads the whole table whenever it connects or reconnects, and every 30 seconds, so it recovers from anything it missed. A new or removed subscription is reflected within about half a second. Agents with identical remote subscriptions share one mirror on the far router.

**Loops.** A message whose first TLV is already a `RouterId` has been bridged once and is never forwarded again. Every forward is therefore a single hop, and parallel bridges or a ring of routers cannot loop or multiply messages. It also means a subscription can only reach the router directly across a bridge.

**Liveness.** When one side has been quiet for `--hb-interval` seconds the bridge pings itself through that router (its own mtype, subtype 105, on the HEARTBEAT channel). If the echo does not return within `--hb-timeout` seconds the bridge drops the connection and reconnects — this catches a router that has stopped responding but still holds its socket open. After any reconnect the bridge re-reads both subscription tables.

**Status and events.** `Status` (103) returns a JSON report (`StatusReply`, 104): each side's address, router id and connection state, the mirrors held on each router, the remote subscriptions and forward requests counted, routers seen, and the heartbeat state. `RouterSeen` (106) is published on both sides when a router's traffic first crosses the bridge, and `RouterGone` (107) after 60 seconds without any.

**Running a bridge.**

```console
$ python3 -m umm.modules.bridge --router-a localhost:5300 --router-b 192.168.1.2:5300
```

| **Option** | **Default** | **Meaning** |
|---|---|---|
| `--router-a HOST:PORT` | `localhost:5300` | The local router (must be reachable at start). |
| `--router-b HOST:PORT` | required | The far router; the bridge waits for it if it is not up yet. |
| `--mtype-a N` / `--mtype-b N` | 11 / 111 | The bridge's mtype on each router. |
| `--name NAME` | `UMMBridge` | Process-name prefix (`NAME-A`, `NAME-B`). |
| `--hb-interval S` | 10 | Quiet seconds before a side is pinged. |
| `--hb-timeout S` | 30 | Seconds to wait for the echo before reconnecting. |
| `--debug` | off | Verbose logging. |

Under `runumm` a bridge is an `[agent.bridge-<name>]` section or a `UMM_BRIDGE_<NAME>` environment variable (Appendix E.2); `runumm start bridge` starts every configured bridge. The bridge works the same with the Python and C routers.

### The match plugins

The **string** and **coordinate** match plugins are not agents in the ordinary sense but external matchers the router consults for text and spatial comparisons; they are described with the router's dispatch path in §5.3. Both are launched by the standard supervisor configuration and need no per-use setup.

## 8.11 The Send Tool

The send tool is a client that publishes messages on demand — the scriptable counterpart to the console's Send tab, and the usual way to put traffic on the bus by hand while developing. It has three modes. Given a message on the command line it publishes once and exits; with `--interactive` it opens a REPL where each typed line is a message; and with `--file FILE` it plays a script of messages and `wait` directives — which is exactly how the startup script `init.conf` is run.

A message — on the command line, at the REPL, or in a file — is written `mtype,subtype [TypeName value ...]`, with the case-insensitive type names used throughout (`Int`, `Bool`, `Char`, `Float`, `UInt`, `UTime`, and any registered application type). A value may carry a match operator, which makes the tool useful for testing subscriptions by hand:

```
./runumm start send 5000,101 Float 25.3      # publish one message, then exit
./runumm start send                            # interactive REPL
send> 100,1 Int 42 Float 25.3                  # example REPL message
run umm start send --file init.conf                    # play a startup script
runumm start send 100,1 Float > 80.0                   # send with a match operator
runumm start send --help                               # display send options
```

A few conveniences are built in. `--timer SECS` with `--timer-mtype`/`--timer-subtype` issues a timer request rather than making you assemble one by hand; `--trusted --shutdown` (optionally `--delay N` and a message) asks the system to shut down; and `--replay FILE` replays a session captured by the parser's `--record` option, at the original timing or scaled with `--speed`. The message-script format the tool shares with `init.conf` is given in Appendix E.8.

## 8.12 umm_ms and umm_cmd — Remote Commands

Two small agents work together to run a command on any node and return its results as messages. **umm_ms** (mtype 16) publishes its standard input; **umm_cmd** (mtype 17) runs command lines it receives. A command is run through a shell, so it can be a pipeline — and piping it into umm_ms is how its output comes back:

```
Run:  "df -h | umm_ms"
Run:  "tail -f /var/log/syslog | umm_ms --type 9300"
Run:  "systemctl restart pump-controller"
```

**umm_ms** reads standard input and publishes one `Line` (101) per line — or per *N* characters with `--chunk N` — then `End` (102) when the input closes. Each Line carries a request id, a sequence number from 1 (so a gap is visible) and the text without its newline. It is equally useful by hand: `tail -f app.log | umm_ms` puts a log on the bus.

**umm_cmd** answers `Run` (101) — `Int` request id, `Char` command line, optional `Int` timeout — with `Started` (102, the process id), then `Exit` (103, the exit code and the last 2 KB of standard error) or `Error` (104: refused, could not start, timed out). `Kill` (105) stops a running command's whole pipeline. Every reply carries the request id and a reference to the Run message. Inside a command umm_cmd sets `UMM_ROUTER` (so umm_ms finds the same router), `UMM_REQUEST_ID` (so umm_ms tags its Lines with the request id), and puts umm_ms on the `PATH`. Commands run under `bash -o pipefail` where available, so a failing first command is not hidden by umm_ms succeeding. Standard output that is not piped into umm_ms is discarded.

Several umm_cmd agents on one mtype all run every command — a broadcast to those nodes. Give a node its own mtype with `--type` to address it alone. With `--from-router SITE.NODE` umm_cmd also takes commands from that router through a bridge (§8.10); replies and umm_ms output are published on its own router, and the controller receives them with remote subscriptions.

**Safety.** UMM has no authentication, so umm_cmd will not start without an explicit choice: `--allow-any` runs whatever arrives; `--allow-file FILE` runs only command lines matching the patterns in FILE. A pattern matches a whole command line; `*` matches any text except shell syntax (`; & | $ ` < > ( ) { } \ ' "` and newlines), so a wildcard cannot chain on another command, and a trailing ` *` also matches nothing. umm_cmd refuses to run as root unless `--allow-root`, applies a time limit (`--timeout`, default 600 s; a Run may set its own, 0 = none), runs at most `--max-running` commands at once (16), and logs every command with its sender. The supplied `cmd.allow` permits a few read-only commands.

| **Option** | **Meaning** |
|---|---|
| `--allow-any` / `--allow-file FILE` | What may run (one is required). |
| `--allow-root` | Permit running as root. |
| `--timeout S` | Default time limit per command (600; 0 = none). |
| `--shell PATH` | Shell to use (default `bash -o pipefail`, else `/bin/sh`). |
| `--max-running N` | Commands at once (16). |
| `--from-router SITE.NODE` | Also take commands from that router through a bridge. |
| `--chunk N` (umm_ms) | N characters per message instead of one line. |
| `--channel N` (umm_ms) | Channel to publish on (1). |

## 8.13 Standard Agent Options

Every supplied agent and example takes the same standard options, from `umm/cli.py`:

| **Option** | **Meaning** |
|---|---|
| `--router HOST[:PORT]` | Router to connect to. Default: `UMM_ROUTER`, else `localhost`. |
| `--port N` | Router port. Default: from `UMM_ROUTER` or `umm.conf`, else 5300. |
| `--name NAME` | Process name on the bus. |
| `--type MTYPE` | The agent's own mtype — this is what `runumm` passes for `type =` in `umm.conf`. |
| `--permanent` | Attach as a permanent agent: the router keeps its messages while it is away, and it reconnects. The supervisor adds this for agents marked `C`. |
| `--debug` | Verbose logging. |
| `--version` | Print the UMM version and exit. |

Options are long-only (`-h` for help is the one short form) and cannot be abbreviated, so a mistyped option is an error rather than a guess. Agent-specific options are unchanged.

`--type` moves every service with an mtype of its own: timer (2), FSM (5), database (8), type directory (10), supervisor (12), GUI server (13 — used by each browser session's agent), feed (14; its items move to the next mtype up), umm_ms (16), umm_cmd (17), the send tool (its attach mtype; `--attach-mtype` still works), and the example agents. The parser, the watchdog, the match plugins and the sorting simulation have no mtype of their own and so no `--type`.

# Appendix A — mtype Namespace

| **Range** | **Use** |
|---|---|
| 0 | Null / unused. |
| 1 – 17 | Standard UMM services (Table 7.1). |
| 20 | Used for utility and information messages |
| 18 – 99 | Reserved for future system use (5–20 system-wide; 21–99 domain/group by convention). |
| 100 – 999 | Application types (the distribution uses 100–104 for sample classes: Sensor, Actuator, Alarm, Process, Console). |
| 1000 + | Free for users. The tank demo uses 5000–5001; the sorting demo uses 1001–1006; the chess demo uses 2000–2003. |

# Appendix B — Channel Quick Reference

| **No.** | **Name** | **Carries** |
|---|---|---|
| 0 | ALL | Subscription wildcard (matches any channel) |
| 1 | APP | Application traffic |
| 2 | CONFIRM | Confirmations and errors |
| 3 | DEBUG | Debug output |
| 4 | META | Capability / version responses |
| 5 | HEARTBEAT | Liveness ping / pong |
| 6 | SUPERVISOR | Supervisor control |
| 7 | BRIDGE | Bridged traffic (§8.10) |
| 8–10 | (reserved) | Future system use |
| 11–127 | (user) | Application-defined |
| 128–255 | SIM | Simulation / test (SIM+N sub-channels) |

# Appendix C — Wire-Format Summary

Fixed header (56 bytes, big-endian)

```
VersionId  4   ummIdent msgVersion major minor
AttachId   8   router_id(4) + id(4)
Origin     8   router_id(4) + id(4)
UTime      12  secs(4) ms(2) timezone(2) dst(2) pad(2)
Flags      4
RegId      4   registration id (0 for router messages)
MsgId      4   message sequence id
Mtype      4
SubType    4
Channel    1
Reserved   3   zero on send
----------------------------------------------
TData      .   TLVs, terminated by a Term (type 0) TLV
```

TLV (16-byte header + value, big-endian)

```
Type    4   TLV type id (0 = Term terminator)
Match   4   operator in a subscription; 0xFFFFFFFF = ignore
Meta    4   type-scoped qualifier; 0 = unqualified
Length  4   value length in bytes
Value   .   Length bytes
```

# Appendix D — Match-Word Reference

The match word’s meaning depends on the TLV type. The numeric operators apply to scalar types; text and coordinate operators are provided by their plugins.

### Numeric (Int, UInt, Short, UShort, Float)

| **Value** | **Operator** |
|---|---|
| 0 | =  equal |
| 1 | !=  not equal |
| 2 | >  greater than |
| 3 | &lt;  less than |
| 4 | >=  greater or equal |
| 5 | &lt;=  less or equal |
| 0xFFFFFFFF | ignore (wildcard — matches any value) |

### Text (String / Char)

| **Value** | **Operator** |
|---|---|
| 0 | =  exact |
| 1 | !=  not equal |
| 2 | CI=  case-insensitive equal |
| 3 | CI!=  case-insensitive not equal |
| 5 | *!=  wildcard not match |
| 6 | contains  (case-insensitive substring) |
| 7 | *=  wildcard (*, ?, [seq]) |
| 8 | soundslike  (phonetic) |

### Coordinate (CoOrd)

| **Value** | **Operator** |
|---|---|
| 0 | =  exact |
| 1 | !=  not equal |
| 11 | within  (2D circle: cx, cy, radius) |
| 12 | within3d  (3D sphere: cx, cy, cz, radius) |
| 13 | bbox  (2D box: x1, y1, x2, y2) |

# Appendix E — Configuration File Reference

This appendix is the authoritative reference for every configuration file in a UMM installation. The service chapters (Chapter 8) introduce each file and show the common case; the complete grammar for each is here. Where an inline example in Chapter 8 and the grammar here appear to differ, this appendix is correct.

The files fall into three groups: the **service manager** file that starts the whole system (`umm.conf`); the **per-agent** files that configure individual services (`supervisor.conf`, `database.conf`, the `.fsm` files, `feed.conf`, `init.conf`); and the **display** files that name and colour what tools show (`project.conf`, `parser.conf`, `umm_names.conf`). All are plain text. Lines beginning with `#` are comments, and blank lines are ignored.

## E.1 File Locations and Loading Order

`umm.conf`, `supervisor.conf`, `init.conf` and the installation-wide `project.conf` live at the project root and are found relative to it regardless of the working directory. Per-demo files live with their demo under `examples/<demo>/`. A file named explicitly on a command line (for example `--config examples/tankLevel/tank_database.conf`) is resolved from the working directory. The parser's display files layer: the root `project.conf` is loaded first, then each `--project` file in turn, last value winning.

## E.2 umm.conf — the service manager

`umm.conf` is read by `runumm` / `umm_ctl.py` and describes the whole system: the router's address, the GUI port, and every agent the manager can start, grouped so that related agents start together. It is the only file the service manager itself consumes.

The `[settings]` section holds installation-wide values:

| **Key** | **Meaning** |
|---|---|
| `router` | Address agents are told to connect to. Unless it names a loopback address it is also the interface the router binds to. With the default (`localhost`) the router binds every interface and already accepts other machines — remote agents just use this host's real address. Set a specific IP only to restrict the bind; do not use `0.0.0.0`, which would also tell local agents to connect to 0.0.0.0. |
| `router_b` / `port_b` | Default far router for bridges (overridden per bridge — see below). |
| `port` | Router TCP port (default 5300). |
| `router_id` | Router identity as `site.node`; auto-detected from the primary IP if omitted. |
| `gui_port` | Port the web console server listens on (default 8765). |
| `log_dir` | Directory for per-agent log files. |
| `python` | Python interpreter used to launch agents (default `python3`). |

Each agent the manager knows about is an `[agent.<name>]` section:

| **Key** | **Meaning** |
|---|---|
| `module` | Python module run with `-m` (e.g. `umm.modules.timer`), or `umm.router` for the router. |
| `group` | Group the agent belongs to (e.g. `core`, `tank`, `sorting`). `runumm start <group>` starts a group. |
| `after` | Ordering: `-` (first, the router), `router`, `core`, or `manual` (only started when named explicitly). |
| `name` | Process name the agent attaches with. |
| `type` | The agent's primary mtype, for discovery. |
| `required` | `true` for agents the system cannot run without (router, supervisor). |
| `singleton` | `true` to refuse to start a second copy. |
| `restart` | `always` to have the manager relaunch the agent if it exits. |
| `options` | Arguments appended to the launch command, e.g. `--config database.conf`. |

A typical core stack declares the router and the supervisor, and leaves everything else to the supervisor:

```
[settings]
router   = localhost
port     = 5300
gui_port = 8765
log_dir  = logs
python   = python3

[agent.router]
module    = umm.router
group     = core
after     = -
required  = true
singleton = true

[agent.supervisor]
module    = umm.modules.supervisor
group     = core
after     = router
required  = true
singleton = true
options   = --config supervisor.conf
```

A bridge to another router (§8.10) is an `[agent.bridge-<name>]` section with `module = umm.modules.bridge`. Its far router comes from, in increasing priority: `router_b` / `port_b` in `[settings]`; an environment variable `UMM_BRIDGE_<NAME>=host:port[,mtype_a=N][,mtype_b=N]`; and `--router-b host:port`, `--mtype-a N`, `--mtype-b N` in the section's `options`. Setting the environment variable alone is enough — a section is created automatically (group `bridge`, restart `always`). Router A is always the router this `umm.conf` describes. The router itself takes its options (§5.7) from `options =` in `[agent.router]`. Database setup is conventionally a one-shot agent in a `setup` group whose `options` include `--create-tables`, run once to create the tables in a new database. The supplied `umm_data.db` already has all demo tables created, so this step is only needed when you add your own tables or recreate the database from scratch.

The `type` key is also how a supplied service is **project-scoped**. When set, the manager launches the agent with `--type N`, relocating its identity and the mtype on which it receives requests and control into the project's range, so that several instances of one service can coexist (§8.2). By convention each project reserves a block of mtypes around a base (the tank project at 5000, the sorting project at 1000). A project's database takes the base plus the database default of 8 — tank 5008, sorting 1008; its timers and FSMs take small per-project sub-ranges, timers at base + 50, 51 and FSMs at base + 55, 56 (a project may run several of each — sorting has FSMs on 1055 and 1056). The timer, FSM and database all honour `--type`, which the manager forwards from the `type` key; `runumm validate` reports any two agents that claim the same `type`.

## E.3 supervisor.conf — the agent supervisor

`supervisor.conf` is a list of `Start` directives, one per line, read by the supervisor (§8.7). Each is:

```
Start "command and its arguments"  [C | E]  [H <secs>]  [O]
```

The command is quoted in full. Two placeholders are substituted at launch: `{router}` with the supervisor's router host and `{port}` with its port, so the file is portable across deployments. The optional flags set the agent's policy:

| **Flag** | **Policy** |
|---|---|
| `C` | CRITICAL. The agent attaches with `PERM_KEEP_CONN`; the router stores messages addressed to it while it is down, delivering them on reattach. Restarted on detach. |
| `E` | ESSENTIAL. Restarted on detach, but no messages are stored while it is down. |
| `H <secs>` | HEARTBEAT. The supervisor pings the agent every `<secs>` seconds; the agent must answer (the `HeartbeatMixin` does this automatically). Two missed replies count as dead. Combinable with `C` or `E`. |
| `O` | ONESHOT. The command runs once and exits; its exit is expected and not treated as a failure. Used for the startup script. Must be the last directive. |

`C` and `E` are mutually exclusive; a directive with no flag is started once and not monitored. After a failure the supervisor restarts the agent with exponential backoff (2 s, 4 s, 8 s … capped at 60 s); after `--max-restarts` failed attempts (five by default) it declares the agent dead and stops. The supervisor publishes `AgentStarted`, `AgentStopped` and `AgentFailed` as these things happen, and accepts `StartAgent`, `StopAgent` and `RestartAgent` control messages on mtype 12.

## E.4 database.conf — the database agent

`database.conf` has one `[database]` section and any number of `[table.<name>]` sections, read by the database agent (§8.6).

The `[database]` section selects the backend and its connection:

| **Key** | **Applies to** | **Meaning** |
|---|---|---|
| `backend` | all | `sqlite` (default, built in), `postgres` (needs `psycopg2-binary`) or `mysql` (needs `mysql-connector-python`). |
| `path` | sqlite | Path to the database file; resolved from the working directory. |
| `host` `port` | pg / mysql | Server address (postgres default 5432, mysql 3306). |
| `name` | pg / mysql | Database name. |
| `user` `password` | pg / mysql | Credentials. |

Each `[table.<name>]` section subscribes to one message and maps it to a table. The section name after `table.` is the SQL table name. `mtype` and `subtype` select the message; `subtype = 0` matches every subtype. `columns` is a multi-line value, one mapping per line:

```
[table.parcel_records]
mtype   = 1004
subtype = 104
columns =
    Int[0]  -> sort_code     INTEGER
    Int[1]  -> bin_number    INTEGER
    Int[2]  -> tracking_num  INTEGER
```

A mapping line is `TypeName[mword] -> column_name SQL_TYPE`. The type name is case-insensitive and may be any built-in (`Raw, Int, UInt, Short, UShort, Float, Bool, Char, UTime, AttId, CoOrd, LogId, MsgRef, RouterId`) or any registered application type. The `[mword]` qualifier is optional and disambiguates several TLVs of the same type in one message — `Char[0]` versus `Char[1]` — by their meta word; omitted, the first TLV of that type in arrival order is used. The SQL type is passed through to the backend (`TEXT`, `INTEGER`, `REAL` for SQLite; `VARCHAR(n)`, `DOUBLE PRECISION`, `BOOLEAN` for the others). A configured column that is absent from a received message is stored as `NULL`.

Five columns are added to every table automatically and must not be declared: `id` (auto-increment primary key), `received_at` (UTC arrival time), `origin_site` and `origin_node` (the originating router from the message origin), and `msg_id` (the message sequence number).

On a new installation, or when adding your own tables, run the agent once with `--create-tables`, which issues `CREATE TABLE IF NOT EXISTS` for each section. The supplied `umm_data.db` already contains all demo tables, so this step is only needed when you add your own tables or start from a blank database. `--notify` makes the agent publish `RecordSaved` (subtype 101) after each insert; it is off by default and can also be toggled at runtime with `SetNotify` (103).

## E.5 The .fsm Language

A `.fsm` file is the complete program for an FSM agent (§8.5), read with `--config`. It is a sequence of `STATE` blocks, optionally preceded by directives. Comments run from `#` to end of line. A state name in parentheses may span lines.

**State names and dimensions.** A state is named after `STATE`:

```
STATE Idle
STATE (Idle, Running, BinsOK)        # a multi-dimensional (tuple) state
STATE (*, EStopped, *)               # wildcard dimensions match any value
```

**Transitions.** Inside a state, each `NEXT_STATE` block is one transition — the messages that trigger it and the messages it sends:

```
STATE Start
    NEXT_STATE Filling
        RCV_MSG  5000,102 Float <= 20
        SND_MSG  5001,101 Bool True
```

A tuple `NEXT_STATE` may use `SAME` to leave a dimension unchanged, which is how one transition can change a single dimension from any combination of the others:

```
NEXT_STATE (SAME, EStopped, SAME)    # force the safety dimension only
```

**RCV_MSG — triggers.** The form is `RCV_MSG mtype,subtype [criteria...]`. With no criteria it matches the type and subtype alone, any data. A criterion is `TypeName [meta=N] [operator] value`, matching the message's field of that type. Without a `meta=` qualifier the comparison is positional — it tests fields in order; with a non-zero `meta=N` it is keyed, testing the field carrying that meta word, and several criteria sharing one meta therefore AND together on the same field (the way a range is written):

```
RCV_MSG  100,1 Int 42                 # first Int equals 42
RCV_MSG  100,1 Char "ready"           # first Char equals "ready"
RCV_MSG  100,1 Int meta=100 >= 0      Int meta=100 <= 1999   # 0..1999 on the meta-100 field
RCV_MSG  110,1                        # type/subtype only
```

The operator defaults to equality; the comparison operators available depend on the type and are those listed in Appendix D (numeric `=`, `!=`, `<`, `<=`, `>`, `>=`; the text and coordinate operators for `Char`/`CoOrd`). Values may be quoted (`"two words"`) or bare.

**SND_MSG — actions.** The form is `SND_MSG mtype,subtype [TypeName value...]`, publishing the given message when the transition fires. A `*` prefix makes it a **pass-through**: the original received message's data is forwarded under the new mtype and subtype rather than building a fresh payload:

```
SND_MSG  101,1 Char "moving"          # publish a new message
SND_MSG  *300,10                      # re-send the trigger's data as 300,10
```

**Directives (before the first STATE).**

| **Directive** | **Effect** |
|---|---|
| `INITIAL_STATE <name>` | The starting state (a name or a tuple). Defaults to the first `STATE` if omitted. |
| `SUBSCRIPTIONS all` | Register one subscription per distinct trigger `(mtype, subtype)` once, at startup (the default). The FSM receives every message on those pairs and checks the current state in-process. |
| `SUBSCRIPTIONS per-state` | Subscribe only to the current state's triggers, content-filtered, and re-synchronise on each transition. Use only when a trigger is high-rate and router-side filtering is worth the churn. |

`SUBSCRIPTIONS` may also be set at launch with `--subscriptions all|per-state`; a directive in the file overrides the flag. A running FSM answers `Force` (101), `Restart` (102, reload the file) and `Status` (103 → `StateInfo` 104) on mtype 5.

## E.6 Display files — project.conf, parser.conf, umm_names.conf

These files affect only how tools (chiefly the parser, §8.8) name and colour what they show; they never change routing or delivery. Everything in them layers on top of the built-in names and meta words, so a project file lists only its own additions. An absent or empty file changes nothing; an unparseable line is reported at startup and skipped, never fatal.

`project.conf` is the consolidated form and the one to prefer. It has three sections, all optional:

```
[names]
# mtype           name
1004      Barcode
# mtype subtype   name
1004 102  ScanSuccess

[meta]
# TypeName meta   label   (TypeName is a name like Int/Float/Char, or a numeric id)
Int 100   sort-code
# A cross-type semantic word reuses one number across encodings (reserved band 50-99):
Int,Float,Char  50  temperature

[colors]
# most-specific selector wins
mtype 1004 102   bright_green     # a specific (mtype, subtype)
mtype 1005       magenta          # a whole mtype
channel 3        dim grey         # a channel
header           bold cyan        # the banner / column header
```

`[names]` maps an mtype, or an `mtype subtype` pair, to a display name. `[meta]` gives a readable label to an application meta word so the parser shows `Int[sort-code]` rather than `Int[100]`; listing several types against one number in the reserved band 50–99 defines a cross-type semantic word that an agent can match whatever encoding it arrives in. `[colors]` holds the parser's colour rules; selectors are tried most-specific first — a specific `mtype M S`, then a whole `mtype M`, then a `channel C`, then a `subtype S`, then the category keywords (`control`, `confirm`, `debug`, `meta`, `header`, `default`) — and a `--project` file overrides the built-ins and the root `project.conf` at each tier. Colour tokens are the eight base colours plus `grey`/`bright_*`, with attributes `bold`/`dim`/`underline`/`reverse` combinable as in `bold green`, or `none`.

The installation-wide `project.conf` at the project root is loaded automatically; per-project files are added with `--project FILE`, last loaded winning. Two legacy files remain for compatibility: `parser.conf` is a colours-only file (its `[colors]` section is identical to the above), and `umm_names.conf` is a names-only file — either a bare list of name lines or a file whose `[names]` section alone is read — loaded automatically from the working directory when present.

## E.7 feed.conf — the feed agent

`feed.conf` carries only connection-level defaults for the feed agent (§8.9); the feed sources are added at runtime, not listed here. It has a single `[settings]` section:

| **Key** | **Meaning** |
|---|---|
| `poll_interval` | Default seconds between polls when an `AddFeed` gives no explicit interval (default 300). |
| `dedupe_window` | Seconds a seen item id is remembered to suppress duplicates (default 86400, one day). |
| `user_agent` | HTTP User-Agent sent with each request. |

## E.8 init.conf — the startup script

`init.conf` is a startup message script played once after the stack is up. It is run by the send tool (`python3 -m umm.tools.send --file init.conf`), conventionally as the last, `O`-flagged, line of `supervisor.conf`. Its format is the same as interactive send: one message or directive per line.

```
wait 2.0                                            # pause this many seconds
14,201 Char "bbc-world" Char "https://feeds.bbci.co.uk/news/world/rss.xml"
14,201 Char "hacker-news" Char "https://news.ycombinator.com/rss" Int 120
```

A message line is `mtype,subtype [TypeName value ...]`, with the same case-insensitive type names used everywhere (`Int`, `Bool`, `Char`, `Float`, `UInt`, `UTime`, and any registered application type). A `wait <seconds>` line pauses before the next line, which is how the script gives services time to attach before the first message is sent. The example above is the usual way to seed the feed agent's sources (`AddFeed`, mtype 14 subtype 201); the same mechanism can enable debug on an agent, register database subscriptions, or ask the supervisor to start an application agent.

# Appendix F — Message Catalogue

This appendix lists the exact payload of every system, control, and supplied-service message: its mtype and subtype, the direction it travels, and the typed fields (TLVs) it carries, in order. It complements Appendix C, which gives the generic envelope — the fixed header and the byte layout of a single TLV — whereas this catalogue gives the per-message *payload contract*. Where a message is also shown inline in a chapter, this appendix is the authoritative copy.

## F.1 Reading the Tables

A message is identified by its mtype and subtype; its payload is a sequence of TLVs in the message's TData. Each message below is given an identity line — name, mtype, subtype, the channel it normally travels on, and direction (C→R client-to-router, R→C router-to-client, R→* router broadcast, C→* client broadcast) — followed by a table with one row per payload TLV:

The columns are the TLV's position in the payload, its type (with the numeric type id from Appendix C), its meta word and match operator where those apply, and the field's meaning. Meta and match are "—" on everything except a subscription's criteria, which is the one place they carry information. A field marked optional is omitted from the payload when not needed, rather than sent empty.

Three worked examples set the pattern. First, **ATTACH** — how an agent joins the bus:

**ATTACH** · mtype 1 (UMM) · subtype 1 · channel 2 (CONFIRM) · C→R · header carries the attach flags

| **#** | **TLV (id)** | **Meta** | **Match** | **Meaning** |
|---|---|---|---|---|
| 1 | AttId (12) | — | — | requested attach id; 0.0 lets the router assign one |
| 2 | LogId (15) | — | — | process-name / login / password, null-separated |
| 3 | Int (2) | — | — | primary mtype (optional; omitted when 0) |

Second, **REGISTER** — how an agent expresses interest. This is the one message whose payload uses the meta and match columns, because its criteria are content-match TLVs:

**REGISTER** · mtype 1 (UMM) · subtype 4 · channel = the subscription's channel (0 = ALL) · C→R · header carries reg_id

| **#** | **TLV (id)** | **Meta** | **Match** | **Meaning** |
|---|---|---|---|---|
| 1 | SubSpec (19) | — | — | subscription spec, wrapping the rows below |
| 1.1 | int, int | — | — | target mtype, then subtype |
| 1.2… | any type, e.g. Float (6) | meta word | operator, e.g. ≥ | one content-match criterion per TLV (zero or more) |

Third, **TimerRequest** — a service request whose payload is ordinary typed fields:

**TimerRequest** · mtype 2 (TIMER) · subtype 101 · channel 1 (APP) · C→R

| **#** | **TLV (id)** | **Meta** | **Match** | **Meaning** |
|---|---|---|---|---|
| 1 | UTime (9) | — | — | start: absolute time, or relative seconds |
| 2 | UTime (9) | — | — | repeat interval in seconds (optional; omit for one-shot) |
| 3 | Int (2) | — | — | repeat count; 0 = forever (optional; omit for one-shot) |
| 4 | Msg (11) | — | — | the message to publish when the timer fires |

## F.2 System and Control Messages

All system and control messages share mtype 1 (UMM). They divide into the attach/registration protocol, the lifecycle notifications the router broadcasts, the agent-control queries, and the router's own information and error messages. The header's attach-id and reg-id fields identify the agent and subscription, so several of these messages carry no payload at all.

**INIT** · subtype 0 · R→C — sent once when the connection opens, before attach; no payload.

**ATTACH** · subtype 1 · C→R — see §F.1.

**ATTACH_CONFIRM** · subtype 2 · R→C · header carries the confirm flag

| **#** | **TLV (id)** | **Meta** | **Match** | **Meaning** |
|---|---|---|---|---|
| 1 | AttId (12) | — | — | the attach id the router has assigned |
| 2 | Int (2) | — | — | confirm flag (also mirrored in the header flags) |

**DETACH** · subtype 3 · C→R — leave the bus; identified by the header attach id; no payload.

**REGISTER** · subtype 4 · C→R — see §F.1.

**UNREGISTER** · subtype 5 · C→R — cancel a subscription; the header reg-id identifies it; no payload.

**AGENT_ATTACHED / AGENT_DETACHED / AGENT_REATTACHED** · subtypes 7 / 8 / 9 · channel 1 · R→* — the router broadcasts one of these whenever the bus membership changes. All three carry the same payload:

| **#** | **TLV (id)** | **Meta** | **Match** | **Meaning** |
|---|---|---|---|---|
| 1 | AttId (12) | — | — | the affected agent's attach id |
| 2 | Int (2) | — | — | that agent's primary mtype (0 if unknown) |
| 3 | LogId (15) | — | — | that agent's process name (when known) |

The agent-control queries all follow the same shape — a request that usually needs no payload, and a response carrying a JSON document in a Char TLV — so they are grouped here rather than tabled individually:

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 51 | CapabilityQuery | C→* | Int (2) target mtype (optional; omitted = broadcast to all) |
| 52 | CapabilityResponse | *→C | Int (2) mtype · Char (8) JSON capability document |
| 53 | VersionRequest | C→R | — |
| 54 | VersionResponse | R→C | Int (2) mtype · Char (8) JSON version document |
| 55 | StatusRequest | C→R | — |
| 56 | StatusResponse | R→C | Char (8) JSON subscription table |
| 57 | MatchQuery | C→R | a hypothetical message; router replies with who would receive it |
| 58 | MatchResult | R→C | Char (8) JSON list of matching subscriptions |
| 110 | ListAgents | C→R | — |
| 111 | ListAgentsResponse | R→C | Char (8) JSON list of attached agents |
| 112 | ListTypes | C→R | — |
| 113 | ListTypesResponse | R→C | Char (8) JSON type list with operators |
| 114 | ListSubs | C→R | Int (2) attach id — optional: only that agent's subscriptions |
| 115 | ListSubsResponse | R→C | JSON (18): `router_id`, and `subscriptions`, each with `reg_id`, `attach_id`, `agent_name`, `agent_mtype`, `channel`, `mtype`, `subtype`, `match_hex` (the criteria bytes as hex). A filtered reply also carries the `attach_id` it answers; a C-router reply too large for one message is cut short and marked `truncated: true`. |

Shutdown and the router's own messages to a client:

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 6 | Shutdown | C→R | logged by the router but not acted on — use SystemShutdown (59) |
| 59 | SystemShutdown | C→R | Int (2) delay seconds · Char (8) message (optional) |
| 100 | SysError | R→C | Char (8) error message to one client |
| 101 | SysInfo | R→C | Char (8) information message to one client (reserved; not currently sent) |
| 102 | SysWarn | R→* | Char (8) broadcast warning (reserved; not currently sent) |
| 12 | SetLogLevel | C→R | Int (2) level 0–3: the router's log level and the threshold for its debug output, (UMM, 1) on the DEBUG channel (Python router) |
| 103 | SysDenied | R→C | Char (8) request denied (e.g. not a trusted agent) |

## F.3 Supplied-Service Messages

Each supplied service owns an mtype (the project-scoped value when an instance runs in a project — §8.2). The tables below give the messages sent *to* each service and the messages it sends *back* or publishes. The payload column lists the TLVs in order; a name in brackets after a Char or Int is the field's meaning.

### Timer — mtype 2

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | TimerRequest | C→T | UTime [start] · UTime [interval] · Int [count] · Msg [message to fire] |
| 102 | TimerCancel | C→T | Int [reference number] |
| 103 | TimerConfirmed | T→C | Int [reference] · MsgRef [correlates to the request] |
| 104 | TimerError | T→C | Char [reason] · MsgRef [correlates to the request] |

When a timer fires it publishes the message that was given in field 4 of the request; a fire notification (Int reference, Int fire-count) accompanies repeating timers.

### Type Directory — mtype 10

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | GetNextId | C→D | — |
| 102 | NextId | D→C | Int [next free type id] |
| 103 | RegisterType | C→D | type definition (name, base, operators) |
| 104 | TypeRegistered | D→C | Int [assigned id] |
| 105 | QueryByName | C→D | Char [type name] |
| 106 | QueryByBase | C→D | Char [base type name] |
| 107 | QueryResult | D→C | Char [JSON result] |
| 108 | GetAllTypes | C→D | — |
| 109 | AllTypes | D→C | Char [JSON array of types] |
| 110 | TypeAdded | D→* | published when a new type is registered |

### FSM — mtype 5

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | Force | C→F | Int [state index to force] |
| 102 | Restart | C→F | reload the .fsm file; optional new start state |
| 103 | Status | C→F | — |
| 104 | StateInfo | F→C | Int [state index] · Char [state name] (reply to Status) |

### Database — mtype 8

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | RecordSaved | D→* | Char [table] · Int [source mtype] · Int [source subtype] (only with --notify) |
| 102 | RecordError | D→* | Char [table] · Char [error] (always published on failure) |
| 103 | SetNotify | C→D | Bool [enable or disable RecordSaved] |

### Supervisor — mtype 12

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | StartAgent | C→S | Char [command] · Int [policy flags] (optional) |
| 102 | StopAgent | C→S | Char [agent name] |
| 103 | RestartAgent | C→S | Char [agent name] |
| 104 | AgentStatus | C→S | — |
| 105 | AgentStatusResponse | S→C | Char [JSON agent list] |

The supervisor also publishes lifecycle events as the agents it manages start, stop, and fail.

### Feed — mtype 14 (control), mtype 15 (items)

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 201 | AddFeed | C→F | Char [name] · Char [URL] · UInt [poll interval] (optional) |
| 202 | RemoveFeed | C→F | Char [name] |
| 203 | PollNow | C→F | Char [name] |
| 204 | ListFeeds | C→F | — (replies with one FeedStatus per feed) |
| 101 | FeedAdded | F→* | a feed source was registered |
| 102 | FeedRemoved | F→* | a feed source was removed |
| 103 | FeedError | F→* | Char [source] · Char [error] |
| 104 | FeedStatus | F→* | Char [JSON status] |

New items are published on mtype 15, one message per RSS or Atom item.


### Bridge — mtype 11 on router A, 111 on router B (defaults)

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | ForwardRequest | C→B | Int [mtype] · Int [subtype] (0 = any) |
| 102 | ForwardAck | B→C | Int [far router id; 0 if not connected] |
| 103 | Status | C→B | — |
| 104 | StatusReply | B→C | Char [JSON status] |
| 105 | Heartbeat | B→B | Int [sequence] — on channel 5; the bridge's own liveness probe |
| 106 | RouterSeen | B→* | Int [site] · Int [node] · Char [side, "A" or "B"] |
| 107 | RouterGone | B→* | Int [site] · Int [node] |
| 108 | ForwardCancel | C→B | Int [mtype] · Int [subtype] |

**Forwarded copies** (remote subscriptions and ForwardRequests) keep the original mtype and subtype, travel on channel 7 (or as given in §8.10), and carry `RouterId (17) [source router site.node]` followed by the original payload TLVs.

**Remote subscription** — a normal `Register` whose criteria begin with `RouterId (17) [site.node; 0.0 = the router across the bridge]`, followed by any ordinary criteria; made on channel 7.


### umm_ms — mtype 16 (default)

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | Line | M→* | Int [request id; 0 unless run by umm_cmd] · Int [sequence, from 1] · Char [text] |
| 102 | End | M→* | Int [request id] · Int [lines sent] |

### umm_cmd — mtype 17 (default)

| **Subtype** | **Name** | **Dir** | **Payload** |
|---|---|---|---|
| 101 | Run | C→X | Int [request id] · Char [command line] · Int [timeout seconds, optional; 0 = none] |
| 102 | Started | X→* | Int [request id] · MsgRef [the Run] · Int [process id] |
| 103 | Exit | X→* | Int [request id] · MsgRef [the Run] · Int [exit code; negative = ended by a signal] · Char [last 2 KB of stderr] |
| 104 | Error | X→* | Int [request id] · MsgRef [the Run] · Char [reason] |
| 105 | Kill | C→X | Int [request id] — must come from the agent that sent the Run |
