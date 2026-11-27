/**
 * umm_cbl.c  —  COBOL-callable veneer over the umm-c agent library.
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */
#include "umm_cbl.h"
#include "umm_agent.h"
#include "umm_tlv.h"
#include "umm_types.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

/* ── single global agent ──────────────────────────────────────────── */
static UMMAgent *g_ag       = NULL;
static int32_t   g_req_mtype = 0;

/* ── request holding area, filled by the delivery callback ────────── */
static volatile int s_have_req = 0;
static int32_t s_subtype = 0;               /* subtype of the arrived request  */
/* arithmetic interpretation (two Floats + two Ints) */
static double s_a = 0.0, s_b = 0.0;
static int    s_op = 0, s_scale = 2, s_valid = 0;
/* single-value interpretation (first Int or Float, optional trailing scale) */
static double s_val = 0.0;
static int    s_val_scale = 0, s_val_is_float = 0, s_val_valid = 0;

/* generic interpretation: index-addressable Ints/Floats, first String/Raw */
#define CBL_MAX_ARGS 16
static int32_t s_arg_int[CBL_MAX_ARGS]; static int s_arg_nint = 0;
static double  s_arg_flt[CBL_MAX_ARGS]; static int s_arg_nflt = 0;
static char    s_arg_str[128];          static int s_arg_has_str = 0;
static uint8_t s_arg_raw[256];          static int s_arg_raw_len = 0;

/* Copy a space-padded COBOL PIC X field into a C string (trim trailing
 * spaces; stop early on NUL if the caller happened to terminate it). */
static void cob_str(const char *src, char *dst, size_t max) {
    size_t n = 0;
    while (n < max - 1 && src[n] != '\0') { dst[n] = src[n]; n++; }
    while (n > 0 && dst[n - 1] == ' ') n--;   /* trim trailing spaces */
    dst[n] = '\0';
}

/* ── delivery callback: decode the request's inner TLVs ───────────── */
static void on_request(UMMAgent *ag, const UMMMsg *msg, void *ud) {
    (void)ag; (void)ud;
    s_subtype = msg->hdr.subtype;
    s_a = 0.0; s_b = 0.0; s_op = 0; s_scale = 2; s_valid = 0;
    s_val = 0.0; s_val_scale = 0; s_val_is_float = 0; s_val_valid = 0;

    UMMTLV tlvs[16];
    int n = tlv_decode_all(msg->tdata.value, msg->tdata.length, tlvs, 16);

    /* Arithmetic interpretation: first two Floats are the operands, first two
     * Ints are op then scale.  (Used by the (…,101) request.) */
    int nf = 0, ni = 0;
    for (int i = 0; i < n; i++) {
        if (tlvs[i].type_id == TLV_FLOAT) {
            double d;
            if (tlv_get_float(&tlvs[i], &d)) {
                if (nf == 0) s_a = d; else if (nf == 1) s_b = d;
                nf++;
            }
        } else if (tlvs[i].type_id == TLV_INT) {
            int32_t v;
            if (tlv_get_int(&tlvs[i], &v)) {
                if (ni == 0) s_op = v; else if (ni == 1) s_scale = v;
                ni++;
            }
        }
    }
    s_valid = (nf >= 2) ? 1 : 0;

    /* Single-value interpretation: the first numeric TLV (Int or Float) is the
     * value; the next Int after it (if any) is the scale.  (Used by the
     * (…,103) convert request.) */
    int seen_value = 0;
    for (int i = 0; i < n; i++) {
        if (!seen_value && tlvs[i].type_id == TLV_FLOAT) {
            double d;
            if (tlv_get_float(&tlvs[i], &d)) {
                s_val = d; s_val_is_float = 1; s_val_valid = 1; seen_value = 1;
            }
        } else if (!seen_value && tlvs[i].type_id == TLV_INT) {
            int32_t v;
            if (tlv_get_int(&tlvs[i], &v)) {
                s_val = (double)v; s_val_is_float = 0; s_val_valid = 1; seen_value = 1;
            }
        } else if (seen_value && tlvs[i].type_id == TLV_INT) {
            int32_t v;
            if (tlv_get_int(&tlvs[i], &v)) { s_val_scale = v; break; }
        }
    }

    /* Generic interpretation: index-addressable Ints and Floats, plus the
     * first String and first Raw.  Lets any COBOL agent pull request fields
     * by position and type. */
    s_arg_nint = 0; s_arg_nflt = 0;
    s_arg_has_str = 0; s_arg_str[0] = '\0'; s_arg_raw_len = 0;
    for (int i = 0; i < n; i++) {
        switch (tlvs[i].type_id) {
        case TLV_INT: {
            int32_t v;
            if (tlv_get_int(&tlvs[i], &v) && s_arg_nint < CBL_MAX_ARGS)
                s_arg_int[s_arg_nint++] = v;
            break; }
        case TLV_FLOAT: {
            double d;
            if (tlv_get_float(&tlvs[i], &d) && s_arg_nflt < CBL_MAX_ARGS)
                s_arg_flt[s_arg_nflt++] = d;
            break; }
        case TLV_STRING:
            if (!s_arg_has_str) {
                uint32_t L = tlvs[i].length;
                if (L > sizeof s_arg_str - 1) L = (uint32_t)(sizeof s_arg_str - 1);
                memcpy(s_arg_str, tlvs[i].value, L);
                while (L > 0 && s_arg_str[L - 1] == '\0') L--;  /* drop NUL */
                s_arg_str[L] = '\0';
                s_arg_has_str = 1;
            }
            break;
        case TLV_RAW:
            if (s_arg_raw_len == 0) {
                uint32_t L = tlvs[i].length;
                if (L > sizeof s_arg_raw) L = (uint32_t)sizeof s_arg_raw;
                memcpy(s_arg_raw, tlvs[i].value, L);
                s_arg_raw_len = (int)L;
            }
            break;
        }
    }

    s_have_req = 1;
}

/* ── connect ──────────────────────────────────────────────────────── */
int umm_cbl_connect(const char *name, const char *host, const int *port) {
    char cname[UMM_MAX_NAME_LEN], chost[256];
    cob_str(name, cname, sizeof cname);
    cob_str(host, chost, sizeof chost);

    g_ag = umm_agent_create(cname, 0);
    if (!g_ag) return 0;

    uint16_t p = (uint16_t)(*port ? *port : UMM_DEFAULT_PORT);
    if (!umm_agent_connect_tcp(g_ag, chost[0] ? chost : "localhost", p)) {
        umm_agent_destroy(g_ag);
        g_ag = NULL;
        return 0;
    }
    return 1;
}

/* ── register the request subscription ────────────────────────────── */
int umm_cbl_register_request(const int *mtype, const int *subtype) {
    if (!g_ag) return 0;
    g_req_mtype = (int32_t)*mtype;
    return umm_agent_register(g_ag, (int32_t)*mtype, (int32_t)*subtype,
                              CHAN_APP, on_request, NULL, NULL, 0);
}

/* ── block for one request ────────────────────────────────────────── */
int umm_cbl_wait_request(double *a, double *b,
                         int *op, int *scale, int *valid) {
    if (!g_ag) return -1;
    s_have_req = 0;
    while (!s_have_req) {
        if (!umm_agent_poll(g_ag)) return -1;   /* disconnect/error */
    }
    *a = s_a; *b = s_b; *op = s_op; *scale = s_scale; *valid = s_valid;
    return 0;
}

/* ── block for one request, reporting which subtype arrived ────────── */
int umm_cbl_wait(int *subtype) {
    if (!g_ag) return -1;
    s_have_req = 0;
    while (!s_have_req) {
        if (!umm_agent_poll(g_ag)) return -1;   /* disconnect/error */
    }
    *subtype = (int)s_subtype;
    return 0;
}

/* ── getters for the last decoded request ─────────────────────────── */
int umm_cbl_get_arith(double *a, double *b, int *op, int *scale, int *valid) {
    *a = s_a; *b = s_b; *op = s_op; *scale = s_scale; *valid = s_valid;
    return 0;
}

int umm_cbl_get_value(double *value, int *scale, int *is_float, int *valid) {
    *value = s_val; *scale = s_val_scale;
    *is_float = s_val_is_float; *valid = s_val_valid;
    return 0;
}

/* ── publish the reply ────────────────────────────────────────────── */
int umm_cbl_reply(const int *resp_subtype,
                  const char *text,   const int *text_len,
                  const char *packed, const int *packed_len,
                  const int *scale,   const int *status) {
    if (!g_ag) return -1;

    uint8_t pay[1024];
    size_t  plen = 0;

    /* String(text) — meta 0 */
    char tbuf[256];
    int tl = *text_len; if (tl < 0) tl = 0; if (tl > 255) tl = 255;
    memcpy(tbuf, text, (size_t)tl); tbuf[tl] = '\0';
    tlv_encode_string(pay, sizeof pay, &plen, tbuf, MWORD_NONE, META_NONE);

    /* Int(scale) — meta 1 */
    tlv_encode_int(pay, sizeof pay, &plen, (int32_t)*scale, MWORD_NONE, 1);
    /* Int(status) — meta 2 */
    tlv_encode_int(pay, sizeof pay, &plen, (int32_t)*status, MWORD_NONE, 2);

    /* Raw(packed) — meta 3 — the COMP-3 / BCD bytes verbatim */
    int pl = *packed_len; if (pl < 0) pl = 0; if (pl > 64) pl = 64;
    tlv_encode(pay, sizeof pay, &plen, TLV_RAW, MWORD_NONE, 3,
               (const uint8_t *)packed, (uint32_t)pl);

    return umm_agent_send(g_ag, g_req_mtype, (int32_t)*resp_subtype,
                          CHAN_APP, 0, pay, plen) ? 0 : -1;
}

/* ── publish a BCD-conversion reply ───────────────────────────────── */
int umm_cbl_reply_bcd(const int *resp_subtype,
                      const char *decimal, const int *decimal_len,
                      const char *packed,  const int *packed_len,
                      const int *status) {
    if (!g_ag) return -1;

    uint8_t pay[1024];
    size_t  plen = 0;

    /* String(decimal) — meta 0 — signed decimal text */
    char dbuf[256];
    int dl = *decimal_len; if (dl < 0) dl = 0; if (dl > 255) dl = 255;
    memcpy(dbuf, decimal, (size_t)dl); dbuf[dl] = '\0';
    tlv_encode_string(pay, sizeof pay, &plen, dbuf, MWORD_NONE, META_NONE);

    /* String(bcd_hex) — meta 1 — the packed bytes as uppercase hex */
    int pl = *packed_len; if (pl < 0) pl = 0; if (pl > 64) pl = 64;
    static const char HEX[] = "0123456789ABCDEF";
    char hbuf[129];
    for (int i = 0; i < pl; i++) {
        unsigned char c = (unsigned char)packed[i];
        hbuf[i * 2]     = HEX[(c >> 4) & 0xF];
        hbuf[i * 2 + 1] = HEX[c & 0xF];
    }
    hbuf[pl * 2] = '\0';
    tlv_encode_string(pay, sizeof pay, &plen, hbuf, MWORD_NONE, 1);

    /* Int(status) — meta 2 */
    tlv_encode_int(pay, sizeof pay, &plen, (int32_t)*status, MWORD_NONE, 2);

    /* Raw(packed) — meta 3 — the COMP-3 / BCD bytes verbatim */
    tlv_encode(pay, sizeof pay, &plen, TLV_RAW, MWORD_NONE, 3,
               (const uint8_t *)packed, (uint32_t)pl);

    return umm_agent_send(g_ag, g_req_mtype, (int32_t)*resp_subtype,
                          CHAN_APP, 0, pay, plen) ? 0 : -1;
}

/* ── generic request-field getters ────────────────────────────────── */
int umm_cbl_arg_int(const int *index, int *out) {
    int i = *index;
    if (i < 0 || i >= s_arg_nint) return 0;
    *out = s_arg_int[i];
    return 1;
}
int umm_cbl_arg_float(const int *index, double *out) {
    int i = *index;
    if (i < 0 || i >= s_arg_nflt) return 0;
    *out = s_arg_flt[i];
    return 1;
}
int umm_cbl_arg_string(char *buf, const int *buflen) {
    int n = *buflen; if (n < 0) n = 0;
    int L = (int)strlen(s_arg_str); if (L > n) L = n;
    memcpy(buf, s_arg_str, (size_t)L);
    for (int i = L; i < n; i++) buf[i] = ' ';   /* space-pad, COBOL style */
    return s_arg_has_str ? 1 : 0;
}

/* ── generic reply builder ────────────────────────────────────────── */
static uint8_t s_rb[4096];
static size_t  s_rb_len = 0;
static int32_t s_rb_subtype = 0;

int umm_cbl_reply_start(const int *resp_subtype) {
    s_rb_len = 0;
    s_rb_subtype = (int32_t)*resp_subtype;
    return 0;
}
int umm_cbl_reply_int(const int *val, const int *meta) {
    return tlv_encode_int(s_rb, sizeof s_rb, &s_rb_len,
                          (int32_t)*val, MWORD_NONE, *meta) ? 0 : -1;
}
int umm_cbl_reply_string(const char *str, const int *len, const int *meta) {
    char buf[256];
    int L = *len; if (L < 0) L = 0; if (L > 255) L = 255;
    memcpy(buf, str, (size_t)L); buf[L] = '\0';
    return tlv_encode_string(s_rb, sizeof s_rb, &s_rb_len,
                             buf, MWORD_NONE, *meta) ? 0 : -1;
}
int umm_cbl_reply_raw(const char *bytes, const int *len, const int *meta) {
    int L = *len; if (L < 0) L = 0; if (L > 256) L = 256;
    return tlv_encode(s_rb, sizeof s_rb, &s_rb_len, TLV_RAW, MWORD_NONE, *meta,
                      (const uint8_t *)bytes, (uint32_t)L) ? 0 : -1;
}
int umm_cbl_reply_send(void) {
    if (!g_ag) return -1;
    return umm_agent_send(g_ag, g_req_mtype, s_rb_subtype,
                          CHAN_APP, 0, s_rb, s_rb_len) ? 0 : -1;
}

/* ── command-line override (--router/--host, --port, --name) ──────── */
static int cli_next(const char *s, int len, int *pos, int *tstart) {
    int i = *pos;
    while (i < len && (s[i]==' '||s[i]=='\t'||s[i]=='\r'||s[i]=='\n')) i++;
    if (i >= len) { *pos = i; return 0; }
    *tstart = i;
    while (i < len && !(s[i]==' '||s[i]=='\t'||s[i]=='\r'||s[i]=='\n')) i++;
    *pos = i;
    return i - *tstart;
}
static int cli_eq(const char *s, int ts, int tl, const char *lit) {
    return (int)strlen(lit) == tl && memcmp(s + ts, lit, (size_t)tl) == 0;
}
void umm_cbl_apply_cli(const char *cmdline, const int *cmdline_len,
                       char *host, const int *host_cap,
                       int  *port,
                       char *name, const int *name_cap) {
    int len = *cmdline_len; if (len < 0) len = 0;
    int pos = 0, ts = 0, tl;
    while ((tl = cli_next(cmdline, len, &pos, &ts)) > 0) {
        if (cli_eq(cmdline, ts, tl, "--help") || cli_eq(cmdline, ts, tl, "-h")) {
            /* the COBOL fields are space-padded: print them trimmed */
            int nl = 0, hl = 0;
            for (int i = 0; i < *name_cap && name[i]; i++) if (name[i] != ' ') nl = i + 1;
            for (int i = 0; i < *host_cap && host[i]; i++) if (host[i] != ' ') hl = i + 1;
            printf("usage: %.*s [--router HOST] [--port N] [--name NAME]\n\n"
                   "UMM agent %.*s, written in COBOL.\n\n"
                   "options:\n"
                   "  --router HOST   the router's host (default %.*s; --host also works)\n"
                   "  --port N        router port (default %d)\n"
                   "  --name NAME     name to attach with (default %.*s)\n"
                   "  -h, --help      show this help and exit\n",
                   nl, name, nl, name, hl, host, *port, nl, name);
            exit(0);
        }
        int is_router = cli_eq(cmdline, ts, tl, "--router")
                     || cli_eq(cmdline, ts, tl, "--host");
        int is_port   = cli_eq(cmdline, ts, tl, "--port");
        int is_name   = cli_eq(cmdline, ts, tl, "--name");
        if (!is_router && !is_port && !is_name) continue;
        int vs = 0, vl = cli_next(cmdline, len, &pos, &vs);
        if (vl <= 0) break;
        if (is_router) {
            int c = *host_cap - 1; if (vl > c) vl = c;
            memcpy(host, cmdline + vs, (size_t)vl); host[vl] = '\0';
        } else if (is_name) {
            int c = *name_cap - 1; if (vl > c) vl = c;
            memcpy(name, cmdline + vs, (size_t)vl); name[vl] = '\0';
        } else {                       /* --port: digits only */
            int p = 0, ok = 1;
            for (int i = 0; i < vl; i++) {
                char ch = cmdline[vs + i];
                if (ch < '0' || ch > '9') { ok = 0; break; }
                p = p * 10 + (ch - '0');
            }
            if (ok && p > 0) *port = p;
        }
    }
}

/* ── disconnect ───────────────────────────────────────────────────── */
void umm_cbl_disconnect(void) {
    if (g_ag) {
        umm_agent_disconnect(g_ag);
        umm_agent_destroy(g_ag);
        g_ag = NULL;
    }
}
