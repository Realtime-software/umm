//! Print messages of one mtype, from this router or through a bridge.
//!
//!   watch MTYPE [SUBTYPE] [--from SITE.NODE] [--count N] [--router HOST:PORT]
//!
//! SUBTYPE 0 (the default) means any. With --from, the subscription goes on
//! channel 7 with a RouterId first, so the bridge mirrors it on that router
//! (Volume 3, Chapter 10); 0.0 means whichever router is across the bridge.
//! Each line shows mtype, subtype, the router it came from, and the fields.

use umm::{Agent, Field, Options, CH_APP, BITS, BOOL, CHAR, FLOAT, INT, ROUTERID, UINT};

fn show(f: &Field) -> String {
    let v = match f.type_id {
        INT => f.as_int().map(|v| v.to_string()),
        UINT => f.as_uint().map(|v| v.to_string()),
        BITS => f.as_uint().map(|v| format!("0x{v:08X}")),
        FLOAT => f.as_float().map(|v| v.to_string()),
        BOOL => Some(f.as_bool().to_string()),
        CHAR => f.as_str().map(|s| format!("{s:?}")),
        ROUTERID => f.as_router_id().map(|(s, n)| format!("{s}.{n}")),
        _ => None,
    };
    let v = v.unwrap_or_else(|| format!("{} bytes", f.value.len()));
    if f.meta != 0 { format!("{}/{}={v}", f.type_id, f.meta) } else { format!("{}={v}", f.type_id) }
}

fn main() -> std::io::Result<()> {
    let opts = Options::from_args("RustWatch", 0);
    let mut nums = Vec::new();
    let (mut from, mut count) = (None, 0usize);
    let mut rest = opts.rest.iter();
    while let Some(a) = rest.next() {
        match a.as_str() {
            "--from" => from = rest.next().and_then(|s| {
                let (a, b) = s.split_once('.')?;
                Some((a.parse::<u16>().ok()?, b.parse::<u16>().ok()?))
            }),
            "--count" => count = rest.next().and_then(|s| s.parse().ok()).unwrap_or(0),
            n => nums.push(n.parse::<i32>().unwrap_or_else(|_| {
                eprintln!("usage: watch MTYPE [SUBTYPE] [--from SITE.NODE] [--count N]");
                std::process::exit(2)
            })),
        }
    }
    let (Some(&mtype), subtype) = (nums.first(), nums.get(1).copied().unwrap_or(0)) else {
        eprintln!("usage: watch MTYPE [SUBTYPE] [--from SITE.NODE] [--count N]");
        std::process::exit(2)
    };

    let mut agent = Agent::connect(&opts)?;
    let mut seen = 0usize;
    let print = move |msg: &umm::Message, _: &umm::Bus| {
        let src = msg.from_router().map_or("local".to_string(), |(s, n)| format!("{s}.{n}"));
        let fields: Vec<String> = msg.fields.iter().skip(msg.from_router().is_some() as usize).map(show).collect();
        println!("{},{} from {src}: {}", msg.mtype, msg.subtype, fields.join(" "));
        seen += 1;
        if count > 0 && seen >= count {
            std::process::exit(0);
        }
    };
    match from {
        Some(r) => agent.subscribe_remote(r, mtype, subtype, &[], print)?,
        None => agent.subscribe(mtype, subtype, CH_APP, &[], print)?,
    };
    println!("watching {mtype},{subtype} {}", from.map_or("here".into(), |(s, n)| format!("on router {s}.{n}")));
    agent.run()
}
