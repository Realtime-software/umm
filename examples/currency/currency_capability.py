"""
currency_capability.py — the shared capability descriptor for the
CurrencyService (mtype 1900).

Imported by both currency_service.py (the Python twin, which advertises itself
— being a full UMM agent it needs no side-car) and currency_announcer.py (the
side-car that advertises the COBOL twin, which can't speak the capability
protocol itself). One descriptor in one place means the GUI shows the same
thing whichever twin is running.

Requires `umm` to be importable already (the importing script sets that up via
its sys.path bootstrap before importing this module).
"""
from umm.capability import make_capability, SubtypeSpec, TLVSpec
from umm.types.builtin import FloatType, IntType, StringType

FLOAT = FloatType().TYPE_ID     # 6
INT   = IntType().TYPE_ID       # 2
STR   = StringType().TYPE_ID    # 8
RAW   = 1

CUR_MTYPE                   = 1900
ST_CALC_REQ, ST_CALC_RESP   = 101, 102
ST_ALLOC_REQ, ST_ALLOC_RESP = 103, 104


def build_capability(instance: str = "currency") -> "object":
    """Build the CurrencyService capability descriptor. `instance` lets the
    COBOL side-car and the Python service identify themselves distinctly."""
    return make_capability(
        what        = "CurrencyService",
        instance    = instance,
        mtype       = CUR_MTYPE,
        description = "Currency arithmetic on integer minor units: exact "
                      "fixed-point, ISO-4217 scale, selectable rounding, and "
                      "no-remainder allocation. Results include packed COMP-3 (BCD).",
        author      = "Realtime Software",
        version     = "1.0",
        subtypes    = [
            SubtypeSpec(
                subtype          = ST_CALC_REQ,
                name             = "CurrencyCalcRequest",
                direction        = "in",
                description      = "Add/subtract two amounts, or multiply one by a scalar.",
                response_subtype = ST_CALC_RESP,
                input_tlvs       = [
                    TLVSpec(INT,   "Op",       "0=add, 1=sub, 2=multiply-by-scalar."),
                    TLVSpec(INT,   "A",        "First amount, integer minor units."),
                    TLVSpec(INT,   "B",        "Second amount, minor units (add/sub)."),
                    TLVSpec(INT,   "Mode",     "Rounding (mul): 0=half-up, 1=banker's, 2=truncate."),
                    TLVSpec(FLOAT, "Factor",   "Scalar multiplier (mul only)."),
                    TLVSpec(STR,   "Currency", "ISO-4217 code, e.g. GBP/JPY/KWD."),
                ],
            ),
            SubtypeSpec(
                subtype     = ST_CALC_RESP,
                name        = "CurrencyCalcResponse",
                direction   = "out",
                responds_to = ST_CALC_REQ,
                description = "Result of the calculation.",
                output_tlvs = [
                    TLVSpec(INT, "Result",   "Result in minor units (TLV meta = 0)."),
                    TLVSpec(STR, "Currency", "ISO-4217 code (TLV meta = 0)."),
                    TLVSpec(STR, "Text",     "Formatted amount, e.g. \"69.12\" (TLV meta = 1)."),
                    TLVSpec(INT, "Status",   "0 = ok, non-zero = error (TLV meta = 2)."),
                    TLVSpec(RAW, "Packed",   "COMP-3/BCD bytes of the scaled result (TLV meta = 3)."),
                ],
            ),
            SubtypeSpec(
                subtype          = ST_ALLOC_REQ,
                name             = "AllocateRequest",
                direction        = "in",
                description      = "Split an amount into N shares with no minor unit lost.",
                response_subtype = ST_ALLOC_RESP,
                input_tlvs       = [
                    TLVSpec(INT, "Amount",   "Amount to split, integer minor units."),
                    TLVSpec(INT, "N",        "Number of shares."),
                    TLVSpec(STR, "Currency", "ISO-4217 code."),
                ],
            ),
            SubtypeSpec(
                subtype     = ST_ALLOC_RESP,
                name        = "AllocateResponse",
                direction   = "out",
                responds_to = ST_ALLOC_REQ,
                description = "N shares (each an Int, minor units) summing exactly to Amount.",
                output_tlvs = [
                    TLVSpec(INT, "Share",    "One per share, in order (TLV meta = 0)."),
                    TLVSpec(STR, "Currency", "ISO-4217 code (TLV meta = 0)."),
                    TLVSpec(INT, "Status",   "0 = ok, non-zero = error (TLV meta = 2)."),
                ],
            ),
        ],
    )
