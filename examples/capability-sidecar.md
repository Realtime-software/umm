# Capability side-cars - making non-Python services discoverable

## The problem

The GUI's capabilities panel is built by *discovery*, not configuration. The
server broadcasts a capability query `(UMM, 51)` on the META channel, and every
**capability-aware** agent answers `(UMM, 52)` on META with a JSON descriptor of
itself. The panel lists whoever replies.

A minimal agent - the COBOL `DecimalService`, a C tool, a shell script - only
implements the request/reply it needs (subscribe to its request subtype, publish
its response). It never listens on the META channel and has no descriptor, so it
stays silent during discovery and never appears, even while it is happily serving
requests. Naming the mtype in `umm_names.conf` makes its *messages* readable, but
it does **not** make the *service* discoverable; only answering the capability
query does that.

## The pattern

Run a **side-car**: a tiny Python UMM agent whose only job is to answer capability
queries on the real service's behalf. The service does the work; the side-car
describes it to the bus. Because the side-car is a normal Python agent, it gets
the capability protocol for free from `umm.capability`.

```
  client --(1000,1)-->  COBOL DecimalService  --(1000,2)--> client     (the work)
                                  ^
  GUI --(UMM,51 query)-->  Python side-car  --(UMM,52 descriptor)--> GUI (discovery)
```

The side-car does not handle mtype 1000 traffic and adds no load to the request
path - it wakes only when someone asks "who serves mtype 1000?".

## Writing one

Three steps; see `examples/decimal/decimal_announcer.py` for a complete, runnable
example you can copy.

1. **Describe the service** with `make_capability(...)`. Give it a `what` (the
   canonical name shown in the GUI), the `mtype` it serves, and one `SubtypeSpec`
   per subtype, each listing its TLV fields with `TLVSpec`. Read the TLV type ids
   from the live types (`FloatType().TYPE_ID`, etc.) so the descriptor can't drift
   from the wire format. Do **not** list `GetCapability` / `GetVersion` /
   `SetDebug` / `Shutdown` - those reserved subtypes are injected into every
   response automatically.

2. **Connect a plain `UMMAgent`** and, *after* `connect()` succeeds, call
   `register_capability_handler(agent, cap)`. That one call wires up the targeted
   and broadcast query handlers; responses go out on the META channel for you.

3. **Keep it alive** with `agent.run()` (blocks until the router closes or Ctrl-C).

That is the whole recipe. The reusable core is a few lines:

```python
from umm.agent import UMMAgent
from umm.capability import make_capability, register_capability_handler, SubtypeSpec, TLVSpec

cap = make_capability(what="MyService", mtype=<N>, description="...", subtypes=[...])

agent = UMMAgent(host=host, port=port, process_name="MyService-announcer", agent_mtype=cap.mtype)
agent.connect()
register_capability_handler(agent, cap)
agent.run()
```

## Verifying

With a router and the side-car running:

```bash
python3 -m umm.capability --mtype <N> --router localhost --port <PORT>   # targeted
python3 -m umm.capability --discover --router localhost --port <PORT>    # list all
```

The first prints your descriptor as JSON; the second lists your service among the
discovered agents - the same query the GUI issues.

## Operational notes

- **The side-car must be running for the service to appear.** Start it alongside
  the service. `umm_ctl` can manage it exactly like any other agent, so add it to
  the project config next to the service it describes.
- **It only advertises; it does not verify.** The side-car will happily describe a
  service that has crashed. If you want "listed => actually alive", have the side-car
  and the service share a lifecycle (managed as a pair by the supervisor), or move
  the capability handling into the service itself - for the COBOL binding that
  means teaching the C shim to answer `(UMM, 51)` on META, which is the heavier
  "first-class agent" route.
- **One side-car per service instance.** The descriptor carries an `instance`
  name; if you run several DecimalService instances, give each announcer a distinct
  `instance` so the GUI can tell them apart.
