//! The tank demo's pump agent, written in Rust. It is a drop-in replacement
//! for pump.py and pump.rb: same mtype, same messages, so the tank FSM and the
//! tank agent cannot tell which one is running.
//!
//!   mtype 5001 (Pump)
//!   receives 101 PumpCommand  Int(tank, meta=index), Bool(on)
//!   receives 103 PumpStatus   [Int(tank)]: answered with a PumpEcho for that
//!                             tank, or for every tank when none is given
//!   sends    102 PumpEcho     Int(tank, meta=index), Bool(running, meta=running)
//!
//! Build:  cargo build --release --examples      (in umm-rust)
//! Run it instead of the Python pump with:  runumm start pump-rust
//! (see [agent.pump-rust] in umm.conf), or by hand:
//!   umm-rust/target/release/examples/pump --port 5300

use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};
use umm::{Agent, Bus, Field, Options, CH_APP};

const MT_PUMP: i32 = 5001;
const REC_CMD: i32 = 101;
const SND_ECHO: i32 = 102;
const REC_STATUS: i32 = 103;

const INT_META_INDEX: u32 = 4; // umm/core/meta.py
const BOOL_META_RUNNING: u32 = 4;

fn echo(bus: &Bus, tank: i32, on: bool) {
    let fields = [Field::int(tank).meta(INT_META_INDEX), Field::bool(on).meta(BOOL_META_RUNNING)];
    if let Err(e) = bus.publish(MT_PUMP, SND_ECHO, &fields) {
        eprintln!("[PUMP] publish failed: {e}");
    }
}

fn main() -> std::io::Result<()> {
    let opts = Options::from_args("PumpAgent", MT_PUMP);
    let mut agent = Agent::connect(&opts)?;
    println!("[PUMP] {} (Rust) attached to {}:{}", opts.name, opts.host, opts.port);

    // tank number => running?
    let pumps: Arc<Mutex<BTreeMap<i32, bool>>> = Arc::new(Mutex::new(BTreeMap::new()));

    let cmd_pumps = Arc::clone(&pumps);
    agent.subscribe(MT_PUMP, REC_CMD, CH_APP, &[], move |msg, bus| {
        let (Some(tank), Some(on)) = (msg.int(0), msg.bool(0)) else {
            println!("[PUMP] Bad command message: missing tank number or Bool");
            return;
        };
        let mut pumps = cmd_pumps.lock().unwrap();
        if pumps.get(&tank) == Some(&on) {
            println!("[PUMP {tank}] Ignoring duplicate command (already {})", if on { "ON" } else { "OFF" });
            return;
        }
        pumps.insert(tank, on);
        println!("[PUMP {tank}] {}: echoing state", if on { "START" } else { "STOP" });
        echo(bus, tank, on);
    })?;

    // A pump that has never had a command is off: it gets an echo only if
    // it was asked about by number.
    agent.subscribe(MT_PUMP, REC_STATUS, CH_APP, &[], move |msg, bus| {
        let pumps = pumps.lock().unwrap();
        let tanks: Vec<(i32, bool)> = match msg.int(0) {
            Some(t) => vec![(t, pumps.get(&t).copied().unwrap_or(false))],
            None => pumps.iter().map(|(&t, &on)| (t, on)).collect(),
        };
        println!("[PUMP] Status request: reporting {} pump(s)", tanks.len());
        for (t, on) in tanks {
            echo(bus, t, on);
        }
    })?;

    agent.run() // returns when the router closes the connection
}
