# COBOL on UMM - the DecimalService demo

A UMM agent written in **COBOL**, doing the one thing COBOL is genuinely
better at than almost anything else: **correct fixed-point decimal
arithmetic** and **native packed decimal (COMP-3 / BCD)** - as a
first-class participant on the message bus, alongside the Python, C and
Swift agents.

A Python client sends two floats, an operation, and a decimal-place
"format"; the COBOL service escapes floating point immediately, computes
in base-10, rounds properly, formats with PICTURE editing, and replies
with both the human string and the raw packed-decimal bytes. The client
then unpacks that COBOL packed decimal back into an exact value.

## Why this is the interesting demo

Floating point can't represent most decimal fractions, so `0.1 + 0.2`
is famously `0.30000000000000004`. COBOL's fixed-point types don't have
that problem. Run it and the contrast is the whole pitch:

```
             request         COBOL  packed(BCD)             decoded  naive-float
----------------------------------------------------------------------------------------
           0.1 + 0.2          0.30  000000000000030c           0.30  0.30000000000000004
       100.1 + 200.2        300.30  000000000030030c         300.30  300.29999999999995
             5 * 3.5         17.50  000000000001750c          17.50  17.5
              10 / 3        3.3333  000000000033333c         3.3333  3.3333333333333335
        -50.5 + 0.25        -50.25  000000000005025d         -50.25  -50.25
               1 / 0  ERROR: divide by zero
```

The `packed(BCD)` column is the actual COMP-3 field the COBOL program
produced, shipped verbatim over the bus and decoded in Python. Note the
sign nibble: `...030c` is positive, `...5025d` is negative.

## The wire-format insight

UMM's wire format is already "COBOL-shaped". The 56-byte fixed header and
16-byte TLV headers are all network byte order, and COBOL `USAGE COMP`
is defined big-endian by the standard - so a network-order `uint32`
drops straight into `PIC 9(9) COMP` with **no byte swap**. Verified on
GnuCOBOL 3.1 (`-fbinary-byteorder` defaults to big-endian): the value
`0x12345678` lands in memory as `12 34 56 78`.

`copybooks/UMM.cpy` maps the header and TLV records one-to-one, so the
wire format is documented in COBOL terms and a pure-COBOL parse is
possible. The demo itself doesn't need it - the C shim hands the service
already-decoded native values - but it's there for the "teaching edition"
path.

## Files

- `copybooks/UMM.cpy` - the UMM wire format as COBOL records, plus
  protocol constants (TLV type ids, channels, mtypes, match ops).
- `src/umm_cbl.h` / `src/umm_cbl.c` - a small C shim over `umm-c`,
  exposing COBOL-callable `CALL "umm_cbl_..."` entry points. It owns one
  global agent and hides all wire encoding and byte order. The service
  receives native `double`/`int` and returns a string plus packed bytes.
- `src/decimal-service.cob` - the agent. Subscribes to (1000, 1),
  computes in `COMP-3`, rounds with `ROUNDED`, formats via PICTURE
  editing, replies on (1000, 2) with text + scale + status + packed BCD.
- `examples/decimal/decimal_client.py` - a Python agent that drives the service
  and unpacks the returned packed decimal into a `Decimal`.
- `build.sh` - one `cobc` invocation that compiles the COBOL, the shim,
  and the three `umm-c` sources into one executable.

## Build

Needs GnuCOBOL and a C compiler:

```
# Debian/Ubuntu
sudo apt-get install gnucobol
# macOS
brew install gnu-cobol

./build.sh          # -> build/decimal-service
```

## Run

Three terminals (or background the first two), from the project root:

```
# 1. router
python3 -m umm.router --port 5300 --name Demo

# 2. COBOL service (connects to 127.0.0.1:5300)
./umm-cobol/build/decimal-service

# 3. client
python3 examples/decimal/decimal_client.py 127.0.0.1 5300
```

## Protocol

Request - `mtype 1000, subtype 1`, channel APP (1):

| TLV        | meaning                              |
|------------|--------------------------------------|
| `Float` A  | first operand                        |
| `Float` B  | second operand                       |
| `Int` op   | 0=ADD 1=SUB 2=MUL 3=DIV              |
| `Int` scale| decimal places (0, 2 or 4 supported) |

Reply - `mtype 1000, subtype 2`:

| TLV            | meta | meaning                                  |
|----------------|------|------------------------------------------|
| `String` text  | 0    | formatted result, e.g. `-50.25`          |
| `Int` scale    | 1    | decimal places used                      |
| `Int` status   | 2    | 0=ok 1=div-by-zero 2=overflow 3=bad-op   |
| `Raw` packed   | 3    | the `COMP-3` bytes (8 bytes, 15 digits)  |

The packed field is 8 bytes: two BCD digits per byte, the final nibble
being the sign (`0xC` positive, `0xD` negative). Interpret it with the
accompanying scale. `examples/decimal/decimal_client.py` has a reference decoder.

## Design notes / extension points

- **Float -> decimal happens on arrival.** The `COMPUTE` moves the C
  `double` into `PIC S9(15)V9(6) COMP-3` immediately; everything after
  that is exact base-10. A float like `100.10` can't be represented
  exactly, so it enters as `100.099999`, but truncation to 6 places and
  rounding to the requested scale recover the intended `100.10`. For a
  production service you'd carry the decimal from the source rather than
  round-tripping through a float at all - but the point here is precisely
  to show COBOL cleaning up after floating point.
- **Rounding** uses the default COBOL `ROUNDED` (nearest, ties away from
  zero). GnuCOBOL also supports `ROUNDED MODE IS NEAREST-EVEN` for
  banker's rounding if you want it.
- **Scales** 0/2/4 are handled explicitly so each has a fixed PICTURE.
  Arbitrary scale is a small extension (scale the accumulator and edit
  against a runtime-selected picture).
- **The shim owns one agent**, which suits a single-purpose service.
  A more general binding would expose register/send/poll directly and
  let COBOL hold multiple registrations.
