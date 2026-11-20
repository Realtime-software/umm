# UMM in the Classroom — Six Graded Projects

> **UMM documentation:** [Startup Guide](UMM_Startup_Guide.md) · [Volume 1 — Introduction](UMM_Vol1_Introduction.md) · [Volume 2 — Reference](UMM_Vol2_Reference.md) · [Volume 3 — Developer Guide](UMM_Vol3_Developer_Guide.md) · [Teaching Projects](UMM_Teaching_Projects.md)

---

*A project ladder for teaching programming and systems design with the Universal Message Manager, from a first two-agent system to a multi-team plant. Companion material for the UMM Manuals; volume references are to the manual set.*

## How the ladder works

Every project follows the same two-stage shape, because the shape is the lesson. In the design stage the class decomposes the problem into agents and writes the message catalogue: every message’s mtype, subtype, direction, and typed fields, on paper, before any code. In the build stage each student or pair implements one agent against that catalogue. The catalogue is the contract — an agent that honours it interoperates with everyone else’s work without seeing their code, and one that doesn’t is found out by the parser in minutes. This is systems design as it is practised: interfaces first, implementations independently, integration by contract.

UMM makes the contract inspectable while the system runs: the parser shows every message on the bus, the send tool forges any message by hand (so an agent can be tested before its partners exist), and capability declarations let agents describe themselves. A student never has to wonder what the system is doing — it is all on the bus.

Each project below names the concepts it introduces, sketches the agents and their principal messages, and lists the design-stage deliverables and extensions. Message catalogues are given in outline only, and more coarsely as the ladder climbs: filling them in is the students’ design work, and by Project 4 the payload design is theirs entirely. Suggested mtype blocks keep projects out of each other’s way and out of the demos’ (tank 5000–5001, sorting 1001–1007, chess 2000–2003; the user range starts at 1000 — Volume 2, Appendix A).

# Project 1 — Quiz Buzzer

**Introduces:**  attach and publish/subscribe; mtype and subtype; the TLV; the parser and send tools

**Prerequisites:** basic Python; Volume 1 chapters 1–4

**Scale:** 2–4 agents · one mtype · 2–3 lessons

A classroom quiz: each team has a buzzer, the host has a console. First buzz wins the right to answer; the host resets for the next question. It is deliberately almost trivial — the point is that the very first working system already contains a real distributed-systems question: with three buzzers pressed at nearly the same moment, who won? The answer (the router delivers in arrival order, so everyone sees the same winner) is the first lesson in why an ordered bus matters.

| **Agent** | **Publishes** | **Subscribes to** |
|---|---|---|
| Buzzer (×N) | `BuzzPressed(team)` | `Reset` `LockedOut(team)` |
| Host console | `Reset` `LockedOut(team)` | `BuzzPressed(team)` |
| Scorekeeper (ext.) | `ScoreUpdate(team,score)` | `Award(team,points)` |

*Project 1 agents. Suggested mtype block: 3000. One Int TLV carries the team number.*

**Design stage:**  the catalogue is four messages; the design question is the lockout — does each buzzer silence itself, or does the host broadcast LockedOut? Both work; students defend one.

**Extensions:**  scores; a countdown using the timer module; a second Int TLV (question number) and the difference between positional fields.

# Project 2 — Weather Station Network

**Introduces:**  meta words; content and range matching; the timer and database modules; the GUI console

**Prerequisites:** Project 1; Volume 1 chapter 5

**Scale:** 4–6 agents · 3–5 lessons

Several simulated weather stations publish periodic readings — temperature, humidity, wind — each tagged with a station id. A display shows the network; an alarm agent watches for extremes; the database module logs history for later queries. The heart of the project is that the alarm agent contains no threshold code at all: it subscribes with range criteria (temperature meta ≥ 40, say) and the router wakes it only when the condition is met — filtering as subscription, not as code. Adding a station changes nothing anywhere: it is one more id on the bus, exactly the one-agent-many-tanks argument of Volume 1 §5.3.

| **Agent** | **Publishes** | **Subscribes to** |
|---|---|---|
| Station (×N) | `Reading(station,temp,humid,wind)` | `(timer tick)` |
| Display |  | `Reading — all` |
| Alarm | `WeatherAlert(station,kind)` | `Reading — range criteria` |
| Database module |  | `Reading — all (logged)` |

*Project 2 agents. Suggested mtype block: 3010. Fields carry meta keys (station-id, temperature, …) so criteria name the field, not its position.*

**Design stage:**  assign the meta numbers; decide what one Reading carries versus one message per quantity — a real protocol trade-off with no single right answer.

**Extensions:**  a forecast agent averaging history from the database; wildcard station names via the string match plugin; plotting from SQL.

# Project 3 — Traffic Lights

**Introduces:**  the FSM language and FSM agent; timers driving transitions; a safety dimension

**Prerequisites:** Project 2; Volume 3 chapter 6 (or Volume 1 §3.8 for the idea)

**Scale:** 3–5 agents, one of them an .fsm file · 4–6 lessons

An intersection: two roads, lights cycling green–amber–red on timers, a pedestrian button that requests a crossing phase, and an emergency-vehicle preemption that forces everything red NOW. The controller is written not in Python but in the .fsm state-table language — states, received messages, sent messages — which makes the design stage literal: the state diagram the class draws on the whiteboard is the program. Preemption is the first safety dimension: emergency override must work from any state, which motivates the multi-dimensional FSM used in earnest by the sorting demo (Volume 3, Appendix A).

| **Agent** | **Publishes** | **Subscribes to** |
|---|---|---|
| Light controller (.fsm) | `SetLight(road,colour)` | `PedRequest` `Preempt` `PreemptClear` `(timer)` |
| Lamp display |  | `SetLight — all` |
| Pedestrian button | `PedRequest(crossing)` |  |
| Emergency source | `Preempt` `PreemptClear` |  |

*Project 3 agents. Suggested mtype block: 3020. The display can be a terminal at first and the GUI console later.*

**Design stage:**  the state diagram, including the answer to “what happens if the button is pressed during amber?” — the class discovers event latching for themselves.

**Extensions:**  a second intersection coordinated for a green wave; fault states (a lamp fails to confirm); night mode.

# Project 4 — Café Order System

**Introduces:**  request/response services; channels as traffic classes; capability declarations; rejection paths

**Prerequisites:** Project 3; Volume 3 chapters 1–2

**Scale:** 5–8 agents · a team project · 5–8 lessons

Front-of-house tills take orders; kitchen stations (drinks, food) claim and prepare them; an order board shows progress; a stock agent rejects what has run out; a receipt agent prices and records. This is the first project where the payload design is entirely the students’: what exactly is “an order” on the wire? It also introduces two ideas the chess demo uses in earnest. First, request/response as a service: a till asks the stock agent before accepting an order, and the reply — available or rejected, with a reason — travels on a service channel so the application channel stays the story of the orders. Second, capabilities: each team publishes its agent’s declaration, and the class can interrogate the running system for what everyone built.

| **Agent** | **Publishes** | **Subscribes to** |
|---|---|---|
| Till (×N) | `OrderPlaced` `StockQuery` | `StockReply` `OrderReady` |
| Kitchen station (×N) | `OrderClaimed` `OrderReady` | `OrderPlaced — by station kind` |
| Stock agent | `StockReply(ok\|rejected,reason)` | `StockQuery` `OrderClaimed` |
| Order board |  | `OrderPlaced` `OrderClaimed` `OrderReady` |
| Receipt agent | `Receipt(total)` | `OrderReady` |

*Project 4 agents. Suggested mtype block: 3030; service traffic on its own channel. Payloads are a design-stage deliverable.*

**Design stage:**  the full catalogue with TLV tables in the style of Volume 2 Appendix F; the channel plan; the claim protocol (two stations must not cook one order — who arbitrates?).

**Extensions:**  router confirms on orders (was anyone listening?); a rush-hour load generator with the send tool’s replay; queue-time statistics from the database.

# Project 5 — Battleship

**Introduces:**  the single-authority pattern; hidden information on a broadcast bus; spectators and recorded playback

**Prerequisites:** Project 4; Volume 3, Appendix C (the chess demo)

**Scale:** 4–6 agents · 6–10 lessons

Students apply the chess demo’s architecture to a game with a property chess does not have: secrets. A referee agent holds both grids and is the single authority — players propose shots, the referee confirms hit, miss, or sunk, and clients render only confirmed results, exactly as chess boards animate only confirmed moves. But each player’s fleet must stay hidden from the other on a bus where everything is broadcast — and the clean answer is already in the toolbox: channels as visibility. Each player’s private traffic (fleet placement, own-grid state) travels on that player’s channel; public results travel on the shared one; a spectator subscribes to public traffic only. Getting students to discover this — rather than encrypting, or trusting clients — is the project’s best moment.

| **Agent** | **Publishes** | **Subscribes to** |
|---|---|---|
| Referee | `ShotResult(hit\|miss\|sunk)` `GameOver` `GridState — per-player ch.` | `PlaceFleet — per-player ch.` `ShotProposed` `NewGame` |
| Player client (×2) | `PlaceFleet` `ShotProposed` `NewGame` | `ShotResult` `GridState — own ch.` `GameOver` |
| Spectator |  | `ShotResult` `GameOver — public ch. only` |

*Project 5 agents. Suggested mtype block: 3040; one public channel, one channel per player.*

**Design stage:**  the visibility plan (which message on which channel, and why a client can hold no authoritative state); the rejection rules (shooting out of turn, placing overlapping ships).

**Extensions:**  record a match with the parser and write a playback agent in the manner of the chess demo’s; a simple computer opponent as one more proposer; a league table in the database.

# Project 6 — Airport Baggage Handling

**Introduces:**  system-scale integration: safety FSMs, database, the feed agent, the supervisor, and bridged routers

**Prerequisites:** Projects 3–5; Volume 3 throughout

**Scale:** 10+ agents in sub-teams · a term project

The capstone is a plant: check-in desks tag bags, conveyors carry them, a scanner reads tags, sorters divert bags to gate chutes, a departure board shows flights, and a tracking database answers “where is bag 4711?”. It is the sorting demo’s pattern at airport scale, and it is deliberately too big for one student — the class splits into sub-teams (check-in, conveyance, sorting, information systems), and the sub-team boundaries are message contracts, so the design stage is a genuine interface negotiation between teams. Nearly every part of UMM earns its place: safety FSMs stop the belts from any state; the supervisor restarts crashed agents (and the class learns why an authority losing in-memory state matters — the chess demo’s divergence lesson, at plant scale); the feed agent turns a real airport RSS feed, or a teacher-run mock, into FlightUpdate traffic that re-gates bags when a flight changes. The finale is the bridge: departures and arrivals run as two routers — two machines, even two classrooms — joined so that transfer-bag messages pass between terminals; each terminal's agents receive the other's transfer messages through a remote subscription (Volume 3, Chapter 10).

| **Agent** | **Publishes** | **Subscribes to** |
|---|---|---|
| Check-in (×N) | `BagChecked(tag,flight)` | `FlightUpdate` |
| Conveyor + safety FSM | `BeltState` | `Start` `EStop` `ChuteFull` |
| Scanner | `TagRead(tag)` `ReadFailed` | `BagAtScanner` |
| Sorter (.fsm) | `Divert(chute)` | `TagRead — range by flight block` |
| Tracking DB | `BagLocation(reply)` | `every Bag* event` `WhereIs(tag)` |
| Departure board |  | `FlightUpdate` `BagChecked` |
| Feed agent (supplied) | `FlightUpdate` | `(external feed)` |

*Project 6 agents (core set). Suggested mtype block: 3050–3059, one mtype per subsystem — the namespace discipline of Volume 2, Appendix A, practised for real.*

**Design stage:**  a full message catalogue per sub-team plus the cross-team contract review; the channel plan; the safety analysis (every state × e-stop); the bag-tag numbering scheme.

**Extensions:**  a C agent for the scanner (Volume 3, chapter 8); a custom BagTag type; lost-bag statistics; a browser visualisation in the manner of the conveyor GUI.

# Assessing the design stage

The marked artefact of the design stage is the message catalogue, in the tabular style of Volume 2, Appendix F: every message’s identity line and TLV table. It is assessable before a line of code exists, and it is honest — vague fields, missing rejection paths, and undecided ownership are all visible on the page. In the build stage the parser gives the teacher a live view of any team’s system, the send tool exercises an agent in isolation against its contract, and a capability query shows whether the implementation declares what the catalogue promised.

- Projects 1–3 suit a single class working together; 4–6 suit teams with one agent per student or pair.
- Every project runs on stock hardware: the router, the tools, and a browser. Nothing needs devices, and Project 6’s two-router bridge needs only two machines on one network.
- The chess demo is the worked answer key for Project 5’s architecture; the sorting demo for Project 6’s. Students can read real, finished versions of the patterns they are asked to design.
