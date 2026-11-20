# Universal Message Manager (UMM)

## Volume 3 — Building UMM Agents

Philip Braham · © 2026 Philip Braham. All rights reserved.

> **UMM documentation:** [Startup Guide](UMM_Startup_Guide.md) · [Volume 1 — Introduction](UMM_Vol1_Introduction.md) · [Volume 2 — Reference](UMM_Vol2_Reference.md) · [Volume 3 — Developer Guide](UMM_Vol3_Developer_Guide.md) · [Teaching Projects](UMM_Teaching_Projects.md)

---

# 1 Writing a Python Agent

This volume is the developer’s guide: how to build the agents that a UMM system is made of. It assumes the concepts of Volume 1 and refers to Volume 2 for the precise behaviour of the wire format, types, channels, matching, and services. The code examples in Chapter 1 connect to a running router; start the base system first with `./runumm start` (Volume 1, §3.2) if it is not already up. We begin with the most common task — writing an agent in Python.

## 1.1 The Shape of an Agent

Every agent follows the same four steps: construct an `UMMAgent`, connect it to the router, register callbacks for the messages it cares about, and run. Here is a complete agent that watches tank levels and prints them:

```python
from umm.agent import UMMAgent
from umm.core.tlv import decode_all
from umm.core.registry import registry

agent = UMMAgent(host='localhost', port=5300, process_name='LevelWatch')
agent.connect()

def on_level(msg):
    tank = level = None
    for tlv in decode_all(msg.tdata.value):
        h = registry.get_by_id(tlv.type_id)
        if tlv.type_id == 2:   tank  = h.unpack(tlv.value)   # Int
        elif tlv.type_id == 6: level = h.unpack(tlv.value)   # Float
    print(f'tank {tank}: {level:.1f}%')

agent.register(mtype=5000, subtype=102, callback=on_level)
agent.run()   # blocks, dispatching callbacks until interrupted
```

That is a fully-functioning UMM agent. It never refers to the tank simulator or to any other agent; it asks the router for `(5000, 102)` messages and reacts to them.

## 1.2 Connecting

The constructor takes the router host and port, a process name (used in logs and lifecycle messages), and several optional arguments — notably `reconnect=True` to have the agent automatically re-attach if the connection drops, and `agent_mtype` to declare the mtype the agent owns. `connect()` performs the attach handshake (Volume 2, §1.1) and returns once the router has confirmed. When started under `runumm`, the router host and port are supplied automatically.

## 1.3 Receiving Messages

A callback receives the whole message. Its payload is in `msg.tdata.value`; decode it with `decode_all()` and read each field through its type handler, as above. Convenience accessors exist for the common case — a `find(type_id)` on a decoded buffer returns the first TLV of a given type — but decoding the list and dispatching on `type_id` is the most explicit form and the one to reach for when a message carries several fields.

## 1.4 Sending Messages

To publish, build a list of TLVs and call `send()`:

```python
from umm.core.tlv import TLV
from umm.core.registry import registry

int_t  = registry.get_by_id(2)   # Int
bool_t = registry.get_by_id(7)   # Bool

agent.send(mtype=5001, subtype=101, tlvs=[
    TLV(type_id=2, value=int_t.pack(0)),     # tank number
    TLV(type_id=7, value=bool_t.pack(True)), # pump on
])
```

By default `send()` publishes on the application channel; pass `channel=` to use another, and `flags=` to request a confirmation (Volume 2, §7.4). It is safe to call `send()` from inside a callback — the agent serialises bus access internally — so the common pattern of “receive a request, publish a reply” needs no special care.

## 1.5 Three Gotchas Worth Knowing

**Replying from a callback.** Publishing from within a callback is fully supported; an agent that answers requests does exactly this. You may also register *new* subscriptions from inside a callback — useful for agents that discover what to listen for at runtime — without blocking the dispatch loop.

**Keep callbacks quick.** A plain callback runs on the agent's event-loop thread, and the agent reads nothing from the router until it returns. The router queues messages for a slow agent, but only so far: after 10 000 waiting messages, or 30 seconds without reading, it disconnects the agent (Volume 2, §5.4) — unless the agent attached with the `MONITOR` flag, in which case the oldest messages are dropped instead. Do slow work — a database write, a network call, `time.sleep` — in an `async def` callback or hand it to a thread. Messages are also limited to 1 MiB of payload; `send()` raises `ValueError` for anything larger.

**Shutting down cleanly.** Call `disconnect()` to detach from the router so it can release your subscriptions and tell other agents you have left (Volume 2, §1.2). `run()` handles keyboard interruption gracefully and disconnects for you; an agent that manages its own loop should disconnect in a `finally` block.

## 1.6 Standard Command-Line Options

`umm/cli.py` gives an agent the standard options — `--router HOST[:PORT]` (default `UMM_ROUTER`, else localhost), `--port`, `--name`, `--type` (the agent's own mtype, which `runumm` passes for `type =` in `umm.conf`), `--permanent`, `--debug` and `--version` — long-only and not abbreviable. Every supplied agent uses it (Volume 2, §8.13):

```python
from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent

p = standard_parser('My sensor', default_type=1234, default_name='MySensor')
p.add_argument('--interval', type=float, default=1.0)
args = parse_standard(p)          # adds args.host, fills in args.port
agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                 agent_mtype=args.type)
apply_permanent(agent, args)       # honour --permanent
```

Use `args.type` wherever the agent would use its fixed mtype, so it can be moved like any other service. `umm/tools/ms.py` is a complete small example.

# 2 Capabilities: Self-Describing Agents

An agent can publish a **capability** — a structured description of the messages it sends and receives. Other agents and tools can then query it at runtime (Volume 2, §7.3) and discover how to talk to it without external documentation.

## 2.1 Describing the Messages

A capability is built from `SubtypeSpec` entries, each describing one subtype and the `TLVSpec` fields it carries. For the pump agent:

```python
from umm.capability import make_capability, SubtypeSpec, TLVSpec

PUMP_CAPABILITY = make_capability(
    what='Pump', mtype=5001,
    description='Controls a tank fill pump.',
    subtypes=[
        SubtypeSpec(subtype=101, name='PumpCommand',
            description='Start or stop the pump.',
            input_tlvs=[
                TLVSpec(type_id=2, name='Int',  description='tank number'),
                TLVSpec(type_id=7, name='Bool', description='true=on, false=off'),
            ]),
        SubtypeSpec(subtype=102, name='PumpEcho',
            description='Current pump state.',
            output_tlvs=[
                TLVSpec(type_id=2, name='Int',  description='tank number'),
                TLVSpec(type_id=7, name='Bool', description='current state'),
            ]),
    ])
```

By convention an agent’s own messages use subtypes from 100 upward; each SubtypeSpec records whether the subtype is input or output and may name the response_subtype it elicits. The reserved control subtypes 1–4 — GetCapability, GetVersion, SetDebug, Shutdown — are handled separately (Volume 2, §7.3) and need not be listed.

## 2.2 Answering Capability Queries

Mixing `CapabilityMixin` into an agent class makes it answer capability queries automatically — it listens for the query and publishes the capability on the META channel:

```python
from umm.agent import UMMAgent
from umm.capability import CapabilityMixin

class PumpAgent(CapabilityMixin, UMMAgent):
    CAPABILITY = PUMP_CAPABILITY
    # ... register callbacks, send echoes ...
```

Now any tool — the console’s Capability tab, or another agent — can ask the pump what it does and receive a machine-readable answer. A capability is the contract an agent offers the rest of the system; publishing it keeps that contract live and inspectable rather than buried in a document.

# 3 Defining Custom Types

The built-in types (Volume 2, §4) cover most needs, but an application can define its own — a domain value with its own encoding and, if useful, its own comparison operators. A custom type is a subclass of the base type that supplies four methods and a few class attributes.

```python
import struct
from umm.types._base import BaseUMMType, MatchOp
from umm.core.registry import registry

class ConveyorSpeedType(BaseUMMType):
    TYPE_ID     = 50                       # an unused type id
    DESCRIPTION = 'Conveyor speed in m/s'
    MATCH_OPS   = {'=': MatchOp.EQ, '!=': MatchOp.NE,
                   '>': MatchOp.GT, '<': MatchOp.LT,
                   '>=': MatchOp.GE, '<=': MatchOp.LE}

    def pack(self, value):   return struct.pack('!f', float(value))
    def unpack(self, data):  return struct.unpack('!f', data)[0]
    def to_text(self, value):  return f'{value:.2f} m/s'
    def from_text(self, text): return float(text.split()[0])

registry.register_class(ConveyorSpeedType)
```

Once registered, the new type behaves on the bus exactly like a built-in one: `pack` and `unpack` define its wire encoding, `to_text` lets the parser and console display it by name, and `MATCH_OPS` gives the operators a subscription may use against it. Registering the type with the type-directory service as well lets agents on other hosts discover it at runtime.

Equality and ordered comparison are handled in the router core. A type that needs genuinely specialised matching — geometric containment, fuzzy text — is better served by a match plugin (Volume 2, §6.3; §9 of this volume shows how to write one), which the string and coordinate types use.

# 4 Writing Match Criteria

Volume 2, §5 sets out the matching rules; this chapter is the practical side — how to express the criteria you want when you register a subscription. Criteria are TLVs whose match word carries an operator, passed as `match_tlvs` to `register()`.

## 4.1 A Single Condition

To receive only tank 1’s level updates, match the first field (the tank number) for equality:

```python
from umm.core.tlv import TLV
from umm.types._base import MatchOp
int_t = registry.get_by_id(2)

agent.register(mtype=5000, subtype=102, callback=on_level,
    match_tlvs=[ TLV(type_id=2, value=int_t.pack(1), match=MatchOp.EQ) ])
```

## 4.2 A Range in One Subscription

To express a range, give two conditions that share a `meta` key (Volume 2, §5.3). This subscription matches a sort code between 0 and 1999, wherever the field sits in the message:

```
META_SORTCODE = 100
agent.register(mtype=1004, subtype=102, callback=on_bin1,
    match_tlvs=[
        TLV(type_id=2, value=int_t.pack(0),    match=MatchOp.GE, meta=META_SORTCODE),
        TLV(type_id=2, value=int_t.pack(1999), match=MatchOp.LE, meta=META_SORTCODE),
    ])
```

Both conditions are tested against the one message field carrying that (type, meta) key, and both must hold — a true range. The publisher tags the field by setting the same meta when it builds the message. To make a meta word display as a name in the parser rather than a number, list it in a project file’s [meta] section (Volume 1, Appendix F). The same meta number can be reused across types for a cross-type concept (temperature as Int, Float or Char); since the conditions within one subscription are ANDed, an agent that accepts any encoding registers one subscription per type and the router delivers on whichever matches.

## 4.3 AND, OR, and a Caveat

All criteria in a single `register()` call are combined with **AND**. An **OR** is two `register()` calls. There is one rule to respect: **keep a range within a single registration**. Because the same message can match more than one of an agent’s subscriptions, splitting `>= lo` into one subscription and `<= hi` into another would let each half match on its own and admit values outside the range. State a range as two conditions in one call, as above.

## 4.4 Text and Coordinate Criteria

Text and coordinate types accept the richer operators of Volume 2, §5.4. A case-insensitive wildcard on a string field, or a “within this circle” test on a coordinate, is written the same way — a TLV of the right type with the operator in its match word — and is evaluated by the corresponding plugin.

# 5 Standard Mixins

Most agents need the same housekeeping, and UMM provides it as mixins you add to an agent class rather than reimplement. Each handles one cross-cutting concern by listening for the relevant system messages (Volume 2, §7).

| **Mixin** | **Gives the agent** |
|---|---|
| `CapabilityMixin` | Answers capability queries with the agent’s declared capability (Chapter 2). |
| `VersionMixin` | Reports a version string on request. |
| `DebugMixin` | Structured debug output, switchable at runtime via SetDebug, published on the DEBUG channel. |
| `ShutdownMixin` | Responds to a Shutdown request by detaching and exiting cleanly. |
| `HeartbeatMixin` | Answers the supervisor’s liveness pings (Chapter 7). |
| `ResequenceMixin` | Helps reorder messages where ordering must be reconstructed. |

*Table 5.1 — The standard agent mixins.*

They compose by multiple inheritance; a production agent typically takes several:

```python
class MyAgent(HeartbeatMixin, ShutdownMixin, DebugMixin,
              VersionMixin, CapabilityMixin, UMMAgent):
    CAPABILITY = MY_CAPABILITY
    VERSION    = '1.0'
    # ... the agent's own logic ...
```

With that one declaration the agent answers capability and version queries, supports runtime debug, responds to the supervisor, and shuts down cleanly — leaving its own code to deal only with its actual job.

# 6 Writing Finite State Machines

Many control agents are naturally expressed as a state machine: in a given state, certain messages cause an action and a transition to another state. UMM lets you write such an agent as a plain-text `.fsm` file rather than code, run by the FSM module. The controller in the tank demo is one of these.

## 6.1 The .fsm Language

A file is a list of `STATE` blocks. Within a state, each `NEXT_STATE` block gives a transition: the `RCV_MSG` lines are the messages that trigger it (with optional content criteria), and the `SND_MSG` lines are the messages to publish when it fires. The tank controller in full:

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

The `RCV_MSG` criteria are ordinary content matches: `Float <= 20` is a positional comparison on the message’s first field. To match a field by key instead of position, add a `meta=` qualifier — `Int meta=100 >= 0` — exactly as a subscription would (Chapter 4).

## 6.2 Multi-Dimensional States

A real controller often tracks several things at once — a sequence position *and* a safety condition, say. Rather than multiply out every combination by hand, an FSM state can be a **tuple** of independent dimensions, and a transition can depend on, or change, just one of them. The sorting demo’s controller uses this: a `(sequence, safety, bins)` state lets an emergency stop force the safety dimension to `EStopped` from any sequence position, without enumerating them all. This keeps a safety matrix readable and correct.

## 6.3 Concurrent and Generated FSMs

One `.fsm` can run as several independent machines — one per tank, each filtered to its own tank number — so a single controller definition serves many identical units. Where the machines differ only by a number, the demo generates them from a template: `gen_tank_fsm.py` expands `tankLevel.fsm.template` into a concrete `.fsm` per tank. Run an FSM as an agent like any other:

```
# normally started as part of the tank group (runumm start tank);
# standalone, an FSM is just an agent:
$ python3 -m umm.modules.fsm --config examples/tankLevel/tankLevel.fsm
```

# 7 Cooperating with Supervision

In a production system the supervisor starts agents, watches them, and restarts them if they fail (Volume 2, §7.5). An agent does not manage this itself, but it must be a well-behaved citizen so the supervisor can do its job.

## 7.1 Answering Heartbeats

The supervisor periodically sends a `Ping` with a sequence number; a healthy agent must echo it back as `Pong`. Adding `HeartbeatMixin` does this automatically. An agent that fails to answer is assumed dead and restarted according to its policy.

## 7.2 Shutting Down Cleanly

On a `Shutdown` request the agent should detach and exit. `ShutdownMixin` handles the message; otherwise disconnect explicitly. A clean detach lets the router release the agent’s subscriptions and publish an `AgentDetached` lifecycle message, so the rest of the system notices at once rather than waiting for a timeout.

## 7.3 Policies and Reconnection

How an agent is supervised — whether it is *essential* (restarted if it ever exits), runs *once* as a one-shot task, and how many restarts are allowed — is declared in the supervisor’s configuration, not in the agent. The agent’s part is to start cleanly, answer heartbeats, and exit on request. For agents that should ride out a brief router outage, constructing the agent with `reconnect=True` makes it re-attach and re-register automatically when the router returns.

# 8 The C Implementation

UMM ships a C implementation of the agent and the router alongside the Python one. It exists for embedded targets and performance-critical components, and it is **wire-compatible** with Python: a C agent and a Python agent on the same router exchange messages with no translation, because both speak the byte format of Volume 2, §3.

## 8.1 Building

The C tree builds with a single `make`, producing the agent library, the router binary, and the example agents:

```console
$ cd umm-c && make
```

## 8.2 A C Agent

The C agent API mirrors the Python one — create, connect, register, send, run:

```
#include "umm_agent.h"
#include "umm_tlv.h"

static void on_command(UMMAgent *agent, const UMMMsg *msg, void *userdata) {
    /* decode msg->tdata with tlv_decode_all() ... */
}

int main(void) {
    UMMAgent *ag = umm_agent_create("Pump", 5001);
    umm_agent_connect_tcp(ag, "localhost", 5300);
    umm_agent_register(ag, 5001, 101, CHAN_APP, on_command, NULL, NULL, 0);
    umm_agent_run(ag);              /* blocks, dispatching callbacks */
    return 0;
}
```

## 8.3 Building and Reading TLVs in C

Payloads are built with the typed encoders, which take the value, the match word, and the meta word, and append a TLV to a buffer at a running offset:

```
uint8_t pay[128]; size_t plen = 0;
tlv_encode_int (pay, sizeof pay, &plen, 0,    MWORD_NONE, META_NONE);  /* tank */
tlv_encode_bool(pay, sizeof pay, &plen, true);                        /* state */
umm_agent_send(ag, 5001, 102, CHAN_APP, 0, pay, plen);
```

The `meta` parameter is what makes keyed matching available in C: pass a non-zero meta to tag a field (as the Python side does), or `META_NONE` for an ordinary positional field. Incoming payloads are read with `tlv_decode_all()`, which fills an array of TLV structures carrying the same type, match, meta, and value.

## 8.4 The C Router and Matching

The C router implements the same dispatch and the same content-matching rules as the Python one, including meta-keyed matching: a condition with `meta == 0` matches positionally, and a condition with a non-zero meta is matched against the message field with the same `(type, meta)` key. Because the rules and the wire format are identical, a system can mix C and Python agents and routers freely.

The two routers also behave the same at the edges. Both apply the basic message checks of Volume 2, §5.6 — the C router takes the same `--checks enforce|warn` option — and both answer `ListSubs`, with the same JSON and the same per-agent filter, so the bridge works with either. RouterId matching, including the `0.0` wildcard, is the same. The C router uses 32 KiB buffers: a message larger than that but within the 1 MiB wire limit is discarded whole and logged, and anything declaring more than 1 MiB closes the connection (Volume 2, §5.5). One difference remains: the C router does not yet have per-client outbound queues (Volume 2, §5.4), so a stalled receiver holds up its dispatch loop.

Both routers answer a capability query for mtype 1 with the same descriptor format; the C router lists the messages it implements, with wording taken from the Python router by `umm-c/gen_capability.py`. Run that script after changing either router's message set — the tests check the two stay identical.

The tests in `tests/` run against both routers; build the C router first (`make -C umm-c`) or its tests are skipped.

# 9 Writing a Match Plugin

The router compares the common scalar types itself — equality and ordered comparison on Int, Float and the rest are built in. Richer or domain-specific matching is delegated instead to a match plugin: a small external process that owns one or more TLV types and answers match questions for them. The string and coordinate matchers that ship with UMM are exactly this (Volume 2, §6.3); a custom type that needs more than =, &lt; and > is best given a plugin of its own.

## 9.1 When to Write a Plugin

Reach for a custom type (Chapter 3) when a value needs a new encoding but only ordinary comparison; reach for a plugin when the comparison itself is special — a case-insensitive or wildcard text match, a “point inside this region” test, a semantic-version ordering in which 2.10 is greater than 2.9. Keeping that logic in a plugin means the router core stays small and the matching algorithm can change — new operators added, a better algorithm swapped in — without touching the router.

## 9.2 The Plugin Protocol

A plugin is an ordinary process that connects to the router’s plugin port — the router’s port plus one, so 5301 for the default 5300. On connecting it registers the type ids it handles. Thereafter the router drives it with a small newline-delimited JSON protocol: it forwards every subscription that contains one of the plugin’s types (sub_add / sub_remove), and for each published message it asks the plugin which of the candidate subscriptions match (match_req → match_resp). The connection, the retries, the JSON, storing subscriptions, and AND-combining a subscription’s conditions are all handled by the base class. You implement only two methods.

## 9.3 Implementing a Plugin

Subclass MatchPluginBase, declare the type ids you own and a name, and supply _decode_sub and _eval. This plugin owns a custom “semantic version” type and orders it correctly (so 2.10 > 2.9, which a plain string or numeric compare would get wrong):

```python
import asyncio
from umm.plugins._base import MatchPluginBase

TLV_SEMVER = 51                 # a custom type id this plugin owns

def _parse(v):                  # b'2.10.3' -> (2, 10, 3)
    return tuple(int(p) for p in v.rstrip(b'\x00').decode().split('.'))

class SemVerMatchPlugin(MatchPluginBase):
    HANDLED_TYPE_IDS = [TLV_SEMVER]
    NAME             = 'SemVerMatch'

    def _decode_sub(self, type_id, match, meta, value):
        # Called once per subscription TLV of our type; the returned
        # object is cached and handed back to _eval. None = ignore.
        return _parse(value)

    def _eval(self, msg_value, match, criteria):
        # Compare one incoming message TLV against one stored criterion.
        # 'match' is the operator the subscriber chose; 'criteria' is
        # whatever _decode_sub returned.
        v = _parse(msg_value)
        if   match == 0: return v == criteria     # =
        elif match == 2: return v >  criteria     # >
        elif match == 3: return v <  criteria     # <
        elif match == 4: return v >= criteria     # >=
        elif match == 5: return v <= criteria     # <=
        return False
```

_decode_sub(type_id, match, meta, value) runs once when a subscription containing your type is registered; it turns the subscription TLV’s raw value into any object you like — a parsed tuple, a compiled regex, a bounding box — which the base class stores and later hands to _eval. _eval(msg_value, match, criteria) runs for each candidate message: decode msg_value, apply the operator carried in match, and return True or False. The operator integers are the indices the subscriber chose from the type’s operator set (Volume 2, §5.4 and Appendix D); a plugin decides which it understands and returns False for the rest. When a subscription carries several conditions on the plugin’s type, the base class evaluates each and ANDs the results. A plugin works at the byte level — it never imports the Python type classes — so it stays independent of how the value is produced.

## 9.4 Running a Plugin

A plugin is started like any tool and pointed at the router; the plugin port defaults to the router port plus one:

```console
$ python3 -m umm.plugins.semver_match --router localhost --port 5300
```

To have it started and monitored automatically, add a line to supervisor.conf alongside the shipped matchers (the {router} and {port} placeholders are filled in by the supervisor):

```
Start "python3 -m umm.plugins.semver_match --router {router} --port {port} --name semver-match"
```

The base class reconnects with exponential backoff if the router restarts, so a plugin may be started in any order relative to the router.

# 10 Receiving Messages from Another Router

A bridge (Volume 2, §8.10) connects two routers. Nothing about an agent changes when it wants messages from the other side: it makes an ordinary subscription, and the bridge — which watches every router's subscriptions — does the rest.

## 10.1 A Remote Subscription

Subscribe on channel 7 (BRIDGE) and put a `RouterId` TLV first in the criteria, naming the router whose messages you want. Any ordinary criteria follow it:

```python
from umm.core.messages import Channel
from umm.types.builtin import RouterIdType, IntType, FloatType
from umm.types._base import MatchOp

def on_remote_reading(msg):
    ...

agent.register(
    mtype      = 100,
    subtype    = 1,
    channel    = Channel.BRIDGE,                        # 7
    callback   = on_remote_reading,
    match_tlvs = [RouterIdType.make_tlv(1, 2),          # from router 1.2
                  FloatType().make_subscription_tlv(80.0, MatchOp.GT)],
)
```

Use `RouterIdType.make_tlv(0, 0)` to mean "whichever router is across the bridge". The bridge mirrors the subscription on the far router within about half a second; unsubscribing, or the agent leaving, removes it again.

## 10.2 What Arrives

A forwarded message keeps its original mtype and subtype and arrives on channel 7. Its payload is the original payload with the source router's `RouterId` in front — which is exactly why your criteria line up:

```python
from umm.core.tlv import decode_all, TLV_ROUTER_ID

def on_remote_reading(msg):
    tlvs = decode_all(msg.tdata.value)
    site, node = RouterIdType().unpack(tlvs[0].value)   # where it came from
    reading = FloatType().unpack(tlvs[1].value)         # the original first field
```

Because the copies travel on channel 7, local agents that subscribe to mtype 100 on the app bus never see them. `msg.origin` names the bridge's attachment on your router, not the far agent; the `RouterId` tag is the record of the source.

## 10.3 ForwardRequest

An agent that would rather ask the bridge directly can send it a `ForwardRequest`:

```python
from umm.types.builtin import IntType

BRIDGE = 11                                   # the bridge's mtype on this router
agent.register(100, 1, on_remote, channel=Channel.BRIDGE)
agent.send(BRIDGE, 101, [IntType().make_tlv(100), IntType().make_tlv(1)])   # ForwardRequest
# ... later
agent.send(BRIDGE, 108, [IntType().make_tlv(100), IntType().make_tlv(1)])   # ForwardCancel
```

The bridge answers with `ForwardAck` (102) carrying the far router's id. Forwarded messages arrive on channel 7 tagged with `RouterId`, as above. The request ends on `ForwardCancel` or when your agent detaches.

## 10.4 Things to Know

- **One hop.** A subscription can reach only the router directly across a bridge. A message that has already been bridged is never forwarded again, which is what keeps rings of routers safe.
- **RouterId first.** Put the `RouterId` first in the criteria; the forwarded copy has it first, and the remaining criteria match positionally behind it.
- **Far app bus.** A channel-7 subscription mirrors the far router's app bus (channel 1). Subscribing on another channel mirrors that channel instead, but the copies then arrive on that channel locally too (Volume 2, §8.10).
- **C and COBOL agents** subscribe the same way: a `RouterId` TLV (type 17, site and node as two 16-bit big-endian values) first in the match bytes, on channel 7.

# Appendix A — The Sorting Demo

The parcel-sorting demo is the advanced worked example, exercising most of this volume: multiple cooperating agents, a multi-dimensional safety FSM, meta-keyed range matching, and a browser visualisation. A conveyor carries parcels past a barcode scanner; a controller reads each parcel’s sort code and routes it to one of four bins or to reject, driving a diverter.

### Agents and message types

| **mtype** | **Name** | **Role** |
|---|---|---|
| 1001 | Control | Start / stop / e-stop / clear controls |
| 1002 | Conveyor | Belt run/stop commands and state |
| 1003 | Photocell | Parcel-detected events along the line |
| 1004 | Barcode | Scan request, ScanSuccess (sort code), ScanFailed, audit record |
| 1005 | Diverter | Route command and activation |
| 1006 | Bin | Bin level / full / cleared |

*Table A.1 — Sorting-demo message types (mtype 1001–1007).*

### Meta-keyed routing

The scanner publishes `ScanSuccess (1004,102)` carrying a single `Int` sort code, tagged with `meta = 100`. The controller routes by matching ranges on that key — each a single registration of two same-key conditions:

```
# one registration per range; both conditions share meta=100
RCV_MSG 1004,102 Int meta=100 >= 0    Int meta=100 <= 1999
RCV_MSG 1004,102 Int meta=100 >= 2000 Int meta=100 <= 3999
RCV_MSG 1004,102 Int meta=100 >= 4000 Int meta=100 <= 5999
RCV_MSG 1004,102 Int meta=100 >= 6000 Int meta=100 <= 7999
RCV_MSG 1004,102 Int meta=100 >= 8000     # no upper bound
RCV_MSG 1004,103                          # scan failed
```

The four ranges feed bins 1 to 4 in turn; a sort code of 8000 or more, and any failed scan, go to reject. Each matched transition sends a `Diverter Route (1005,101)` naming the destination, and the diverter fires. Routing on the sort code’s *key* rather than its position is what lets one condition select the field unambiguously even though the controller subscribes to several overlapping ranges.

### The infeed feeder

Parcels reach the main belt through a separate infeed feeder — a short down-slope conveyor (mtype 1007) packed with parcels that releases them one at a time. It has its own controller, sorting_feeder.fsm, running as a second FSM agent (FeederFSM) alongside the main sorting controller.

An infeed detector at the drop point publishes Photocell InfeedDetected (1003,108) when a parcel lands and InfeedCleared (1003,118) when the main belt carries it on. The feeder FSM meters delivery with these: in Feeding it runs the feeder (CommandFeeder 1007,101 Bool true) until InfeedDetected arrives, then stops it and waits in Holding for InfeedCleared before releasing the next. Start, EStop and Restart (Control 1001,101/102/103) move it in and out of the cycle with the main controller.

The design keeps the line stable when the browser throttles a background tab. Because each new parcel is gated on the detector clearing, and the detector only advances while the visualisation animates, the whole line freezes coherently when the conveyor.html tab is backgrounded and resumes intact — rather than the feeder running open-loop and piling parcels up. In the visualisation the GAP slider tunes how far a parcel travels past the drop point before the next is released (+ wider, − tighter), mirroring a movable infeed conveyor.

### Safety and read-on-the-fly

The controller’s state is multi-dimensional (§6.2): a running/sequence dimension alongside a safety dimension, so an emergency stop or a full bin halts the line from any position. The belt runs continuously and the scanner reads on the fly — if a read is missed, the parcel is routed to reject rather than stopping the line.

### Running it

```console
$ ./runumm start            # base system
$ ./runumm start sorting     # the sorting demo group (agents, scanner, FSM)
# open umm_gui/conveyor.html in a browser for the visualisation
$ ./runumm start parser -- --project examples/sorting/sorting.conf    # to watch the routing on the bus
```

# Appendix B — Skeletons

### Minimal agent

```python
from umm.agent import UMMAgent
from umm.core.tlv import TLV, decode_all
from umm.core.registry import registry

agent = UMMAgent(host='localhost', port=5300, process_name='MyAgent')
agent.connect()

def on_message(msg):
    for tlv in decode_all(msg.tdata.value):
        ...

agent.register(mtype=100, subtype=1, callback=on_message)
try:
    agent.run()
finally:
    agent.disconnect()
```

Production agent with mixins

```python
class MyAgent(HeartbeatMixin, ShutdownMixin, DebugMixin,
              VersionMixin, CapabilityMixin, UMMAgent):
    CAPABILITY = MY_CAPABILITY
    VERSION    = '1.0'
```

FSM controller

```
STATE Idle
    NEXT_STATE Active
        RCV_MSG  100,1 Int = 1
        SND_MSG  101,1 Bool True
STATE Active
    NEXT_STATE Idle
        RCV_MSG  100,1 Int = 0
        SND_MSG  101,1 Bool False
```

# Appendix C — The Chess Demo

The chess demo is the second advanced worked example, and a deliberate contrast to the sorting demo: where sorting shows UMM in its industrial home — a control loop of sensors, actuators and a safety FSM — chess shows the same middleware carrying a turn-based application with a request/response service, several kinds of client, and no control loop at all. Two people play across a pair of browser boards; a machine player or a recorded-game playback can take either side; and one agent — the rules agent — is the single authority on the game.

## Agents and message types

| **mtype** | **Name** | **Role** |
|---|---|---|
| `2000` | ChessGame | The game itself — moves, state, results (channel 1) |
| `2001` | ChessRules | Legal-move query service (channel 11) |
| `2002` | ChessEngine | Machine-player control |
| `2003` | ChessPlayback | Recorded-game playback control |

*Table C.1 — Chess-demo message types (mtype 2000–2003).*

## The single authority

The rules agent owns the board (it wraps the python-chess library). Everything else — a human at a browser board, the engine, the playback — is a proposer: it sends MoveProposed (2000,102) carrying the move in UCI notation, and the rules agent answers the bus with MoveConfirmed (2000,103) — the move in SAN, the resulting position as a FEN string, and the game status — or MoveRejected (2000,104) with a reason. No client ever moves a piece on its own authority; every board animates only from confirmed moves, so any number of observers stay in lockstep. NewGame (2000,105) starts a game, optionally from a supplied FEN position, and GameOver (2000,109) announces the result and its reason — checkmate, stalemate, resignation, an agreed draw, or one of the automatic draw rules.

## The service channel

Lifting a piece on a board queries the legal moves for its square — LegalReq and LegalResp on mtype 2001. A player may lift and replace several pieces before committing to a move, so this user-interface plumbing travels on its own channel (11), keeping channel 1 as exactly the story of the game:

```console
$ ./runumm start parser -- --channel 1
```

shows the moves and nothing else — the same reasoning as the sorting demo’s pulse channel. Each LegalResp also carries the authority’s current FEN, so a board can detect that its position has diverged from the rules agent’s (after the rules agent has been restarted and lost its in-memory games, say) and resynchronise to the authority instead of showing highlights that belong to a different position.

## The machine player

The engine agent is a proposer indistinguishable from a board: it watches confirmed moves and, when the turn is its colour’s, proposes a move of its own. A small minimax engine is bundled so the demo needs no external software; a UCI adapter lets a full-strength engine such as Stockfish take a side instead. Start one engine for a human-versus-machine game, or both for machine-versus-machine.

## Playback

The playback agent replays a recorded game. Record the bus with the parser while a game is played; playback later extracts the game’s story from the recording — the starting position, the confirmed moves with their timestamps, and any resignation or agreed draw — and re-proposes it through the rules agent, waiting for each confirmation before pacing the next. The replay is therefore indistinguishable from live play to every observer, and the rules agent remains the single source of truth. Speed is controllable: a multiplier on the recorded gaps (--speed), a fixed interval per move (--interval), and a cap on long thinking pauses (--max-gap) — all also adjustable at runtime from the board’s Playback panel, which appears when a playback agent attaches and offers play/pause, single-step, restart, and pace. (Contrast the send tool’s --replay, Volume 2 §8.11, which republishes recorded messages verbatim: playback replays at the game level, through the authority.)

## Running it

```console
$ ./runumm start                    # base system
$ ./runumm start chess              # the rules agent
# open http://localhost:8765/chess in a browser — one tab per player
$ ./runumm start chess-engine-black # machine player as black
$ ./runumm start parser -- --channel 1 --record game.json
$ ./runumm start chess-playback -- --file game.json --speed 2
```

The rules and engine agents require the python-chess package (a PyPI package, not a Homebrew formula — install it with pip into the same Python that runs the agents); the playback agent does not.

# Appendix D — The Currency Example

The currency example is the demo that shows UMM does not care what language an agent is written in. The same service — currency arithmetic on mtype 1900 — appears twice, once in COBOL and once in Python, answering the identical wire contract. A single client drives either without changing a line, and the console’s capability panel shows the same service whichever twin is running. It is also the manual’s one worked example of the C implementation of §8 put to real use, because the COBOL agent reaches the bus through that C library.

## Why COBOL, and what “exact” means

Money is not floating point. A binary double cannot hold 0.10 exactly, so a naïve 0.1 + 0.2 lands on 0.30000000000000004, and errors of a fraction of a unit accumulate across a ledger. COBOL was built for money: it works in base-10 fixed point and stores values as packed decimal (COMP-3) — two decimal digits per byte with a trailing sign nibble, the BCD encoding — so 0.10 is exactly 0.10 and every sum is exact to the minor unit. The exactness comes from base-10 fixed point and an explicit rounding rule, not from the nibble encoding itself; BCD is simply how COBOL holds the digits. The service does its arithmetic this way and returns the packed COMP-3 bytes alongside the formatted result, so a caller can inspect the very bytes a mainframe would exchange.

## Amounts on the wire

Amounts travel as integer minor units — pence, cents, yen, fils — never as a fraction and never as a float. The currency’s scale comes from its ISO-4217 code: GBP, USD and EUR carry two minor digits, JPY none, KWD and BHD three. So £69.12 is the integer 6912 with the code GBP, and the service formats it back to 69.12 using the scale the code implies. Holding money as integers is what keeps the wire representation exact regardless of the language on either end.

## Agents and message types

The service answers on mtype 1900 with two request/response pairs. A Calc request (1900,101) carries an operation — add, subtract, or multiply-by-a-scalar — two amounts in minor units, a currency code, and a rounding mode; the response (1900,102) returns the result in minor units, the formatted text, a status, and the packed COMP-3 bytes. An Allocate request (1900,103) carries an amount, a share count, and a currency; the response (1900,104) returns that many minor-unit shares that sum exactly to the original amount — the classic split-a-bill problem, answering 3334, 3333, 3333 for £100.00 three ways, with no penny lost. Multiplication is where the rounding mode earns its place: the result is rounded to the currency’s scale under the mode the request names — half-up, banker’s (half-to-even), or truncate — which is the auditable heart of any money service.

## The COBOL service

The COBOL agent lives under umm-cobol. It does not re-implement the wire format; it reaches the bus through a thin C shim (umm_cbl.c) layered over the C library of §8, so all TLV encoding and the socket live in C while the COBOL sees only decoded native values and does the business logic. The shim hands request fields to COBOL by position and type and lets it build a reply field by field; the COBOL does the fixed-point sums in COMP-3, formats the result with a PICTURE clause, and packs the bytes, with rounding expressed through COBOL’s own ROUNDED MODE clause. Build it with the bundled script:

```console
$ cd umm-cobol && ./build.sh
```

which compiles both the currency service and the simpler decimal service that preceded it — mtype 1800, a single “convert a number to packed BCD” call that is worth reading first. Each COBOL worker honours --router, --port and --name on its command line, so runumm can place it on whatever port the system uses.

## Discovery: the side-car

A capability-aware agent answers the console’s “who is out there?” query (§2) with a JSON descriptor of itself. The COBOL service does request/reply only and does not speak that protocol, so on its own it works yet stays invisible in the capability panel. The remedy is a side-car: a tiny Python agent, currency_announcer.py, that connects and advertises the CurrencyService descriptor on the COBOL agent’s behalf. The side-car does no arithmetic; it only describes. This is the general pattern for any agent written in a language without a capability binding — a shell script, a C tool — and it carries one honest caveat: a side-car will keep advertising a service that has crashed, so “listed” is not the same as “alive.”

## The same service in Python

The Python twin, currency_service.py, answers the same mtype 1900 with the same subtypes and the same reply shape — including byte-identical packed COMP-3, produced in Python from the same integer minor units. Because it is a full UMM agent it advertises its own capability and needs no side-car. The two implementations therefore differ in exactly the way the manual has been building toward — COBOL leans on the C binding and a side-car, Python stands alone — while presenting an identical face to the bus. They share a single capability descriptor (currency_capability.py) so the console shows the same thing whichever is running.

## Running it

Start the base system, then one currency service and a client:

```console
$ ./runumm start                # router and core
$ ./runumm start currency       # the COBOL service and its announcer
$ python3 examples/currency/currency_client.py 127.0.0.1 5300
```

The client sends a spread of calc and allocate requests and prints each result with its packed BCD. To see the language-flexibility point, stop that service and start the Python twin in its place:

```console
$ ./runumm start currency-py    # the Python service (self-advertising)
```

and run the same client again: the results, the formatted strings and the BCD are identical, and the capability panel shows the same CurrencyService. Run one service or the other, never both at once — they answer on the same mtype, so a client would receive two replies to every request.
