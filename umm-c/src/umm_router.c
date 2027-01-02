/**
 * umm_router.c  —  UMM Router implementation.
 *
 * Functionally equivalent to the Python umm.router module.
 *
 * Design:
 *   - Single-threaded event loop using poll().
 *   - One poll() fd per listener (accept) and per client (read).
 *   - Subscription store: table[channel][mtype_bucket][subtype_bucket]
 *     Each entry is a linked list of RegEntry.
 *   - TLV content matching (same as Python): conditions with meta==0 match
 *     positionally; conditions with a non-zero meta match by (type_id, meta)
 *     key, so several conditions on one key AND together (e.g. a range).
 *
 * © Philip Braham.  Business Source Licence 1.1 — see LICENSE.
 */

#include "umm_router.h"
#include "umm_types.h"
#include "umm_tlv.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/stat.h>
#include <netdb.h>
#include <time.h>
#include <sys/time.h>
#include <ctype.h>
#include <fcntl.h>
#include <math.h>

/* forward from umm_msg.c */
size_t umm_msg_encode(uint8_t *, size_t, const UMMHeader *, const uint8_t *, size_t);
bool   umm_msg_decode_header(const uint8_t *, size_t, UMMHeader *);
void   umm_header_init(UMMHeader *, uint32_t, int32_t, int32_t,
                       int32_t, int32_t, int32_t, uint8_t);
void   umm_utime_now(UMMHeader *);
bool   fd_recv_exact(int fd, uint8_t *buf, size_t len);
bool   fd_send_exact(int fd, const uint8_t *buf, size_t len);

/* ── subscription entry ───────────────────────────────────────────────────── */

typedef struct RegEntry {
    int             reg_id;
    int             attach_idx;   /* index into router->attaches[] */
    int32_t         mtype;
    int32_t         subtype;
    int             channel;
    uint32_t        flags;
    uint8_t         match_tlvs[512];
    size_t          match_len;
    struct RegEntry *next;        /* linked list within hash bucket */
} RegEntry;

/* ── subscription table ───────────────────────────────────────────────────── */

/*
 * Three-level structure:
 *   _table[channel_index][mtype_bucket][subtype_bucket] → linked list
 *
 * channel_index: we store a few common channels directly; others hash.
 * mtype_bucket / subtype_bucket: simple modulo hash (256 buckets each).
 *
 * Wildcard handling (same as Python):
 *   channel=0 (ALL) matches any incoming channel.
 *   mtype=0 matches any mtype.
 *   subtype=0 matches any subtype.
 *
 * We store wildcard entries under bucket 0.
 */

#define CHAN_BUCKETS     16
#define MTYPE_BUCKETS   256
#define SUB_BUCKETS     256

#define CHAN_BUCKET(ch)   ((unsigned)(ch) % CHAN_BUCKETS)
/* Channels a subscription on CHAN_ALL does not hear: one is private, one large */
#define CHAN_APART(ch)    ((ch) == CHAN_PROTECTED || (ch) == CHAN_VIDEO)
#define MTYPE_BUCKET(mt)  ((unsigned)(mt) % MTYPE_BUCKETS)
#define SUB_BUCKET(st)    ((unsigned)(st) % SUB_BUCKETS)

typedef struct {
    RegEntry *head[CHAN_BUCKETS][MTYPE_BUCKETS][SUB_BUCKETS];
} SubTable;

static void sub_table_init(SubTable *t) {
    memset(t, 0, sizeof *t);
}

static void sub_table_add(SubTable *t, RegEntry *e) {
    unsigned cb  = CHAN_BUCKET(e->channel);
    unsigned mb  = MTYPE_BUCKET(e->mtype);
    unsigned sb  = SUB_BUCKET(e->subtype);
    e->next = t->head[cb][mb][sb];
    t->head[cb][mb][sb] = e;
}

static bool sub_table_remove(SubTable *t, int attach_idx, int reg_id) {
    for (int c = 0; c < CHAN_BUCKETS; c++)
    for (int m = 0; m < MTYPE_BUCKETS; m++)
    for (int s = 0; s < SUB_BUCKETS; s++) {
        RegEntry **pp = &t->head[c][m][s];
        while (*pp) {
            if ((*pp)->attach_idx == attach_idx && (*pp)->reg_id == reg_id) {
                RegEntry *del = *pp;
                *pp = del->next;
                free(del);
                return true;
            }
            pp = &(*pp)->next;
        }
    }
    return false;
}

static void sub_table_remove_all(SubTable *t, int attach_idx) {
    for (int c = 0; c < CHAN_BUCKETS; c++)
    for (int m = 0; m < MTYPE_BUCKETS; m++)
    for (int s = 0; s < SUB_BUCKETS; s++) {
        RegEntry **pp = &t->head[c][m][s];
        while (*pp) {
            if ((*pp)->attach_idx == attach_idx) {
                RegEntry *del = *pp;
                *pp = del->next;
                free(del);
            } else {
                pp = &(*pp)->next;
            }
        }
    }
}

static void sub_table_free(SubTable *t) {
    for (int c = 0; c < CHAN_BUCKETS; c++)
    for (int m = 0; m < MTYPE_BUCKETS; m++)
    for (int s = 0; s < SUB_BUCKETS; s++) {
        RegEntry *e = t->head[c][m][s];
        while (e) { RegEntry *nx = e->next; free(e); e = nx; }
        t->head[c][m][s] = NULL;
    }
}

/* ── TLV content match ────────────────────────────────────────────────────── */

/*
 * Compare one message TLV against one subscription condition using the match
 * operator.  (Which message field a condition is tested against — positional or
 * meta-keyed — is decided by the caller, tlv_content_match.)
 *
 * MWORD_IGNORE in a subscription TLV → always passes.
 *
 * Exact equality for scalar types and string prefix; numeric comparison
 * operators (GT/LT/GE/LE) are implemented for Int and Float.
 */

/* ── text and coordinate matching ─────────────────────────────────────────
 * Done here rather than by match plugins: no round trip per message.  The
 * semantics are those of the Python plugins (umm/plugins/string_match.py,
 * coord_match.py) — tests/test_text_coord_match.py checks both routers
 * against them.  Text comparison is case-insensitive for ASCII only. */

/* A Char value without its trailing NULs (Python: value.rstrip(b'\0')). */
static size_t text_len(const UMMTLV *t) {
    size_t n = t->length;
    while (n && t->value[n - 1] == '\0') n--;
    return n;
}

static int lc(int c) { return (c >= 'A' && c <= 'Z') ? c + 32 : c; }

static bool text_ieq(const uint8_t *a, size_t an, const uint8_t *b, size_t bn) {
    if (an != bn) return false;
    for (size_t i = 0; i < an; i++) if (lc(a[i]) != lc(b[i])) return false;
    return true;
}

/* Case-insensitive substring: is b in a? */
static bool text_contains(const uint8_t *a, size_t an, const uint8_t *b, size_t bn) {
    if (bn == 0) return true;
    for (size_t i = 0; i + bn <= an; i++)
        if (text_ieq(a + i, bn, b, bn)) return true;
    return false;
}

/* Does the UTF-8 character starting at a[i] belong to a word?  ASCII letters
 * and digits do, and every other character except the punctuation ranges
 * that umm/types/builtin.py _NOT_WORD lists. */
static uint32_t utf8_at(const uint8_t *a, size_t an, size_t i) {
    uint32_t c = a[i];
    int more = c >= 0xF0 ? 3 : c >= 0xE0 ? 2 : c >= 0xC0 ? 1 : 0;
    if (more) c &= 0x3F >> more;
    for (int k = 1; k <= more && i + k < an; k++) c = (c << 6) | (a[i + k] & 0x3F);
    return c;
}

static bool text_word_char(uint32_t c) {
    if (c < 0x80) return isalnum((int)c) != 0;
    return !((c <= 0xBF) || (c >= 0x2000 && c <= 0x206F) ||
             (c >= 0x2E00 && c <= 0x2E7F) || (c >= 0x3000 && c <= 0x303F));
}

/* The character that ends just before a[i]: step back to its first byte. */
static uint32_t utf8_before(const uint8_t *a, size_t an, size_t i) {
    size_t j = i - 1;
    while (j > 0 && (a[j] & 0xC0) == 0x80 && i - j < 4) j--;
    return utf8_at(a, an, j);
}

/* Is b in a as a whole word (or words), any case?  As text_has_word in
 * umm/types/builtin.py: only an edge of b that is a letter or digit needs a
 * word boundary there. */
static bool text_has_word(const uint8_t *a, size_t an, const uint8_t *b, size_t bn) {
    while (bn && isspace(b[bn - 1])) bn--;
    while (bn && isspace(*b)) { b++; bn--; }
    if (bn == 0) return false;
    bool w0 = text_word_char(utf8_at(b, bn, 0)), w1 = text_word_char(utf8_before(b, bn, bn));
    for (size_t i = 0; i + bn <= an; i++) {
        if (!text_ieq(a + i, bn, b, bn)) continue;
        size_t end = i + bn;
        if ((i == 0 || !w0 || !text_word_char(utf8_before(a, an, i))) &&
            (end == an || !w1 || !text_word_char(utf8_at(a, an, end))))
            return true;
    }
    return false;
}

/* One [...] set starting at p[i] == '['.  Returns the index after the
 * closing ']' and sets *hit, or returns 0 if there is no closing ']' (then
 * '[' is an ordinary character) — as Python's fnmatch. */
static size_t glob_set(const uint8_t *p, size_t pn, size_t i, int c, bool *hit) {
    size_t j = i + 1;
    bool neg = false;
    if (j < pn && p[j] == '!') { neg = true; j++; }
    size_t start = j;
    if (j < pn && p[j] == ']') j++;                 /* a leading ']' is literal */
    while (j < pn && p[j] != ']') j++;
    if (j >= pn) return 0;
    bool in = false;
    for (size_t k = start; k < j; k++) {
        int lo = lc(p[k]);
        if (k + 2 < j && p[k + 1] == '-') {          /* range lo-hi */
            int hi = lc(p[k + 2]);
            if (lo <= c && c <= hi) in = true;
            k += 2;
        } else if (c == lo) {
            in = true;
        }
    }
    *hit = neg ? !in : in;
    return j + 1;
}

/* Case-insensitive glob: * ? [set] [!set], no escape character. */
static bool text_glob(const uint8_t *s, size_t sn, const uint8_t *p, size_t pn) {
    size_t si = 0, pi = 0, star_p = (size_t)-1, star_s = 0;
    while (si < sn) {
        if (pi < pn && p[pi] == '*') {
            star_p = ++pi; star_s = si;
            continue;
        }
        if (pi < pn) {
            if (p[pi] == '?') { pi++; si++; continue; }
            if (p[pi] == '[') {
                bool hit = false;
                size_t next = glob_set(p, pn, pi, lc(s[si]), &hit);
                if (next) {
                    if (hit) { pi = next; si++; continue; }
                } else if (s[si] == '[') { pi++; si++; continue; }
            } else if (lc(p[pi]) == lc(s[si])) { pi++; si++; continue; }
        }
        if (star_p == (size_t)-1) return false;    /* mismatch: backtrack to last * */
        pi = star_p; si = ++star_s;
    }
    while (pi < pn && p[pi] == '*') pi++;
    return pi == pn;
}

/* Soundex exactly as umm/plugins/string_match.py _soundex (ASCII). */
static void soundex(const uint8_t *in, size_t n, char out[5]) {
    static const char *map = "01230120022455012623010202";   /* A..Z */
    while (n && isspace(in[n - 1])) n--;
    while (n && isspace(*in)) { in++; n--; }
    out[0] = '\0';
    if (!n) return;
    char coded[256];
    size_t m = n < sizeof coded ? n : sizeof coded;
    for (size_t i = 0; i < m; i++) {
        int c = toupper(in[i]);
        coded[i] = (c >= 'A' && c <= 'Z' && map[c - 'A'] != '0') ? map[c - 'A'] : (char)c;
    }
    size_t r = 0;
    out[r++] = (char)toupper(in[0]);
    char prev = isdigit((unsigned char)coded[0]) ? coded[0] : 0;
    for (size_t i = 1; i < m && r < 4; i++) {
        char d = coded[i];
        if (!isdigit((unsigned char)d)) { prev = 0; continue; }
        if (d != prev) { out[r++] = d; prev = d; }
    }
    while (r < 4) out[r++] = '0';
    out[4] = '\0';
}

static bool match_text(const UMMTLV *msg_tlv, const UMMTLV *sub_tlv, uint32_t op) {
    const uint8_t *a = msg_tlv->value, *b = sub_tlv->value;
    size_t an = text_len(msg_tlv), bn = text_len(sub_tlv);
    switch (op) {
    case 0: return an == bn && memcmp(a, b, an) == 0;              /* =          */
    case 1: return !(an == bn && memcmp(a, b, an) == 0);           /* !=         */
    case 2: return text_ieq(a, an, b, bn);                         /* = any case */
    case 3: return !text_ieq(a, an, b, bn);                        /* != any case*/
    case 5: return !text_glob(a, an, b, bn);                       /* not glob   */
    case 6: return text_contains(a, an, b, bn);                    /* contains   */
    case 7: return text_glob(a, an, b, bn);                        /* glob       */
    case 18: return text_has_word(a, an, b, bn);                   /* whole word */
    case 8: {                                                       /* sounds like*/
        if (!an || !bn) return false;
        char x[5], y[5];
        soundex(a, an, x);
        soundex(b, bn, y);
        return strcmp(x, y) == 0;
    }
    default: return false;
    }
}

/* CoOrd: 2 or more big-endian doubles. */
static int coord_values(const UMMTLV *t, double *v, int max) {
    if (t->length == 0 || t->length % 8) return 0;
    int n = (int)(t->length / 8);
    if (n > max) n = max;
    for (int i = 0; i < n; i++) {
        uint64_t u = 0;
        for (int k = 0; k < 8; k++) u = (u << 8) | t->value[i * 8 + k];
        memcpy(&v[i], &u, sizeof u);
    }
    return n;
}

static bool match_coord(const UMMTLV *msg_tlv, const UMMTLV *sub_tlv, uint32_t op) {
    double m[8], s[8];
    int mn = coord_values(msg_tlv, m, 8), sn = coord_values(sub_tlv, s, 8);
    if (!mn || !sn) return false;
    switch (op) {
    case 0:
    case 1: {
        bool eq = mn == sn;
        for (int i = 0; eq && i < mn; i++) eq = m[i] == s[i];
        return op == 0 ? eq : !eq;
    }
    case 11:                                         /* within circle cx cy r   */
        if (sn < 3 || mn < 2) return false;
        return sqrt((m[0]-s[0])*(m[0]-s[0]) + (m[1]-s[1])*(m[1]-s[1])) <= s[2];
    case 12: {                                       /* within sphere cx cy cz r */
        if (sn < 4 || mn < 2) return false;
        double mz = mn > 2 ? m[2] : 0.0;
        return sqrt((m[0]-s[0])*(m[0]-s[0]) + (m[1]-s[1])*(m[1]-s[1])
                    + (mz-s[2])*(mz-s[2])) <= s[3];
    }
    case 13: {                                       /* in box x1 y1 x2 y2      */
        if (sn < 4 || mn < 2) return false;
        double x1 = s[0], y1 = s[1], x2 = s[2], y2 = s[3], t;
        if (x1 > x2) { t = x1; x1 = x2; x2 = t; }
        if (y1 > y2) { t = y1; y1 = y2; y2 = t; }
        return x1 <= m[0] && m[0] <= x2 && y1 <= m[1] && m[1] <= y2;
    }
    default: return false;
    }
}

static bool match_tlv_values(const UMMTLV *msg_tlv, const UMMTLV *sub_tlv) {
    if (sub_tlv->match == MWORD_IGNORE) return true;

    uint32_t tid    = sub_tlv->type_id;
    uint32_t op     = sub_tlv->match;   /* UMMMatchOp */

    if (tid != msg_tlv->type_id) return false;

    switch (tid) {
    case TLV_INT:
    case TLV_UINT:
    case TLV_SHORT:
    case TLV_USHORT: {
        /* Each type by its own width and sign, as in the Python types:
         * Int/UInt are 4 bytes, Short/UShort 2; UInt and UShort are
         * unsigned.  Widened to 64 bits so one comparison serves all. */
        uint32_t width = (tid == TLV_SHORT || tid == TLV_USHORT) ? 2 : 4;
        if (msg_tlv->length < width || sub_tlv->length < width) return false;
        int64_t mv, sv;
        if (width == 4) {
            uint32_t a, b;
            memcpy(&a, msg_tlv->value, 4); a = ntohl(a);
            memcpy(&b, sub_tlv->value, 4); b = ntohl(b);
            if (tid == TLV_UINT) { mv = a;          sv = b; }
            else                 { mv = (int32_t)a; sv = (int32_t)b; }
        } else {
            uint16_t a, b;
            memcpy(&a, msg_tlv->value, 2); a = ntohs(a);
            memcpy(&b, sub_tlv->value, 2); b = ntohs(b);
            if (tid == TLV_USHORT) { mv = a;          sv = b; }
            else                   { mv = (int16_t)a; sv = (int16_t)b; }
        }
        switch (op) {
        case MATCH_EQ: return mv == sv;
        case MATCH_NE: return mv != sv;
        case MATCH_GT: return mv >  sv;
        case MATCH_LT: return mv <  sv;
        case MATCH_GE: return mv >= sv;
        case MATCH_LE: return mv <= sv;
        default:       return false;
        }
    }
    case TLV_LONG: {
        /* A signed 64-bit integer, big-endian. */
        int64_t mv, sv;
        if (!tlv_get_long(msg_tlv, &mv) || !tlv_get_long(sub_tlv, &sv)) return false;
        switch (op) {
        case MATCH_EQ: return mv == sv;
        case MATCH_NE: return mv != sv;
        case MATCH_GT: return mv >  sv;
        case MATCH_LT: return mv <  sv;
        case MATCH_GE: return mv >= sv;
        case MATCH_LE: return mv <= sv;
        default:       return false;
        }
    }
    case TLV_FLOAT: {
        if (msg_tlv->length < 8 || sub_tlv->length < 8) return false;
        /* big-endian double decode */
        double mv, sv;
        uint8_t tmp[8];
        memcpy(tmp, msg_tlv->value, 8);
        uint8_t *p = (uint8_t *)&mv;
#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
        for (int i = 0; i < 8; i++) p[i] = tmp[7-i];
        memcpy(tmp, sub_tlv->value, 8);
        p = (uint8_t *)&sv;
        for (int i = 0; i < 8; i++) p[i] = tmp[7-i];
#else
        memcpy(&mv, msg_tlv->value, 8);
        memcpy(&sv, sub_tlv->value, 8);
#endif
        switch (op) {
        case MATCH_EQ: return mv == sv;
        case MATCH_NE: return mv != sv;
        case MATCH_GT: return mv >  sv;
        case MATCH_LT: return mv <  sv;
        case MATCH_GE: return mv >= sv;
        case MATCH_LE: return mv <= sv;
        default:       return false;
        }
    }
    case TLV_BOOL: {
        if (!msg_tlv->length || !sub_tlv->length) return false;
        bool mv = tlv_bool_value(msg_tlv->value, msg_tlv->length);
        bool sv = tlv_bool_value(sub_tlv->value, sub_tlv->length);
        return (op == MATCH_EQ) ? (mv == sv) : (mv != sv);
    }
    case TLV_BITS: {
        /* A set of flags, not a number: no ordering.  The subscription's
         * value is the mask; as in the Python BitsType. */
        if (msg_tlv->length < 4 || sub_tlv->length < 4) return false;
        uint32_t v, m;
        memcpy(&v, msg_tlv->value, 4); v = ntohl(v);
        memcpy(&m, sub_tlv->value, 4); m = ntohl(m);
        switch (op) {
        case MATCH_EQ:   return v == m;
        case MATCH_NE:   return v != m;
        case MATCH_AND:  return (v & m) == m;
        case MATCH_OR:   return (v & m) != 0;
        case MATCH_NAND: return (v & m) != m;
        case MATCH_NOR:  return (v & m) == 0;
        default:         return false;
        }
    }
    case TLV_STRING:
        return match_text(msg_tlv, sub_tlv, op);
    case TLV_COORD:
        return match_coord(msg_tlv, sub_tlv, op);
    case TLV_FNAME: {
        if (!msg_tlv->length || !sub_tlv->length) return false;
        /* both are null-terminated; compare as C strings */
        const char *ms = (const char *)msg_tlv->value;
        const char *ss = (const char *)sub_tlv->value;
        int cmp = strcmp(ms, ss);
        switch (op) {
        case MATCH_EQ: return cmp == 0;
        case MATCH_NE: return cmp != 0;
        default:       return false;
        }
    }
    case TLV_ROUTER_ID: {
        /* site(2) node(2); a subscription value of 0.0 means "any router",
         * as in the Python RouterIdType. */
        if (msg_tlv->length < 4 || sub_tlv->length < 4) return false;
        bool any = memcmp(sub_tlv->value, "\0\0\0\0", 4) == 0;
        bool eq  = memcmp(msg_tlv->value, sub_tlv->value, 4) == 0;
        switch (op) {
        case MATCH_EQ: return eq || any;
        case MATCH_NE: return !eq && !any;
        default:       return false;
        }
    }
    case TLV_RAW:
    default:
        /* default: EQ = byte-for-byte comparison */
        if (msg_tlv->length != sub_tlv->length) return (op == MATCH_NE);
        int eq = memcmp(msg_tlv->value, sub_tlv->value, sub_tlv->length) == 0;
        return (op == MATCH_EQ) ? eq : !eq;
    }
}

/*
 * Match a subscription's content filter against a message payload.
 *
 * A condition whose meta is 0 (META_NONE) is matched POSITIONALLY: condition N
 * against message field N, exactly as before.  A condition with a non-zero meta
 * is matched by KEY: it is tested against the message field carrying the same
 * (type_id, meta).  Several conditions sharing one (type, meta) therefore AND
 * together against that single field — e.g. a range
 *     Int meta=K >= lo   and   Int meta=K <= hi.
 * Every condition must pass (a single registration is a conjunction).
 *
 * MWORD_IGNORE in a subscription TLV skips that positional slot (always passes).
 * Kept identical to the Python router (umm/router.py).
 */
static bool tlv_content_match(const uint8_t *msg_payload, size_t msg_len,
                               const uint8_t *sub_payload, size_t sub_len)
{
    if (!sub_len) return true;   /* no match criteria → match on mtype/subtype only */

    UMMTLV msg_tlvs[32], sub_tlvs[32];
    int    nm = tlv_decode_all(msg_payload, msg_len, msg_tlvs, 32);
    int    ns = tlv_decode_all(sub_payload, sub_len, sub_tlvs, 32);

    int pos = 0;   /* positional cursor — advances only for meta==0 conditions */
    for (int i = 0; i < ns; i++) {
        if (sub_tlvs[i].type_id == TLV_TERM) break;
        if (sub_tlvs[i].match == MWORD_IGNORE) {
            pos++;                 /* positional wildcard — skip this slot */
            continue;
        }
        if (sub_tlvs[i].meta == META_NONE) {
            /* positional match (unchanged behaviour) */
            if (pos >= nm) return false;
            if (!match_tlv_values(&msg_tlvs[pos], &sub_tlvs[i])) return false;
            pos++;
        } else {
            /* meta-keyed: test against the field with the same (type_id, meta) */
            const UMMTLV *target = NULL;
            for (int j = 0; j < nm; j++) {
                if (msg_tlvs[j].type_id == sub_tlvs[i].type_id &&
                    msg_tlvs[j].meta    == sub_tlvs[i].meta) {
                    target = &msg_tlvs[j];
                    break;
                }
            }
            if (!target || !match_tlv_values(target, &sub_tlvs[i])) return false;
        }
    }
    return true;
}

/* ── attach info ──────────────────────────────────────────────────────────── */

#define MAX_PROCESS_NAME  UMM_MAX_NAME_LEN
#define MAX_QUEUE_MSGS    256

/* Outbound flow control, as the Python router (Volume 2, §5.4). */
#define DEFAULT_MAX_QUEUE      10000   /* messages waiting for one client */
#define DEFAULT_WRITE_TIMEOUT  30.0    /* seconds without reading; 0 = off */
#define READ_BUDGET            (256 * 1024)  /* bytes per client per loop pass */
#define FRAME_HDR              (UMM_FIXED_HEADER_SIZE + TLV_HEADER_SIZE)

/* One encoded message waiting to be written to a client. */
typedef struct OutMsg {
    struct OutMsg *next;
    size_t         len;
    uint8_t        data[];
} OutMsg;

enum { IN_HEADER = 0, IN_BODY };

#define MAX_FACTS     8
#define FACT_KEY_LEN  32
#define FACT_VAL_LEN  128

typedef struct {
    bool     active;
    uint32_t status;           /* EAS_* flags */
    uint32_t attach_flags;
    uint32_t attach_id;
    int32_t  agent_mtype;
    char     process_name[MAX_PROCESS_NAME];
    UMMClient *client;

    /* offline message queue for PERM_KEEP agents */
    uint8_t **queue_msgs;
    size_t   *queue_lens;
    int       queue_head, queue_tail, queue_count;

    /* reg_ids owned by this attach */
    int       reg_ids[UMM_MAX_REGISTRATIONS];
    int       reg_count;

    bool      attached;        /* ATTACH accepted on this connection */
    uint32_t  violations;      /* messages that failed the basic checks */
    uint32_t  denied;          /* messages refused by [permissions] */

    /* Input: a message is assembled as bytes arrive (non-blocking socket). */
    int       in_state;                 /* IN_HEADER / IN_BODY */
    uint8_t   in_hdr[FRAME_HDR];        /* fixed header + TData TLV header */
    size_t    in_have;                  /* bytes of in_hdr or body read */
    UMMHeader in_msg;                   /* decoded header of the message */
    uint32_t  in_len;                   /* TData value length */
    uint32_t  in_padded;                /* bytes to read after the headers */
    uint8_t  *in_body;                  /* reused body buffer */
    size_t    in_cap;

    /* Output: this client's own queue, written as the socket accepts it. */
    OutMsg   *out_head, *out_tail;
    size_t    out_count;
    size_t    out_off;                  /* bytes of out_head already written */
    double    out_progress;             /* last time the queue moved */
    uint32_t  out_dropped;              /* MONITOR: oldest messages dropped */

    bool      closing;                  /* close at the end of this loop pass */
    char      close_reason[96];

    /* How it connected, and facts a link plug-in recorded about it */
    int       via;                      /* VIA_TCP / VIA_LINK / VIA_LINK_CONTROL */
    int       fact_count;
    char      fact_key[MAX_FACTS][FACT_KEY_LEN];
    char      fact_val[MAX_FACTS][FACT_VAL_LEN];
} AttachInfo;

static void attach_enqueue(AttachInfo *a, const uint8_t *buf, size_t len) {
    if (a->queue_count >= MAX_QUEUE_MSGS) return;
    if (!a->queue_msgs) {
        a->queue_msgs = calloc(MAX_QUEUE_MSGS, sizeof(uint8_t *));
        a->queue_lens = calloc(MAX_QUEUE_MSGS, sizeof(size_t));
        if (!a->queue_msgs) return;
    }
    uint8_t *copy = malloc(len);
    if (!copy) return;
    memcpy(copy, buf, len);
    a->queue_msgs[a->queue_tail] = copy;
    a->queue_lens[a->queue_tail] = len;
    a->queue_tail = (a->queue_tail + 1) % MAX_QUEUE_MSGS;
    a->queue_count++;
}

static void out_push(AttachInfo *a, const uint8_t *wire, size_t len);
static void flush_out(AttachInfo *a);
static void client_free_io(AttachInfo *a);

static void attach_flush_queue(AttachInfo *a) {
    if (!a->queue_msgs) {
        a->status &= ~(EAS_OFFLINE | EAS_REATTACH);
        return;
    }
    while (a->queue_count > 0) {
        uint8_t *buf = a->queue_msgs[a->queue_head];
        size_t   len = a->queue_lens[a->queue_head];
        if (a->client && buf)
            out_push(a, buf, len);            /* the backlog bypasses --max-queue */
        free(buf);
        a->queue_msgs[a->queue_head] = NULL;
        a->queue_head = (a->queue_head + 1) % MAX_QUEUE_MSGS;
        a->queue_count--;
    }
    a->status &= ~(EAS_OFFLINE | EAS_REATTACH);
    flush_out(a);
}

static void attach_free_queue(AttachInfo *a) {
    if (!a->queue_msgs) return;
    for (int i = 0; i < MAX_QUEUE_MSGS; i++) {
        free(a->queue_msgs[i]);
        a->queue_msgs[i] = NULL;
    }
    free(a->queue_msgs); a->queue_msgs = NULL;
    free(a->queue_lens); a->queue_lens = NULL;
    a->queue_head = a->queue_tail = a->queue_count = 0;
}

/* ── listener: TCP ────────────────────────────────────────────────────────── */

typedef struct {
    UMMListener base;
    int         server_fd;
    char        host[64];
    uint16_t    port;
    UMMRouter  *router;         /* set on start */
} TCPListener;

static bool tcp_listener_start(UMMListener *l, UMMRouter *r) {
    TCPListener *tl = (TCPListener *)l;
    tl->router = r;

    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return false;

    int opt = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof opt);

    struct sockaddr_in sa = {0};
    sa.sin_family      = AF_INET;
    sa.sin_port        = htons(tl->port ? tl->port : UMM_DEFAULT_PORT);
    if (tl->host[0] && strcmp(tl->host, "0.0.0.0") != 0)
        inet_pton(AF_INET, tl->host, &sa.sin_addr);
    else
        sa.sin_addr.s_addr = INADDR_ANY;

    if (bind(fd, (struct sockaddr *)&sa, sizeof sa) != 0) {
        close(fd); return false;
    }
    if (listen(fd, 32) != 0) {
        close(fd); return false;
    }
    tl->server_fd = fd;
    fprintf(stderr, "[UMMRouter] TCP listener on %s:%u\n",
            tl->host[0] ? tl->host : "*", tl->port ? tl->port : UMM_DEFAULT_PORT);
    return true;
}

static void tcp_listener_stop(UMMListener *l) {
    TCPListener *tl = (TCPListener *)l;
    if (tl->server_fd >= 0) { close(tl->server_fd); tl->server_fd = -1; }
}

static int tcp_listener_accept_fd(UMMListener *l) {
    return ((TCPListener *)l)->server_fd;
}

/* ── per-client wrapper: TCP ──────────────────────────────────────────────── */

typedef struct {
    UMMClient  base;
    int        fd;
    char       peer[64];
} TCPClient;

static int  tcc_fd(UMMClient *c) { return ((TCPClient *)c)->fd; }
static bool tcc_recv(UMMClient *c, uint8_t *buf, size_t len) {
    return fd_recv_exact(((TCPClient *)c)->fd, buf, len);
}
static bool tcc_send(UMMClient *c, const uint8_t *buf, size_t len) {
    return fd_send_exact(((TCPClient *)c)->fd, buf, len);
}
static const char *tcc_peer(UMMClient *c) { return ((TCPClient *)c)->peer; }
static void tcc_destroy(UMMClient *c) {
    TCPClient *tc = (TCPClient *)c;
    if (tc->fd >= 0) { close(tc->fd); tc->fd = -1; }
    free(tc);
}

static UMMClient *tcp_listener_accept(UMMListener *l, UMMRouter *router) {
    TCPListener *tl = (TCPListener *)l;
    struct sockaddr_in sa; socklen_t slen = sizeof sa;
    int fd = accept(tl->server_fd, (struct sockaddr *)&sa, &slen);
    if (fd < 0) return NULL;

    TCPClient *c = calloc(1, sizeof *c);
    if (!c) { close(fd); return NULL; }
    c->base.fd        = tcc_fd;
    c->base.recv      = tcc_recv;
    c->base.send      = tcc_send;
    c->base.peer_addr = tcc_peer;
    c->base.destroy   = tcc_destroy;
    c->fd             = fd;
    snprintf(c->peer, sizeof c->peer, "%s:%u",
             inet_ntoa(sa.sin_addr), ntohs(sa.sin_port));
    (void)router;
    return &c->base;
}

static void tcp_listener_destroy(UMMListener *l) {
    TCPListener *tl = (TCPListener *)l;
    if (tl->server_fd >= 0) close(tl->server_fd);
    free(tl);
}

UMMListener *umm_listener_tcp(const char *host, uint16_t port) {
    TCPListener *l = calloc(1, sizeof *l);
    if (!l) return NULL;
    l->base.name      = "tcp";
    l->base.start     = tcp_listener_start;
    l->base.stop      = tcp_listener_stop;
    l->base.accept_fd = tcp_listener_accept_fd;
    l->base.accept    = tcp_listener_accept;
    l->base.destroy   = tcp_listener_destroy;
    l->server_fd      = -1;
    l->port           = port ? port : UMM_DEFAULT_PORT;
    if (host) snprintf(l->host, sizeof l->host, "%s", host);
    return &l->base;
}

void umm_listener_destroy(UMMListener *l) {
    if (l && l->destroy) l->destroy(l);
}

/* ── listener: UNIX domain socket ────────────────────────────────────────── */

typedef struct {
    UMMListener base;
    int         server_fd;
    char        path[108];
    UMMRouter  *router;
} UnixListener;

static bool unix_listener_start(UMMListener *l, UMMRouter *r) {
    UnixListener *ul = (UnixListener *)l;
    ul->router = r;

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return false;

    unlink(ul->path);   /* remove stale socket */

    struct sockaddr_un sa = {0};
    sa.sun_family = AF_UNIX;
    snprintf(sa.sun_path, sizeof sa.sun_path, "%s", ul->path);

    if (bind(fd, (struct sockaddr *)&sa, sizeof sa) != 0) { close(fd); return false; }
    chmod(ul->path, 0600);                     /* this user only */
    if (listen(fd, 16) != 0) { close(fd); return false; }

    ul->server_fd = fd;
    fprintf(stderr, "[UMMRouter] UNIX listener on %s\n", ul->path);
    return true;
}

static void unix_listener_stop(UMMListener *l) {
    UnixListener *ul = (UnixListener *)l;
    if (ul->server_fd >= 0) { close(ul->server_fd); ul->server_fd = -1; }
}

static int unix_listener_accept_fd(UMMListener *l) {
    return ((UnixListener *)l)->server_fd;
}

typedef struct {
    UMMClient base;
    int       fd;
} UnixClientConn;

static int    ucc_fd(UMMClient *c) { return ((UnixClientConn *)c)->fd; }
static bool   ucc_recv(UMMClient *c, uint8_t *b, size_t n) { return fd_recv_exact(((UnixClientConn *)c)->fd, b, n); }
static bool   ucc_send(UMMClient *c, const uint8_t *b, size_t n) { return fd_send_exact(((UnixClientConn *)c)->fd, b, n); }
static const char *ucc_peer(UMMClient *c) { (void)c; return "unix"; }
static void   ucc_destroy(UMMClient *c) { UnixClientConn *u = (UnixClientConn *)c; if (u->fd>=0) close(u->fd); free(u); }

static UMMClient *unix_listener_accept(UMMListener *l, UMMRouter *router) {
    UnixListener *ul = (UnixListener *)l;
    int fd = accept(ul->server_fd, NULL, NULL);
    if (fd < 0) return NULL;
    UnixClientConn *c = calloc(1, sizeof *c);
    if (!c) { close(fd); return NULL; }
    c->base.fd        = ucc_fd;
    c->base.recv      = ucc_recv;
    c->base.send      = ucc_send;
    c->base.peer_addr = ucc_peer;
    c->base.destroy   = ucc_destroy;
    c->fd             = fd;
    (void)router;
    return &c->base;
}

static void unix_listener_destroy(UMMListener *l) {
    UnixListener *ul = (UnixListener *)l;
    if (ul->server_fd >= 0) { close(ul->server_fd); unlink(ul->path); }
    free(ul);
}

UMMListener *umm_listener_link(const char *path, int via) {
    UMMListener *l = umm_listener_unix(path);
    if (l) {
        l->via  = via;
        l->name = via == VIA_LINK_CONTROL ? "link-control" : "link";
    }
    return l;
}

UMMListener *umm_listener_unix(const char *path) {
    UnixListener *l = calloc(1, sizeof *l);
    if (!l) return NULL;
    l->base.name      = "unix";
    l->base.start     = unix_listener_start;
    l->base.stop      = unix_listener_stop;
    l->base.accept_fd = unix_listener_accept_fd;
    l->base.accept    = unix_listener_accept;
    l->base.destroy   = unix_listener_destroy;
    l->server_fd      = -1;
    if (path) snprintf(l->path, sizeof l->path, "%s", path);
    return &l->base;
}

/* ── router ───────────────────────────────────────────────────────────────── */

#define MAX_LISTENERS   8
#define MAX_CLIENTS     UMM_MAX_ATTACHES
#define MAX_POLL_FDS    (MAX_LISTENERS + MAX_CLIENTS + 4)

/* ── permissions (security stage 3) ──────────────────────────────────────
 * Three tiers, lowest first.  A sender's tier is its "tier" fact, set by a
 * link plug-in after an identity proof; anything else is open.  The rules
 * come from runumm's compiled [permissions] file (--permissions FILE), as
 * umm.core.permissions:  "default TIER" and "MTYPE LO HI TIER" lines.  The
 * most specific rule (narrowest subtype range) wins. */

enum { TIER_OPEN = 0, TIER_AUTHENTICATED = 1, TIER_PRIVILEGED = 2 };
static const char *TIER_NAMES[] = { "open", "authenticated", "privileged" };

typedef struct {
    int32_t  mtype;
    uint32_t lo, hi;
    int      tier;
} PermRule;

static int tier_from_name(const char *s) {
    for (int i = 0; i < 3; i++)
        if (s && strcmp(s, TIER_NAMES[i]) == 0) return i;
    return -1;
}

struct UMMRouter {
    uint32_t   router_id;
    char       name[UMM_MAX_NAME_LEN];
    int32_t    msg_id;      /* router-originated message sequence */
    int        next_attach_id;

    SubTable   subs;
    AttachInfo attaches[MAX_CLIENTS];

    UMMListener *listeners[MAX_LISTENERS];
    int          listener_count;

    volatile bool stopping;

    bool       checks_warn;    /* basic checks: false = enforce, true = warn */
    int        max_queue;      /* messages that may wait for one client */
    double     write_timeout;  /* seconds a client may read nothing; 0 = off */

    /* [permissions] (security stage 3): who may send what.  perm_active is
     * false when nothing is restricted. */
    bool       perm_active;
    int        perm_default;   /* TIER_* */
    PermRule  *perm_rules;
    int        perm_count;

    /* The identities allowed on the protected channel (CHAN_PROTECTED).
     * None unless listed: then, as in Open mode, nobody may use it. */
    char     (*protected_names)[FACT_VAL_LEN];
    int        protected_count;

    /* scratch buffer: the largest message, with its headers */
    uint8_t send_buf[FRAME_HDR + UMM_MAX_MSG_SIZE];
};

UMMRouter *umm_router_create(uint32_t router_id, const char *name) {
    UMMRouter *r = calloc(1, sizeof *r);
    if (!r) return NULL;
    r->router_id    = router_id ? router_id : 1;
    r->msg_id       = 1;
    r->next_attach_id = 1;
    r->max_queue      = DEFAULT_MAX_QUEUE;
    r->write_timeout  = DEFAULT_WRITE_TIMEOUT;
    snprintf(r->name, sizeof r->name, "%s", name ? name : "UMMRouter");
    sub_table_init(&r->subs);
    return r;
}

void umm_router_destroy(UMMRouter *r) {
    if (!r) return;
    free(r->perm_rules);
    free(r->protected_names);
    for (int i = 0; i < r->listener_count; i++) {
        r->listeners[i]->stop(r->listeners[i]);
        umm_listener_destroy(r->listeners[i]);
    }
    for (int i = 0; i < MAX_CLIENTS; i++) {
        if (r->attaches[i].active) {
            if (r->attaches[i].client)
                r->attaches[i].client->destroy(r->attaches[i].client);
            attach_free_queue(&r->attaches[i]);
            client_free_io(&r->attaches[i]);
        }
    }
    sub_table_free(&r->subs);
    free(r);
}

bool umm_router_add_listener(UMMRouter *r, UMMListener *l) {
    if (r->listener_count >= MAX_LISTENERS) return false;
    r->listeners[r->listener_count++] = l;
    return true;
}

uint32_t umm_router_id(const UMMRouter *r)         { return r->router_id; }

void umm_router_set_checks_warn(UMMRouter *r, bool warn) { r->checks_warn = warn; }

bool umm_router_load_permissions(UMMRouter *r, const char *path) {
    FILE *f = fopen(path, "r");
    if (!f) {
        fprintf(stderr, "[UMMRouter] permissions: cannot open %s\n", path);
        return false;
    }
    char line[256];
    int n = 0, def = TIER_OPEN, count = 0, cap = 0;
    PermRule *rules = NULL;
    char (*names)[FACT_VAL_LEN] = NULL;
    int ncount = 0;
    bool ok = true;
    while (fgets(line, sizeof line, f)) {
        n++;
        char *hash = strchr(line, '#');
        if (hash) *hash = '\0';
        char a[32], b[FACT_VAL_LEN], c[32], d[32], extra[2], fmt[48];
        snprintf(fmt, sizeof fmt, "%%31s %%%ds %%31s %%31s %%1s", FACT_VAL_LEN - 1);
        int k = sscanf(line, fmt, a, b, c, d, extra);
        if (k <= 0) continue;
        if (k == 2 && strcmp(a, "default") == 0 && tier_from_name(b) >= 0) {
            def = tier_from_name(b);
        } else if (k == 2 && strcmp(a, "protected") == 0) {
            char (*nn)[FACT_VAL_LEN] = realloc(names, (size_t)(ncount + 1) * sizeof *nn);
            if (!nn) { ok = false; break; }
            names = nn;
            snprintf(names[ncount++], FACT_VAL_LEN, "%s", b);
        } else if (k == 4 && tier_from_name(d) >= 0) {
            if (count == cap) {
                cap = cap ? cap * 2 : 16;
                PermRule *nr = realloc(rules, (size_t)cap * sizeof *nr);
                if (!nr) { ok = false; break; }
                rules = nr;
            }
            rules[count].mtype = (int32_t)strtol(a, NULL, 0);
            rules[count].lo    = (uint32_t)strtoul(b, NULL, 0);
            rules[count].hi    = (uint32_t)strtoul(c, NULL, 0);
            rules[count].tier  = tier_from_name(d);
            count++;
        } else {
            fprintf(stderr, "[UMMRouter] permissions: %s line %d: expected "
                            "'default TIER' or 'MTYPE LO HI TIER'\n", path, n);
            ok = false;
            break;
        }
    }
    fclose(f);
    if (!ok) { free(rules); free(names); return false; }
    free(r->perm_rules);
    free(r->protected_names);
    r->protected_names = names;
    r->protected_count = ncount;
    r->perm_rules   = rules;
    r->perm_count   = count;
    r->perm_default = def;
    r->perm_active  = count > 0 || def != TIER_OPEN;
    fprintf(stderr, "[UMMRouter] permissions: %d rule(s), default %s%s\n",
            count, TIER_NAMES[def], r->perm_active ? "" : " (nothing restricted)");
    return true;
}

/* The tier needed to send (mtype, subtype).  ATTACH, DETACH, REGISTER and
 * UNREGISTER are never refused (as umm.core.permissions.EXEMPT). */
static int perm_required(const UMMRouter *r, int32_t mtype, int32_t subtype) {
    if (mtype == MTYPE_UMM &&
        (subtype == ST_ATTACH || subtype == ST_DETACH ||
         subtype == ST_REGISTER || subtype == ST_UNREGISTER))
        return TIER_OPEN;
    uint32_t st = (uint32_t)subtype;
    const PermRule *best = NULL;
    for (int i = 0; i < r->perm_count; i++) {
        const PermRule *p = &r->perm_rules[i];
        if (p->mtype == mtype && p->lo <= st && st <= p->hi &&
            (!best || (p->hi - p->lo) < (best->hi - best->lo)))
            best = p;
    }
    return best ? best->tier : r->perm_default;
}

static int attach_tier(const AttachInfo *a) {
    /* A link plug-in on the link control socket (this router's user only)
     * is privileged, so a restrictive default never stops it reporting
     * identities or its own events.  As UMMRouter._tier. */
    if (a->via == VIA_LINK_CONTROL) return TIER_PRIVILEGED;
    for (int i = 0; i < a->fact_count; i++)
        if (strcmp(a->fact_key[i], "tier") == 0) {
            int t = tier_from_name(a->fact_val[i]);
            return t < 0 ? TIER_OPEN : t;
        }
    return TIER_OPEN;
}

/* The value of one of a connection's facts, or NULL. */
static const char *attach_fact(const AttachInfo *a, const char *key) {
    for (int i = 0; i < a->fact_count; i++)
        if (strcmp(a->fact_key[i], key) == 0) return a->fact_val[i];
    return NULL;
}

/* Why this connection may not use the protected channel (written to why), or
 * false if it may.  Only an identity proven through a link counts.  relayed:
 * a message a bridge passes on for an open sender is refused too.  As
 * UMMRouter._protected_refusal. */
static bool protected_refused(const UMMRouter *r, const AttachInfo *a, int relayed,
                              char *why, size_t cap) {
    if (r->protected_count == 0) {
        snprintf(why, cap, "this router lets nobody use it (UMM is in Open mode, or "
                           "[permissions] has no protected line)");
        return true;
    }
    const char *name = attach_fact(a, "identity");
    if (!name || !*name) {
        snprintf(why, cap, "this agent has not proved an identity");
        return true;
    }
    bool listed = false;
    for (int i = 0; i < r->protected_count && !listed; i++)
        listed = strcmp(r->protected_names[i], name) == 0;
    if (!listed) {
        snprintf(why, cap, "%.64s is not on the protected line of [permissions]", name);
        return true;
    }
    if (attach_tier(a) == TIER_OPEN || relayed - 1 == TIER_OPEN) {
        snprintf(why, cap, "it was sent by an agent with no identity");
        return true;
    }
    return false;
}

static void protected_text(const UMMRouter *r, const AttachInfo *a, char *out, size_t cap) {
    char why[160];
    if (protected_refused(r, a, 0, why, sizeof why))
        snprintf(out, cap, "protected=no, %s", why);
    else
        snprintf(out, cap, "protected=yes");
}

void umm_router_set_limits(UMMRouter *r, int max_queue, double write_timeout) {
    r->max_queue     = max_queue > 0 ? max_queue : 1;
    r->write_timeout = write_timeout > 0 ? write_timeout : 0;
}
int      umm_router_client_count(const UMMRouter *r) {
    int n = 0;
    for (int i = 0; i < MAX_CLIENTS; i++)
        if (r->attaches[i].active) n++;
    return n;
}

/* ── internal helpers ─────────────────────────────────────────────────────── */

static int alloc_attach(UMMRouter *r, UMMClient *client) {
    for (int i = 0; i < MAX_CLIENTS; i++) {
        if (!r->attaches[i].active) {
            AttachInfo *a = &r->attaches[i];
            memset(a, 0, sizeof *a);
            a->active    = true;
            a->status    = EAS_INUSE;
            a->attach_id = r->next_attach_id++;
            a->client    = client;
            return i;
        }
    }
    return -1;
}

/* ── non-blocking client I/O ──────────────────────────────────────────────
 * Every client socket is non-blocking.  Input is assembled per client as
 * bytes arrive; output goes to the client's own queue and is written as the
 * socket accepts it.  So a client that stops reading, or stops part-way
 * through sending, delays only itself.  As the Python router (§5.4):
 * --max-queue bounds a client's queue (a MONITOR agent then loses its
 * oldest message; anyone else is disconnected) and --write-timeout
 * disconnects a client that reads nothing for that long. */

static double mono_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + ts.tv_nsec / 1e9;
}

static void set_nonblock(int fd) {
    int fl = fcntl(fd, F_GETFL, 0);
    if (fl >= 0) fcntl(fd, F_SETFL, fl | O_NONBLOCK);
}

static void out_push(AttachInfo *a, const uint8_t *wire, size_t len) {
    OutMsg *m = malloc(sizeof *m + len);
    if (!m) return;
    m->next = NULL;
    m->len  = len;
    memcpy(m->data, wire, len);
    if (a->out_tail) a->out_tail->next = m; else a->out_head = m;
    a->out_tail = m;
    if (a->out_count++ == 0) a->out_progress = mono_now();
}

static void out_pop(AttachInfo *a) {
    OutMsg *m = a->out_head;
    if (!m) return;
    a->out_head = m->next;
    if (!a->out_head) a->out_tail = NULL;
    a->out_count--;
    a->out_off = 0;
    free(m);
}

static void client_free_io(AttachInfo *a) {
    while (a->out_head) out_pop(a);
    free(a->in_body);
    a->in_body = NULL;
    a->in_cap = 0;
    a->in_state = IN_HEADER;
    a->in_have = 0;
}

/* Close at the end of this loop pass — never in the middle of delivering a
 * message, so the subscription table is not changed while it is walked. */
static void mark_close(AttachInfo *a, const char *reason) {
    if (a->closing) return;
    a->closing = true;
    snprintf(a->close_reason, sizeof a->close_reason, "%s", reason);
}

/* Write as much of the queue as the socket will take. */
static void flush_out(AttachInfo *a) {
    if (!a->client || a->closing) return;
    int fd = a->client->fd(a->client);
    while (a->out_head) {
        OutMsg *m = a->out_head;
#ifdef MSG_NOSIGNAL
        ssize_t n = send(fd, m->data + a->out_off, m->len - a->out_off, MSG_NOSIGNAL);
#else
        ssize_t n = send(fd, m->data + a->out_off, m->len - a->out_off, 0);
#endif
        if (n > 0) {
            a->out_off += (size_t)n;
            a->out_progress = mono_now();
            if (a->out_off == m->len) out_pop(a);
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            return;
        } else {
            mark_close(a, "write failed");
            return;
        }
    }
}

static void router_deliver(UMMRouter *r, int attach_idx,
                            const uint8_t *wire, size_t wlen)
{
    AttachInfo *a = &r->attaches[attach_idx];
    if (!a->active) return;

    bool online = (a->status & EAS_INUSE) && !(a->status & EAS_OFFLINE);
    if (online && a->client && !a->closing) {
        if ((int)a->out_count >= r->max_queue) {
            if (a->attach_flags & ATTACH_MONITOR) {
                /* Monitors would rather see recent traffic than be cut off.
                 * Drop the oldest whole message (not one half written). */
                if (a->out_off == 0) {
                    out_pop(a);
                } else if (a->out_head->next) {
                    OutMsg *victim = a->out_head->next;
                    a->out_head->next = victim->next;
                    if (a->out_tail == victim) a->out_tail = a->out_head;
                    a->out_count--;
                    free(victim);
                }
                a->out_dropped++;
                if (a->out_dropped == 1 || a->out_dropped % 1000 == 0)
                    fprintf(stderr, "[UMMRouter] Client %u (%s) is not keeping up — "
                                    "%u message(s) dropped so far (MONITOR, queue limit %d)\n",
                            a->attach_id, a->process_name, a->out_dropped, r->max_queue);
            } else {
                char why[96];
                snprintf(why, sizeof why, "outbound queue full (%d messages)", r->max_queue);
                mark_close(a, why);
                out_push(a, wire, wlen);      /* kept with the backlog if permanent */
                return;
            }
        }
        bool was_empty = a->out_count == 0;
        out_push(a, wire, wlen);
        if (was_empty) flush_out(a);          /* usually written at once */
    } else if ((a->attach_flags & ATTACH_PERM_KEEP) && (a->status & EAS_OFFLINE)) {
        attach_enqueue(a, wire, wlen);
    }
}

/* Encode a router-originated message and deliver it to the subscription table. */
static void router_publish(UMMRouter *r,
                            int32_t mtype, int32_t subtype,
                            uint8_t channel, int32_t reg_id,
                            const uint8_t *payload, size_t pay_len)
{
    UMMHeader h;
    umm_header_init(&h, r->router_id, mtype, subtype,
                    0, reg_id, r->msg_id++, channel);

    size_t wlen = umm_msg_encode(r->send_buf, sizeof r->send_buf,
                                 &h, payload, pay_len);
    if (!wlen) return;

    /* route through subscription table */
    /* collect candidates (channel=0 wildcard + exact channel) */
    for (int pass = 0; pass < 2; pass++) {
        if (pass == 0 && CHAN_APART(channel)) continue;
        int ch = (pass == 0) ? 0 : channel;
        unsigned cb = CHAN_BUCKET(ch);

        /* exact mtype + exact subtype */
        for (int mb_pass = 0; mb_pass < 3; mb_pass++) {
            int32_t mt = (mb_pass == 0) ? mtype : 0;
            int32_t st = (mb_pass == 0) ? subtype : 0;

            unsigned mb = MTYPE_BUCKET(mt);
            unsigned sb = SUB_BUCKET(st);

            for (RegEntry *e = r->subs.head[cb][mb][sb]; e; e = e->next) {
                if (e->mtype != mt || e->subtype != st) continue;
                if (e->channel != ch) continue;

                AttachInfo *a = &r->attaches[e->attach_idx];
                if (!a->active) continue;

                /* content match */
                if (!tlv_content_match(payload, pay_len,
                                        e->match_tlvs, e->match_len))
                    continue;

                /* stamp reg_id and deliver */
                h.reg_id = e->reg_id;
                wlen = umm_msg_encode(r->send_buf, sizeof r->send_buf,
                                      &h, payload, pay_len);
                if (wlen) router_deliver(r, e->attach_idx, r->send_buf, wlen);
            }
        }
    }
}

/* Send directly to one client (bypasses subscription lookup). */
static void router_send_to(UMMRouter *r, int attach_idx,
                            int32_t mtype, int32_t subtype, uint8_t channel,
                            int32_t flags, int32_t reg_id,
                            const uint8_t *payload, size_t pay_len)
{
    AttachInfo *a = &r->attaches[attach_idx];
    if (!a->active || !a->client) return;

    UMMHeader h;
    umm_header_init(&h, r->router_id, mtype, subtype,
                    flags, reg_id, r->msg_id++, channel);
    h.attach_router = r->router_id;
    h.attach_id     = a->attach_id;

    size_t wlen = umm_msg_encode(r->send_buf, sizeof r->send_buf,
                                 &h, payload, pay_len);
    if (wlen) router_deliver(r, attach_idx, r->send_buf, wlen);
}

/* ── lifecycle events ─────────────────────────────────────────────────────── */

static void publish_lifecycle(UMMRouter *r, int32_t subtype, int attach_idx) {
    AttachInfo *a = &r->attaches[attach_idx];
    uint8_t pay[128]; size_t plen = 0;
    /* Wire format matches Python router _publish_lifecycle exactly:
     *   TLV_ATTID  (type 12)  router_id(4,NBO) + attach_id(4,NBO)
     *   TLV_INT    (type  2)  agent_mtype
     *   TLV_STRING (type  8)  process_name (null-terminated)
     */
    tlv_encode_attid(pay, sizeof pay, &plen,
                     r->router_id, a->attach_id);
    tlv_encode_int(pay, sizeof pay, &plen, a->agent_mtype, MWORD_NONE, META_NONE);
    tlv_encode_string(pay, sizeof pay, &plen, a->process_name, MWORD_NONE, META_NONE);
    router_publish(r, MTYPE_UMM, subtype, CHAN_APP, 0, pay, plen);
}

/* ── INIT ─────────────────────────────────────────────────────────────────── */

static void send_init(UMMRouter *r, int attach_idx) {
    uint8_t pay[32]; size_t plen = 0;
    tlv_encode_attid(pay, sizeof pay, &plen,
                     r->router_id, r->attaches[attach_idx].attach_id);
    router_send_to(r, attach_idx, MTYPE_UMM, ST_INIT,
                   CHAN_APP, 0, 0, pay, plen);
}

/* ── message dispatch ─────────────────────────────────────────────────────── */

static void handle_attach(UMMRouter *r, int attach_idx, const UMMHeader *hdr,
                           const uint8_t *payload, size_t pay_len)
{
    AttachInfo *a = &r->attaches[attach_idx];
    if (a->attached) {
        /* A connection attaches once.  A repeat would reset its flags and
         * publish a spurious AGENT_ATTACHED; ignore it. */
        fprintf(stderr, "[UMMRouter] Client %u sent ATTACH again — ignored\n",
                a->attach_id);
        return;
    }
    /* The version, A.B.C: A is the message format (the 'C' byte — a different
     * format cannot be read, so the reader has already refused it); B and C
     * are major and minor changes, which attach.  A different B is reported
     * to the agent (SysInfo), a different C only logged (as the Python router). */
    if (hdr->major != UMM_VERSION_MAJOR) {
        char text[160];
        snprintf(text, sizeof text, "this router speaks UMM %u.%u, you speak %u.%u: "
                 "messages new in either may not be understood",
                 UMM_VERSION_MAJOR, UMM_VERSION_MINOR, hdr->major, hdr->minor);
        fprintf(stderr, "[UMMRouter] Client %u: %s\n", a->attach_id, text);
        uint8_t pay[200]; size_t plen = 0;
        tlv_encode_string(pay, sizeof pay, &plen, text, MWORD_NONE, META_NONE);
        router_send_to(r, attach_idx, MTYPE_UMM, ST_SYS_INFO, CHAN_APP, 0, 0, pay, plen);
    } else if (hdr->minor != UMM_VERSION_MINOR) {
        fprintf(stderr, "[UMMRouter] Client %u speaks UMM %u.%u (this router %u.%u)\n",
                a->attach_id, hdr->major, hdr->minor, UMM_VERSION_MAJOR, UMM_VERSION_MINOR);
    }
    a->attached     = true;
    a->attach_flags = (uint32_t)hdr->flags;

    /* decode LogId TLV and optional Int(agent_mtype) */
    UMMTLV tlvs[8];
    int n = tlv_decode_all(payload, pay_len, tlvs, 8);
    for (int i = 0; i < n; i++) {
        if (tlvs[i].type_id == TLV_LOGID && tlvs[i].length > 0) {
            /* first null-terminated string is process_name */
            size_t copy = tlvs[i].length < UMM_MAX_NAME_LEN - 1
                         ? tlvs[i].length : UMM_MAX_NAME_LEN - 1;
            memcpy(a->process_name, tlvs[i].value, copy);
            a->process_name[copy] = '\0';
            /* strip at first null terminator */
            char *nul = memchr(a->process_name, '\0', copy);
            if (nul) *nul = '\0';
        } else if (tlvs[i].type_id == TLV_INT) {
            int32_t v;
            if (tlv_get_int(&tlvs[i], &v)) a->agent_mtype = v;
        }
    }

    /* check for permanent re-attach */
    uint32_t conf_flag = ATTACH_CONF_NORMAL;
    bool is_reattach   = false;

    if (a->attach_flags & ATTACH_PERM_KEEP) {
        /* search for an offline permanent agent with the same process name */
        for (int i = 0; i < MAX_CLIENTS; i++) {
            if (i == attach_idx) continue;
            AttachInfo *old = &r->attaches[i];
            if (!old->active) continue;
            if (!(old->attach_flags & ATTACH_PERM_KEEP)) continue;
            if (!(old->status & EAS_OFFLINE)) continue;
            if (strcmp(old->process_name, a->process_name) != 0) continue;
            /* its place is for the same identity only */
            const char *was = attach_fact(old, "identity"), *is = attach_fact(a, "identity");
            if (strcmp(was ? was : "", is ? is : "") != 0) continue;

            /* migrate: transfer client from temp slot to old slot */
            if (old->client) old->client->destroy(old->client);
            old->client       = a->client;
            old->attach_flags = a->attach_flags;
            old->agent_mtype  = a->agent_mtype;
            /* what is known of this connection, not of the last one */
            old->via          = a->via;
            old->fact_count   = a->fact_count;
            memcpy(old->fact_key, a->fact_key, sizeof old->fact_key);
            memcpy(old->fact_val, a->fact_val, sizeof old->fact_val);
            memcpy(old->process_name, a->process_name, UMM_MAX_NAME_LEN);
            old->status       = EAS_INUSE | EAS_RUNNING | EAS_REATTACH;
            old->attached     = true;

            /* the connection's queue and input buffer move with it */
            client_free_io(old);
            old->out_head = a->out_head;  old->out_tail = a->out_tail;
            old->out_count = a->out_count; old->out_off = a->out_off;
            old->out_progress = a->out_progress;
            old->in_body = a->in_body;    old->in_cap = a->in_cap;
            old->in_state = IN_HEADER;    old->in_have = 0;
            old->closing = false;
            a->out_head = a->out_tail = NULL; a->out_count = 0; a->out_off = 0;
            a->in_body = NULL; a->in_cap = 0;

            /* free the temp slot */
            a->active    = false;
            a->client    = NULL;
            attach_idx   = i;
            a            = &r->attaches[i];
            conf_flag    = ATTACH_CONF_PERM_REATT;
            is_reattach  = true;
            break;
        }
        if (!is_reattach) {
            conf_flag = ATTACH_CONF_PERM_NEW;
            a->status = EAS_INUSE | EAS_RUNNING;
        }
    }

    /* send ATTACH_CONFIRM */
    uint8_t pay[320]; size_t plen = 0;
    char answer[200];
    protected_text(r, a, answer, sizeof answer);
    tlv_encode_attid(pay, sizeof pay, &plen,
                     r->router_id, a->attach_id);
    tlv_encode_int(pay, sizeof pay, &plen, (int32_t)conf_flag, MWORD_NONE, META_NONE);
    tlv_encode_string(pay, sizeof pay, &plen, answer, MWORD_NONE, META_NONE);
    router_send_to(r, attach_idx, MTYPE_UMM, ST_ATTACH_CONFIRM,
                   CHAN_APP, (int32_t)conf_flag, 0, pay, plen);

    if (is_reattach)
        attach_flush_queue(a);

    int32_t lifecycle = is_reattach ? ST_AGENT_REATTACHED : ST_AGENT_ATTACHED;
    publish_lifecycle(r, lifecycle, attach_idx);

    fprintf(stderr, "[UMMRouter] Attach confirmed: id=%u name='%s' flags=0x%x\n",
            a->attach_id, a->process_name, a->attach_flags);
}

static void handle_register(UMMRouter *r, int attach_idx, const UMMHeader *hdr,
                             const uint8_t *payload, size_t pay_len)
{
    AttachInfo *a = &r->attaches[attach_idx];
    if (!a->active) return;

    /* skip re-registrations on re-attach */
    if (a->status & EAS_REATTACH) {
        if (hdr->flags & REQ_LAST_REQUEST)
            attach_flush_queue(a);
        return;
    }

    int reg_id = hdr->reg_id;
    if (reg_id <= 0 || reg_id >= UMM_MAX_REGISTRATIONS) return;

    /* decode subscription spec from TLV_SUBSPEC in payload */
    int32_t  sub_mtype = 0, sub_subtype = 0;
    const uint8_t *match_bytes = NULL;
    size_t   match_len  = 0;

    UMMTLV tlvs[8];
    int n = tlv_decode_all(payload, pay_len, tlvs, 8);
    for (int i = 0; i < n; i++) {
        if (tlvs[i].type_id == TLV_SUBSPEC && tlvs[i].length >= 8) {
            int32_t t;
            memcpy(&t, tlvs[i].value,     4); sub_mtype   = (int32_t)ntohl((uint32_t)t);
            memcpy(&t, tlvs[i].value + 4, 4); sub_subtype = (int32_t)ntohl((uint32_t)t);
            match_bytes = tlvs[i].value + 8;
            match_len   = tlvs[i].length - 8;
            break;
        }
    }

    /* A REGISTER repeating a registration number this agent already holds is
     * a re-send (a permanent agent re-attaching sends its registrations
     * again): ignored if unchanged, replacing the old one if its criteria
     * differ.  A new number is always a subscription of its own, even with
     * the same criteria as another of the agent's: each gets its own copy.
     * As the Python router. */
    bool known = false;
    for (int i = 0; i < a->reg_count; i++)
        if (a->reg_ids[i] == reg_id) { known = true; break; }
    if (known) {
        bool same = false;
        for (RegEntry *q = r->subs.head[CHAN_BUCKET(hdr->channel)][MTYPE_BUCKET(sub_mtype)]
                                       [SUB_BUCKET(sub_subtype)]; q; q = q->next) {
            size_t ml = match_len < sizeof q->match_tlvs ? match_len : sizeof q->match_tlvs;
            if (q->attach_idx == attach_idx && q->reg_id == reg_id &&
                q->channel == hdr->channel && q->mtype == sub_mtype &&
                q->subtype == sub_subtype && q->match_len == ml &&
                (ml == 0 || memcmp(q->match_tlvs, match_bytes, ml) == 0)) {
                same = true;
                break;
            }
        }
        if (same) {
            if (hdr->flags & REQ_LAST_REQUEST) attach_flush_queue(a);
            return;
        }
        sub_table_remove(&r->subs, attach_idx, reg_id);     /* same number, new criteria */
    }

    /* build and store the reg entry */
    RegEntry *e = calloc(1, sizeof *e);
    if (!e) return;
    e->reg_id     = reg_id;
    e->attach_idx = attach_idx;
    e->mtype      = sub_mtype;
    e->subtype    = sub_subtype;
    e->channel    = hdr->channel;
    e->flags      = (uint32_t)hdr->flags;
    if (match_len && match_bytes) {
        size_t copy = match_len < sizeof e->match_tlvs ? match_len : sizeof e->match_tlvs;
        memcpy(e->match_tlvs, match_bytes, copy);
        e->match_len = copy;
    }

    sub_table_add(&r->subs, e);

    if (!known && a->reg_count < UMM_MAX_REGISTRATIONS)
        a->reg_ids[a->reg_count++] = reg_id;

    if (hdr->flags & REQ_LAST_REQUEST)
        attach_flush_queue(a);
}

static void handle_unregister(UMMRouter *r, int attach_idx, const UMMHeader *hdr)
{
    sub_table_remove(&r->subs, attach_idx, hdr->reg_id);
    /* remove from attach's reg_id list */
    AttachInfo *a = &r->attaches[attach_idx];
    for (int i = 0; i < a->reg_count; i++) {
        if (a->reg_ids[i] == hdr->reg_id) {
            a->reg_ids[i] = a->reg_ids[--a->reg_count];
            break;
        }
    }
}

static void handle_detach(UMMRouter *r, int attach_idx) {
    AttachInfo *a = &r->attaches[attach_idx];
    if (!a->active) return;
    a->status |= EAS_DETACHED;
    publish_lifecycle(r, ST_AGENT_DETACHED, attach_idx);
    sub_table_remove_all(&r->subs, attach_idx);
    if (a->client) { a->client->destroy(a->client); a->client = NULL; }
    attach_free_queue(a);
    client_free_io(a);
    a->active = false;
    fprintf(stderr, "[UMMRouter] Detached: id=%u name='%s'\n",
            a->attach_id, a->process_name);
}

static size_t json_escape(char *out, size_t cap, const char *in);

static const char *via_name(int via) {
    return via == VIA_LINK ? "link" : via == VIA_LINK_CONTROL ? "link-control" : "tcp";
}

/* ── ATTACH_FACTS ─────────────────────────────────────────────────────────
 * A link plug-in records facts about a device it relays: AttId(device) then
 * Char("key=value") per fact.  Accepted only from the link control socket,
 * and only about a device that arrived on the link socket — so neither an
 * ordinary agent nor a relayed device can set facts.  A key replaces its
 * earlier value; an empty value removes it.  Announced as AGENT_FACTS with
 * the device's full set, keys in order.  As UMMRouter._svc_attach_facts. */

static void send_denied(UMMRouter *r, int attach_idx, const char *text) {
    uint8_t pay[256]; size_t plen = 0;
    tlv_encode_string(pay, sizeof pay, &plen, text, MWORD_NONE, META_NONE);
    router_send_to(r, attach_idx, MTYPE_UMM, ST_SYS_DENIED, CHAN_APP, 0, 0, pay, plen);
}

/* Copy src into dst[size], cutting it short if it is too long. (snprintf
 * with "%s" does the same, but gcc warns that it may truncate.) */
static void copy_cut(char *dst, size_t size, const char *src) {
    size_t n = 0;
    while (n + 1 < size && src[n]) n++;
    memcpy(dst, src, n);
    dst[n] = '\0';
}

static void set_fact(AttachInfo *a, const char *key, const char *val) {
    int i;
    for (i = 0; i < a->fact_count; i++)
        if (strcmp(a->fact_key[i], key) == 0) break;
    if (i < a->fact_count) {                      /* existing key */
        if (!*val) {                              /* remove it */
            for (int j = i; j + 1 < a->fact_count; j++) {
                memcpy(a->fact_key[j], a->fact_key[j + 1], FACT_KEY_LEN);
                memcpy(a->fact_val[j], a->fact_val[j + 1], FACT_VAL_LEN);
            }
            a->fact_count--;
        } else {
            copy_cut(a->fact_val[i], FACT_VAL_LEN, val);
        }
        return;
    }
    if (!*val || a->fact_count >= MAX_FACTS) return;
    /* insert keeping keys sorted, so AGENT_FACTS lists them in order */
    int at = a->fact_count;
    while (at > 0 && strcmp(a->fact_key[at - 1], key) > 0) {
        memcpy(a->fact_key[at], a->fact_key[at - 1], FACT_KEY_LEN);
        memcpy(a->fact_val[at], a->fact_val[at - 1], FACT_VAL_LEN);
        at--;
    }
    copy_cut(a->fact_key[at], FACT_KEY_LEN, key);
    copy_cut(a->fact_val[at], FACT_VAL_LEN, val);
    a->fact_count++;
}

static void handle_attach_facts(UMMRouter *r, int attach_idx,
                                const uint8_t *payload, size_t pay_len) {
    AttachInfo *sender = &r->attaches[attach_idx];
    if (sender->via != VIA_LINK_CONTROL) {
        fprintf(stderr, "[UMMRouter] ATTACH_FACTS from attach %u refused: not a link "
                        "plug-in (only the link control socket may set facts)\n",
                sender->attach_id);
        send_denied(r, attach_idx, "AttachFacts is accepted only from a link plug-in");
        return;
    }
    UMMTLV tlvs[MAX_FACTS + 2];
    int n = tlv_decode_all(payload, pay_len, tlvs, MAX_FACTS + 2);
    uint32_t target = 0; bool have_target = false;
    for (int i = 0; i < n; i++)
        if (tlvs[i].type_id == TLV_ATTID && tlvs[i].length >= 8 && !have_target) {
            uint32_t v; memcpy(&v, tlvs[i].value + 4, 4);
            target = ntohl(v); have_target = true;
        }
    AttachInfo *dev = NULL;
    for (int i = 0; have_target && i < MAX_CLIENTS; i++)
        if (r->attaches[i].active && r->attaches[i].attach_id == target) {
            dev = &r->attaches[i]; break;
        }
    if (!dev || dev->via != VIA_LINK) {
        char text[128];
        snprintf(text, sizeof text, "attach %u did not arrive through a link plug-in", target);
        fprintf(stderr, "[UMMRouter] ATTACH_FACTS from attach %u refused: %s\n",
                sender->attach_id, text);
        send_denied(r, attach_idx, text);
        return;
    }
    char was[200], now[200];
    protected_text(r, dev, was, sizeof was);
    for (int i = 0; i < n; i++) {
        if (tlvs[i].type_id != TLV_STRING) continue;
        char text[FACT_KEY_LEN + FACT_VAL_LEN + 2];
        if (!tlv_get_string(&tlvs[i], text, sizeof text)) continue;
        char *eq = strchr(text, '=');
        if (!eq || eq == text) continue;
        *eq = '\0';
        if (strlen(text) >= FACT_KEY_LEN) continue;
        set_fact(dev, text, eq + 1);
    }
    protected_text(r, dev, now, sizeof now);
    if (dev->attached && strcmp(was, now) != 0) {     /* told at attach, and changed since */
        uint8_t note[240]; size_t nlen = 0;
        tlv_encode_string(note, sizeof note, &nlen, now, MWORD_NONE, META_NONE);
        router_send_to(r, (int)(dev - r->attaches), MTYPE_UMM, ST_PROTECTED_ACCESS,
                       CHAN_APP, 0, 0, note, nlen);
    }
    uint8_t pay[16 + MAX_FACTS * (16 + FACT_KEY_LEN + FACT_VAL_LEN + 8)]; size_t plen = 0;
    tlv_encode_attid(pay, sizeof pay, &plen, r->router_id, dev->attach_id);
    for (int i = 0; i < dev->fact_count; i++) {
        char kv[FACT_KEY_LEN + FACT_VAL_LEN + 2];
        snprintf(kv, sizeof kv, "%s=%s", dev->fact_key[i], dev->fact_val[i]);
        tlv_encode_string(pay, sizeof pay, &plen, kv, MWORD_NONE, META_NONE);
    }
    fprintf(stderr, "[UMMRouter] Facts for attach %u: %d set\n", dev->attach_id, dev->fact_count);
    router_publish(r, MTYPE_UMM, ST_AGENT_FACTS, CHAN_APP, 0, pay, plen);
}

/* ── LIST_AGENTS ──────────────────────────────────────────────────────────
 * As the Python router: each agent with how it connected ("via") and any
 * facts a link plug-in recorded.  The reply must fit one message; agents
 * that would not fit are left out rather than overrunning the buffer. */

static void handle_list_agents(UMMRouter *r, int attach_idx, uint8_t channel) {
    (void)attach_idx;
    enum { JSON_CAP = UMM_MAX_BUFF_SIZE - 256 };
    char *json = malloc(JSON_CAP);
    if (!json) return;
    size_t pos = 0;
    char   esc[2 * FACT_VAL_LEN + 8], esc2[2 * MAX_PROCESS_NAME + 8];

#define JPUT(...) do { int _n = snprintf(json + pos, JSON_CAP - pos, __VA_ARGS__); \
                       if (_n > 0) pos += (size_t)_n < JSON_CAP - pos ? (size_t)_n : JSON_CAP - pos - 1; } while (0)

    json_escape(esc2, sizeof esc2, r->name);
    JPUT("{\"router_id\":%u,\"router_name\":\"%s\",\"agents\":[", r->router_id, esc2);
    JPUT("{\"attach_id\":0,\"name\":\"%s\",\"mtype\":1,\"online\":true}", esc2);

    for (int i = 0; i < MAX_CLIENTS; i++) {
        AttachInfo *a = &r->attaches[i];
        if (!a->active) continue;
        bool online = (a->status & EAS_INUSE) && !(a->status & EAS_OFFLINE);
        if (!online) continue;
        if (pos + 64 + (size_t)a->fact_count * (2 * (FACT_KEY_LEN + FACT_VAL_LEN) + 8)
                + sizeof esc2 > JSON_CAP - 4)
            break;                                    /* no room: stop, keep JSON valid */
        json_escape(esc2, sizeof esc2, a->process_name);
        JPUT(",{\"attach_id\":%u,\"name\":\"%s\",\"mtype\":%d,\"online\":true,"
             "\"via\":\"%s\",\"facts\":{",
             a->attach_id, esc2, a->agent_mtype, via_name(a->via));
        for (int f = 0; f < a->fact_count; f++) {
            json_escape(esc, sizeof esc, a->fact_val[f]);
            json_escape(esc2, sizeof esc2, a->fact_key[f]);
            JPUT("%s\"%s\":\"%s\"", f ? "," : "", esc2, esc);
        }
        JPUT("}}");
    }
    JPUT("]}");
#undef JPUT

    uint8_t *pay = malloc(JSON_CAP + 64);
    if (pay) {
        size_t plen = 0;
        tlv_encode_string(pay, JSON_CAP + 64, &plen, json, MWORD_NONE, META_NONE);
        router_publish(r, MTYPE_UMM, ST_LIST_AGENTS_RESPONSE,
                       channel ? channel : CHAN_APP, 0, pay, plen);   /* reply where asked */
        free(pay);
    }
    free(json);
}

/* ── LIST_SUBS ────────────────────────────────────────────────────────────
 * Subscription table as JSON, field-for-field the same as the Python
 * router's _svc_list_subs.  An Int(attach_id) in the request limits the reply
 * to that agent and is echoed as a top-level "attach_id".  The reply must fit
 * a C agent's buffer (UMM_MAX_BUFF_SIZE); if the full table does not, it is cut short
 * and marked "truncated": true — filter by agent to stay small. */

static size_t json_escape(char *out, size_t cap, const char *in) {
    size_t n = 0;
    for (; *in && n + 7 < cap; in++) {
        unsigned char c = (unsigned char)*in;
        if (c == '"' || c == '\\') { out[n++] = '\\'; out[n++] = (char)c; }
        else if (c < 0x20)         n += (size_t)snprintf(out + n, cap - n, "\\u%04x", c);
        else                       out[n++] = (char)c;
    }
    out[n] = '\0';
    return n;
}

static void handle_list_subs(UMMRouter *r, const uint8_t *payload, size_t pay_len,
                             uint8_t channel) {
    bool     filtered = false;
    uint32_t only     = 0;
    UMMTLV   tlvs[8];
    int n = tlv_decode_all(payload, pay_len, tlvs, 8);
    for (int i = 0; i < n; i++) {
        int32_t v;
        if (tlvs[i].type_id == TLV_INT && tlv_get_int(&tlvs[i], &v)) {
            filtered = true; only = (uint32_t)v; break;
        }
    }

    /* JSON must leave room for the message and TLV headers in send_buf */
    enum { JSON_CAP = UMM_MAX_BUFF_SIZE - 256 };
    char  *json = malloc(JSON_CAP);
    if (!json) return;
    size_t pos  = 0;
    bool   first = true, truncated = false;

    pos += (size_t)snprintf(json, JSON_CAP,
                            "{\"router_id\": %u, \"subscriptions\": [", r->router_id);

    /* One pass over the table collects the entries; then sort by
     * (attach_id, reg_id) to match the Python router's order. */
    size_t cap = 64, cnt = 0;
    const RegEntry **list = malloc(cap * sizeof *list);
    if (!list) { free(json); return; }
    for (int c = 0; c < CHAN_BUCKETS; c++)
        for (int m = 0; m < MTYPE_BUCKETS; m++)
            for (int sb = 0; sb < SUB_BUCKETS; sb++)
                for (const RegEntry *q = r->subs.head[c][m][sb]; q; q = q->next) {
                    const AttachInfo *qa = &r->attaches[q->attach_idx];
                    if (!qa->active) continue;
                    if (filtered && qa->attach_id != only) continue;
                    if (cnt == cap) {
                        const RegEntry **bigger = realloc(list, 2 * cap * sizeof *list);
                        if (!bigger) break;
                        list = bigger; cap *= 2;
                    }
                    list[cnt++] = q;
                }
    for (size_t x = 1; x < cnt; x++)
        for (size_t y = x; y > 0; y--) {
            const RegEntry *p0 = list[y-1], *p1 = list[y];
            uint32_t a0 = r->attaches[p0->attach_idx].attach_id;
            uint32_t a1 = r->attaches[p1->attach_idx].attach_id;
            if (a0 < a1 || (a0 == a1 && p0->reg_id <= p1->reg_id)) break;
            list[y-1] = p1; list[y] = p0;
        }

    for (size_t k = 0; k < cnt; k++) {
        const RegEntry   *e = list[k];
        const AttachInfo *a = &r->attaches[e->attach_idx];

        char name[2 * MAX_PROCESS_NAME + 16];
        if (a->process_name[0]) json_escape(name, sizeof name, a->process_name);
        else snprintf(name, sizeof name, "agent%u", a->attach_id);

        char hex[2 * sizeof e->match_tlvs + 1];
        for (size_t b = 0; b < e->match_len; b++)
            snprintf(hex + 2 * b, 3, "%02x", e->match_tlvs[b]);
        hex[2 * e->match_len] = '\0';

        char item[sizeof hex + sizeof name + 256];
        int len = snprintf(item, sizeof item,
            "%s{\"reg_id\": %d, \"attach_id\": %u, \"agent_name\": \"%s\", "
            "\"agent_mtype\": %d, \"channel\": %d, \"mtype\": %d, "
            "\"subtype\": %d, \"match_hex\": \"%s\"}",
            first ? "" : ", ", e->reg_id, a->attach_id, name,
            a->agent_mtype, e->channel, e->mtype, e->subtype, hex);
        if (len < 0 || pos + (size_t)len + 64 >= JSON_CAP) { truncated = true; break; }
        memcpy(json + pos, item, (size_t)len);
        pos += (size_t)len;
        first = false;
    }
    free(list);

    pos += (size_t)snprintf(json + pos, JSON_CAP - pos, "]");
    if (filtered)
        pos += (size_t)snprintf(json + pos, JSON_CAP - pos, ", \"attach_id\": %u", only);
    if (truncated)
        pos += (size_t)snprintf(json + pos, JSON_CAP - pos, ", \"truncated\": true");
    pos += (size_t)snprintf(json + pos, JSON_CAP - pos, "}");

    uint8_t *pay = malloc(JSON_CAP + 64);
    size_t   plen = 0;
    if (pay && tlv_encode(pay, JSON_CAP + 64, &plen, TLV_JSON, MWORD_NONE, META_NONE,
                          (const uint8_t *)json, (uint32_t)(pos + 1)))
        router_publish(r, MTYPE_UMM, ST_LIST_SUBS_RESPONSE,
                       channel ? channel : CHAN_APP, 0, pay, plen);   /* reply where asked */
    free(pay);
    free(json);
}

/* ── CAPABILITY and VERSION ─────────────────────────────────────────────────
 * The router's own capability reply, in the same JSON shape as the Python
 * router's and every agent's (umm/capability.py).  The subtype table is the
 * Python router's wording for the messages this router implements. */

/* GENERATED by umm-c/gen_capability.py — do not edit by hand */
static const char *const ROUTER_SUBTYPES_JSON[] = {
    "[{\"subtype\": 0, \"name\": \"Init\", \"description\": \"Sent once when a connection opens, before Attach.\", ",
    "\"direction\": \"out\", \"input_tlvs\": [], \"output_tlvs\": [{\"type_id\": 12, \"name\": \"attach_id\", \"descript",
    "ion\": \"The attach id assigned to this connection.\", \"required\": true, \"repeated\": false, \"unit\": \"\",",
    " \"operators\": [], \"notes\": \"\"}], \"response_subtype\": null, \"responds_to\": null, \"notes\": \"\"}, {\"subt",
    "ype\": 1, \"name\": \"Attach\", \"description\": \"Join the bus. Must be the first message on a connection; ",
    "header flags carry the attach flags. A repeat on the same connection is ignored.\", \"direction\": \"in\"",
    ", \"input_tlvs\": [{\"type_id\": 15, \"name\": \"login\", \"description\": \"Process name, login and password, ",
    "null-separated.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"",
    "type_id\": 2, \"name\": \"agent_mtype\", \"description\": \"The agent's primary mtype.\", \"required\": false, ",
    "\"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"output_tlvs\": [], \"response_subtype\"",
    ": 2, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 2, \"name\": \"AttachConfirm\", \"description\": \"Atta",
    "ch accepted.\", \"direction\": \"out\", \"input_tlvs\": [], \"output_tlvs\": [{\"type_id\": 12, \"name\": \"attach",
    "_id\", \"description\": \"The attach id assigned.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"op",
    "erators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"confirm_flag\", \"description\": \"Attach-confirm fl",
    "ag (also in the header flags).\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"",
    "notes\": \"\"}], \"response_subtype\": null, \"responds_to\": 1, \"notes\": \"\"}, {\"subtype\": 3, \"name\": \"Deta",
    "ch\", \"description\": \"Leave the bus; the router releases the subscriptions.\", \"direction\": \"in\", \"inp",
    "ut_tlvs\": [], \"output_tlvs\": [], \"response_subtype\": null, \"responds_to\": null, \"notes\": \"\"}, {\"subt",
    "ype\": 4, \"name\": \"Register\", \"description\": \"Add a subscription. The header channel is the subscript",
    "ion channel (0 = all) and the header reg_id names it. Recognised on any channel.\", \"direction\": \"in\"",
    ", \"input_tlvs\": [{\"type_id\": 19, \"name\": \"subscription\", \"description\": \"mtype, subtype and optional",
    " match criteria.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], ",
    "\"output_tlvs\": [], \"response_subtype\": null, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 5, \"name",
    "\": \"Unregister\", \"description\": \"Remove the subscription named by the header reg_id. Recognised on a",
    "ny channel.\", \"direction\": \"in\", \"input_tlvs\": [], \"output_tlvs\": [], \"response_subtype\": null, \"res",
    "ponds_to\": null, \"notes\": \"\"}, {\"subtype\": 7, \"name\": \"AgentAttached\", \"description\": \"Published on ",
    "the app bus when an agent joins.\", \"direction\": \"out\", \"input_tlvs\": [], \"output_tlvs\": [{\"type_id\":",
    " 12, \"name\": \"attach_id\", \"description\": \"The agent's attach id.\", \"required\": true, \"repeated\": fal",
    "se, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"agent_mtype\", \"description\": ",
    "\"The agent's primary mtype (0 if unknown).\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"opera",
    "tors\": [], \"notes\": \"\"}, {\"type_id\": 8, \"name\": \"process_name\", \"description\": \"The agent's process ",
    "name.\", \"required\": false, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"response_",
    "subtype\": null, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 8, \"name\": \"AgentDetached\", \"descript",
    "ion\": \"Published on the app bus when an agent leaves.\", \"direction\": \"out\", \"input_tlvs\": [], \"outpu",
    "t_tlvs\": [{\"type_id\": 12, \"name\": \"attach_id\", \"description\": \"The agent's attach id.\", \"required\": ",
    "true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"agent_mt",
    "ype\", \"description\": \"The agent's primary mtype (0 if unknown).\", \"required\": true, \"repeated\": fals",
    "e, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 8, \"name\": \"process_name\", \"description\": ",
    "\"The agent's process name.\", \"required\": false, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"not",
    "es\": \"\"}], \"response_subtype\": null, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 9, \"name\": \"Agen",
    "tReattached\", \"description\": \"Published on the app bus when a permanent agent reconnects.\", \"directi",
    "on\": \"out\", \"input_tlvs\": [], \"output_tlvs\": [{\"type_id\": 12, \"name\": \"attach_id\", \"description\": \"T",
    "he agent's attach id.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"",
    "\"}, {\"type_id\": 2, \"name\": \"agent_mtype\", \"description\": \"The agent's primary mtype (0 if unknown).\"",
    ", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 8, \"na",
    "me\": \"process_name\", \"description\": \"The agent's process name.\", \"required\": false, \"repeated\": fals",
    "e, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"response_subtype\": null, \"responds_to\": null, \"notes",
    "\": \"\"}, {\"subtype\": 51, \"name\": \"CapabilityQuery\", \"description\": \"Ask for capability descriptors: I",
    "nt(mtype) for one agent type, no payload for every agent.\", \"direction\": \"in\", \"input_tlvs\": [{\"type",
    "_id\": 2, \"name\": \"mtype\", \"description\": \"Target mtype (omit to ask every agent).\", \"required\": fals",
    "e, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"output_tlvs\": [], \"response_subty",
    "pe\": 52, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 52, \"name\": \"CapabilityResponse\", \"descripti",
    "on\": \"A capability descriptor, on the META channel.\", \"direction\": \"out\", \"input_tlvs\": [], \"output_",
    "tlvs\": [{\"type_id\": 2, \"name\": \"mtype\", \"description\": \"The responding agent type.\", \"required\": tru",
    "e, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 8, \"name\": \"capability\"",
    ", \"description\": \"JSON capability descriptor.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"op",
    "erators\": [], \"notes\": \"\"}], \"response_subtype\": null, \"responds_to\": 51, \"notes\": \"\"}, {\"subtype\": ",
    "53, \"name\": \"VersionRequest\", \"description\": \"Ask for the router's version.\", \"direction\": \"in\", \"in",
    "put_tlvs\": [], \"output_tlvs\": [], \"response_subtype\": 54, \"responds_to\": null, \"notes\": \"\"}, {\"subty",
    "pe\": 54, \"name\": \"VersionResponse\", \"description\": \"The router's version.\", \"direction\": \"out\", \"inp",
    "ut_tlvs\": [], \"output_tlvs\": [{\"type_id\": 2, \"name\": \"mtype\", \"description\": \"Always 1 (the router).",
    "\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 16, \"",
    "name\": \"request\", \"description\": \"Correlates the reply with the request.\", \"required\": true, \"repeat",
    "ed\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 8, \"name\": \"version\", \"descriptio",
    "n\": \"JSON version document.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"not",
    "es\": \"\"}], \"response_subtype\": null, \"responds_to\": 53, \"notes\": \"\"}, {\"subtype\": 60, \"name\": \"Prote",
    "ctedAccess\", \"description\": \"Whether an agent may use the protected channel (9), sent to it alone if",
    " the answer given in AttachConfirm changes.\", \"direction\": \"out\", \"input_tlvs\": [], \"output_tlvs\": [",
    "{\"type_id\": 8, \"name\": \"answer\", \"description\": \"protected=yes, or protected=no, and why.\", \"require",
    "d\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"response_subtype\": null, \"",
    "responds_to\": null, \"notes\": \"\"}, {\"subtype\": 100, \"name\": \"SysError\", \"description\": \"An error sent",
    " to one client — including why one of its messages was refused by the basic checks.\", \"direction\": \"",
    "out\", \"input_tlvs\": [], \"output_tlvs\": [{\"type_id\": 8, \"name\": \"text\", \"description\": \"The error.\", ",
    "\"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"response_subtype\":",
    " null, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 110, \"name\": \"ListAgents\", \"description\": \"Ask",
    " for the attached agents.\", \"direction\": \"in\", \"input_tlvs\": [], \"output_tlvs\": [], \"response_subtyp",
    "e\": 111, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 111, \"name\": \"ListAgentsResponse\", \"descript",
    "ion\": \"The attached agents.\", \"direction\": \"out\", \"input_tlvs\": [], \"output_tlvs\": [{\"type_id\": 8, \"",
    "name\": \"agents\", \"description\": \"JSON list of attached agents.\", \"required\": true, \"repeated\": false",
    ", \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"response_subtype\": null, \"responds_to\": 110, \"notes\":",
    " \"\"}, {\"subtype\": 114, \"name\": \"ListSubs\", \"description\": \"Ask for the subscription table, or one ag",
    "ent's subscriptions.\", \"direction\": \"in\", \"input_tlvs\": [{\"type_id\": 2, \"name\": \"attach_id\", \"descri",
    "ption\": \"Only this agent's subscriptions; echoed in the reply.\", \"required\": false, \"repeated\": fals",
    "e, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"output_tlvs\": [], \"response_subtype\": 115, \"responds",
    "_to\": null, \"notes\": \"\"}, {\"subtype\": 115, \"name\": \"ListSubsResponse\", \"description\": \"Subscriptions",
    ": reg_id, attach_id, agent_name, agent_mtype, channel, mtype, subtype, match_hex.\", \"direction\": \"ou",
    "t\", \"input_tlvs\": [], \"output_tlvs\": [{\"type_id\": 18, \"name\": \"subscriptions\", \"description\": \"JSON ",
    "subscription table.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}",
    "], \"response_subtype\": null, \"responds_to\": 114, \"notes\": \"\"}, {\"subtype\": 119, \"name\": \"ReceiverCou",
    "nt\", \"description\": \"Sent to the sender of a message sent with SEND_RCVS: its receivers by kind (MON",
    "ITOR = observer, PERM_KEEP_CONN = critical).\", \"direction\": \"out\", \"input_tlvs\": [], \"output_tlvs\": ",
    "[{\"type_id\": 16, \"name\": \"message\", \"description\": \"The message counted.\", \"required\": true, \"repeat",
    "ed\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"critical\", \"descripti",
    "on\": \"Receivers attached with PERM_KEEP_CONN.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"op",
    "erators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"non_critical\", \"description\": \"Other receivers.\"",
    ", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"na",
    "me\": \"observers\", \"description\": \"Receivers attached with MONITOR.\", \"required\": true, \"repeated\": f",
    "alse, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"response_subtype\": null, \"responds_to\": null, \"no",
    "tes\": \"\"}, {\"subtype\": 120, \"name\": \"ReceiverQuery\", \"description\": \"Ask who would receive a message",
    ", by kind; nothing is delivered. Any further TLVs are the message fields.\", \"direction\": \"in\", \"inpu",
    "t_tlvs\": [{\"type_id\": 2, \"name\": \"mtype\", \"description\": \"The message type.\", \"required\": true, \"rep",
    "eated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"subtype\", \"descrip",
    "tion\": \"The subtype.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"",
    "}, {\"type_id\": 2, \"name\": \"channel\", \"description\": \"The channel (default 1).\", \"required\": false, \"",
    "repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}], \"output_tlvs\": [], \"response_subtype\":",
    " 121, \"responds_to\": null, \"notes\": \"\"}, {\"subtype\": 121, \"name\": \"ReceiverCounts\", \"description\": \"",
    "Who would receive the message, by kind.\", \"direction\": \"out\", \"input_tlvs\": [], \"output_tlvs\": [{\"ty",
    "pe_id\": 2, \"name\": \"mtype\", \"description\": \"As asked.\", \"required\": true, \"repeated\": false, \"unit\":",
    " \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"subtype\", \"description\": \"As asked.\", \"r",
    "equired\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\":",
    " \"channel\", \"description\": \"As asked.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\"",
    ": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"critical\", \"description\": \"Receivers attached with PERM_",
    "KEEP_CONN.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_",
    "id\": 2, \"name\": \"non_critical\", \"description\": \"Other receivers.\", \"required\": true, \"repeated\": fal",
    "se, \"unit\": \"\", \"operators\": [], \"notes\": \"\"}, {\"type_id\": 2, \"name\": \"observers\", \"description\": \"R",
    "eceivers attached with MONITOR.\", \"required\": true, \"repeated\": false, \"unit\": \"\", \"operators\": [], ",
    "\"notes\": \"\"}], \"response_subtype\": null, \"responds_to\": 120, \"notes\": \"\"}]",
    NULL
};
/* END GENERATED */

static void handle_capability_query(UMMRouter *r, const uint8_t *payload, size_t pay_len) {
    /* A targeted query names an mtype; answer only if it is ours (1). */
    UMMTLV tlvs[4];
    int n = tlv_decode_all(payload, pay_len, tlvs, 4);
    for (int i = 0; i < n; i++) {
        int32_t v;
        if (tlvs[i].type_id == TLV_INT && tlv_get_int(&tlvs[i], &v)) {
            if (v != MTYPE_UMM) return;
            break;
        }
    }

    char name[2 * UMM_MAX_NAME_LEN + 16];
    json_escape(name, sizeof name, r->name);

    enum { CAP = UMM_MAX_BUFF_SIZE - 256 };
    char *json = malloc(CAP);
    char *subs = malloc(CAP);
    uint8_t *pay = malloc(CAP + 64);
    if (!json || !subs || !pay) { free(json); free(subs); free(pay); return; }
    size_t sl = 0;
    subs[0] = '\0';
    for (int i = 0; ROUTER_SUBTYPES_JSON[i]; i++) {
        size_t pl = strlen(ROUTER_SUBTYPES_JSON[i]);
        if (sl + pl + 1 > CAP) break;
        memcpy(subs + sl, ROUTER_SUBTYPES_JSON[i], pl + 1);
        sl += pl;
    }

    int len = snprintf(json, CAP,
        "{\"what\": \"Router\", \"instance\": \"%s\", \"mtype\": 1, "
        "\"version\": \"%s\", "
        "\"description\": \"UMM message router '%s'. Manages agent attach/detach, "
        "subscription registration, and message delivery. Publishes lifecycle events "
        "and responds to system queries.\", "
        "\"attach_id\": \"%u.0\", \"subtypes\": %s, "
        "\"author\": \"Philip Braham\", "
        "\"notes\": \"C router. Basic message checks: %s (only Attach/Detach before "
        "Attach; router-only messages refused on the app bus; refusals answered with "
        "SysError). Largest payload %u bytes. A receiver may fall %d messages or %gs behind before it is "
        "disconnected (MONITOR agents drop the oldest instead). "
        "Text and coordinate matching built in; no plugin port.\"}",
        name, UMM_VERSION_STR, name, r->router_id, subs,
        r->checks_warn ? "warn" : "enforce",
        (unsigned)UMM_MAX_MSG_SIZE,
        r->max_queue, r->write_timeout);

    size_t plen = 0;
    if (len > 0 && len < CAP &&
        tlv_encode_int(pay, CAP + 64, &plen, MTYPE_UMM, MWORD_NONE, META_NONE) &&
        tlv_encode_string(pay, CAP + 64, &plen, json, MWORD_NONE, META_NONE))
        router_publish(r, MTYPE_UMM, ST_CAPABILITY_RESPONSE, CHAN_META, 0, pay, plen);
    free(pay);
    free(subs);
    free(json);
}

/* VersionResponse: Int(1) MsgRef(request) Char(json), published to
 * subscribers on the app bus — the same as the Python router. */
static void handle_version(UMMRouter *r, const UMMHeader *req) {
    uint8_t msgref[12];
    uint32_t v;
    v = htonl(req->origin_router);       memcpy(msgref,     &v, 4);
    v = htonl(req->origin_id);           memcpy(msgref + 4, &v, 4);
    v = htonl((uint32_t)req->msg_id);    memcpy(msgref + 8, &v, 4);

    char vstr[160];
    snprintf(vstr, sizeof vstr,
             "{\"system\": \"%s\", \"group\": \"%s.0\", \"agent\": \"%s.0\", \"build\": \"c\"}",
             UMM_VERSION_STR, UMM_VERSION_STR, UMM_VERSION_STR);
    uint8_t pay[256]; size_t plen = 0;
    tlv_encode_int(pay, sizeof pay, &plen, MTYPE_UMM, MWORD_NONE, META_NONE);
    tlv_encode(pay, sizeof pay, &plen, TLV_MSGREF, MWORD_NONE, META_NONE, msgref, sizeof msgref);
    tlv_encode_string(pay, sizeof pay, &plen, vstr, MWORD_NONE, META_NONE);
    router_publish(r, MTYPE_UMM, ST_VERSION_RESPONSE,
                   req->channel ? req->channel : CHAN_APP, 0, pay, plen);   /* reply where asked */
}

/* Route an application message to all matching subscribers.
 * Returns the number of agents the message was delivered to (the
 * receiver_count reported by a ROUTER_CONFIRM). */
/* ── receiver counts: critical, non-critical, observers ──────────────────────
 * By attach flags: MONITOR = observer, else PERM_KEEP = critical, else
 * non-critical.  Each agent once, however many of its subscriptions match.
 * As UMMRouter._receiver_kinds. */
typedef struct {
    uint8_t seen[(MAX_CLIENTS + 7) / 8];
    int     crit, non, obs;
} RcvKinds;

static void kinds_add(UMMRouter *r, RcvKinds *k, int idx) {
    if (!k || idx < 0 || idx >= MAX_CLIENTS) return;
    if (k->seen[idx >> 3] & (1u << (idx & 7))) return;
    k->seen[idx >> 3] |= (uint8_t)(1u << (idx & 7));
    uint32_t f = r->attaches[idx].attach_flags;
    if (f & ATTACH_MONITOR)        k->obs++;
    else if (f & ATTACH_PERM_KEEP) k->crit++;
    else                           k->non++;
}

/* Deliver to every matching subscription (dry_run: only count).  kinds, if
 * given, collects the receivers by kind. */
static int route_message_ex(UMMRouter *r, int from_attach,
                            const UMMHeader *hdr,
                            const uint8_t *payload, size_t pay_len,
                            RcvKinds *kinds, bool dry_run)
{
    int delivered = 0;

    /* iterate channel=0 (wildcard) AND exact channel; protected and video
     * go to their own subscriptions only, and protected only to agents still allowed */
    for (int pass = 0; pass < 2; pass++) {
        if (pass == 0 && CHAN_APART(hdr->channel)) continue;
        int ch = (pass == 0) ? 0 : (int)hdr->channel;
        unsigned cb = CHAN_BUCKET(ch);

        /* three mtype/subtype combinations:
           (exact, exact)  (exact, 0)  (0, 0) */
        for (int mp = 0; mp < 3; mp++) {
            int32_t mt = (mp < 2) ? hdr->mtype : 0;
            int32_t st = (mp == 0) ? hdr->subtype : 0;
            unsigned mb = MTYPE_BUCKET(mt);
            unsigned sb = SUB_BUCKET(st);

            for (RegEntry *e = r->subs.head[cb][mb][sb]; e; e = e->next) {
                if (e->mtype != mt || e->subtype != st) continue;
                if (e->channel != ch) continue;

                /* DONT_SEND_SELF */
                if (e->attach_idx == from_attach && (e->flags & REQ_DONT_SEND_SELF))
                    continue;

                /* content match */
                if (!tlv_content_match(payload, pay_len,
                                        e->match_tlvs, e->match_len))
                    continue;

                if (hdr->channel == CHAN_PROTECTED) {
                    char why[160];
                    if (protected_refused(r, &r->attaches[e->attach_idx], 0, why, sizeof why))
                        continue;
                }

                kinds_add(r, kinds, e->attach_idx);
                if (dry_run) { delivered++; continue; }

                /* stamp and deliver */
                UMMHeader dh = *hdr;
                dh.reg_id       = e->reg_id;
                dh.attach_router = r->router_id;
                dh.attach_id     = r->attaches[e->attach_idx].attach_id;
                size_t wlen = umm_msg_encode(r->send_buf, sizeof r->send_buf,
                                              &dh, payload, pay_len);
                if (wlen) router_deliver(r, e->attach_idx, r->send_buf, wlen);
                delivered++;
            }
        }
    }
    return delivered;
}

static int route_message(UMMRouter *r, int from_attach, const UMMHeader *hdr,
                         const uint8_t *payload, size_t pay_len, RcvKinds *kinds)
{
    return route_message_ex(r, from_attach, hdr, payload, pay_len, kinds, false);
}

/* ── delivery confirmations ───────────────────────────────────────────────
 * MsgFlag CONFIRM_RTR / CONFIRM_RCV: after routing, the router reports back
 * to the originator on MTYPE_CONFIRM (-1), channel CHAN_CONFIRM.
 *
 * Payload — wire-compatible with the Python router (_send_confirm):
 *     ROUTER_CONFIRM (2): Int(source_mtype)  MsgRef  Int(receiver_count)
 *     RECEIVER_ACK   (3): Int(source_mtype)  MsgRef
 * MsgRef = origin_router(4) origin_id(4) msg_id(4), all NBO, of the
 * original message, so the sender can correlate confirm to send.
 *
 * reg_id stamping (the Session 34 fix, ported from the Python router):
 * confirms are delivered directly, bypassing normal routing, but the agent
 * library dispatches incoming messages by reg_id — a confirm carrying
 * reg_id=0 is silently dropped on the client.  So the confirm is matched
 * against the ORIGINATOR's own subscriptions — including content criteria;
 * send_confirmed() subscribes with Int == source_mtype — and the matching
 * reg_id is stamped, preserving the invariant that reg_id > 0 ⇔ the router
 * matched a subscription.  reg_id stays 0 if the originator holds no
 * matching subscription. */

static int32_t find_origin_reg_id(UMMRouter *r, int origin_idx,
                                  int32_t mtype, int32_t subtype,
                                  uint8_t channel,
                                  const uint8_t *payload, size_t pay_len)
{
    for (int pass = 0; pass < 2; pass++) {
        if (pass == 0 && CHAN_APART(channel)) continue;
        int ch = (pass == 0) ? 0 : (int)channel;
        if (pass == 1 && ch == 0) break;   /* don't rescan the wildcard bucket */
        unsigned cb = CHAN_BUCKET(ch);

        for (int mp = 0; mp < 3; mp++) {
            int32_t mt = (mp < 2) ? mtype : 0;
            int32_t st = (mp == 0) ? subtype : 0;
            unsigned mb = MTYPE_BUCKET(mt);
            unsigned sb = SUB_BUCKET(st);

            for (RegEntry *e = r->subs.head[cb][mb][sb]; e; e = e->next) {
                if (e->mtype != mt || e->subtype != st) continue;
                if (e->channel != ch) continue;
                if (e->attach_idx != origin_idx) continue;
                if (!tlv_content_match(payload, pay_len,
                                        e->match_tlvs, e->match_len))
                    continue;
                return e->reg_id;
            }
        }
    }
    return 0;
}

static void router_send_confirm(UMMRouter *r, int origin_idx,
                                const UMMHeader *orig, int receiver_count)
{
    /* MsgRef of the original message */
    uint8_t msgref[12];
    uint32_t v;
    v = htonl(orig->origin_router);        memcpy(msgref,     &v, 4);
    v = htonl(orig->origin_id);            memcpy(msgref + 4, &v, 4);
    v = htonl((uint32_t)orig->msg_id);     memcpy(msgref + 8, &v, 4);

    if (orig->flags & MSG_CONFIRM_RTR) {
        uint8_t pay[128]; size_t plen = 0;
        tlv_encode_int(pay, sizeof pay, &plen, orig->mtype,
                       MWORD_NONE, META_NONE);
        tlv_encode(pay, sizeof pay, &plen, TLV_MSGREF,
                   MWORD_NONE, META_NONE, msgref, sizeof msgref);
        tlv_encode_int(pay, sizeof pay, &plen, receiver_count,
                       MWORD_NONE, META_NONE);
        int32_t reg_id = find_origin_reg_id(r, origin_idx, MTYPE_CONFIRM,
                                            CST_ROUTER_CONFIRM, CHAN_CONFIRM,
                                            pay, plen);
        router_send_to(r, origin_idx, MTYPE_CONFIRM, CST_ROUTER_CONFIRM,
                       CHAN_CONFIRM, 0, reg_id, pay, plen);
    }

    if (orig->flags & MSG_CONFIRM_RCV) {
        /* The router acks on behalf of receivers (as the Python router
         * does); true application-level acks are CONFIRM_APP and require
         * explicit agent support. */
        uint8_t pay[128]; size_t plen = 0;
        tlv_encode_int(pay, sizeof pay, &plen, orig->mtype,
                       MWORD_NONE, META_NONE);
        tlv_encode(pay, sizeof pay, &plen, TLV_MSGREF,
                   MWORD_NONE, META_NONE, msgref, sizeof msgref);
        int32_t reg_id = find_origin_reg_id(r, origin_idx, MTYPE_CONFIRM,
                                            CST_RECEIVER_ACK, CHAN_CONFIRM,
                                            pay, plen);
        router_send_to(r, origin_idx, MTYPE_CONFIRM, CST_RECEIVER_ACK,
                       CHAN_CONFIRM, 0, reg_id, pay, plen);
    }
}

/* ── read one complete message from a client ──────────────────────────────── */

/* ── basic checks ─────────────────────────────────────────────────────────
 * Not authentication — any agent may attach and leave freely.  These refuse
 * messages only a confused tool or a spoofing client would send.  Kept in
 * step with UMMRouter._check_msg in umm/router.py. */

static bool router_only_subtype(int32_t st) {
    switch (st) {
    case ST_INIT: case ST_ATTACH_CONFIRM:
    case ST_AGENT_ATTACHED: case ST_AGENT_DETACHED: case ST_AGENT_REATTACHED:
    case ST_STATUS_RESPONSE: case ST_MATCH_RESULT:
    case ST_SYS_ERROR: case ST_SYS_INFO: case ST_SYS_WARN: case ST_SYS_DENIED:
    case ST_LIST_AGENTS_RESPONSE: case ST_LIST_TYPES_RESPONSE:
    case ST_LIST_SUBS_RESPONSE: case ST_AGENT_FACTS: case ST_MESSAGE_DENIED:
    case ST_RECEIVER_COUNT: case ST_RECEIVER_COUNTS: case ST_PROTECTED_ACCESS:
        return true;
    default:
        return false;
    }
}

/* Returns why the message should be refused, or NULL if acceptable. */
static const char *check_msg(const AttachInfo *a, const UMMHeader *h) {
    bool umm_app = h->mtype == MTYPE_UMM && h->channel == CHAN_APP;
    if (!a->attached &&
        !(umm_app && (h->subtype == ST_ATTACH || h->subtype == ST_DETACH)))
        return "not attached — send ATTACH first";
    if (umm_app && router_only_subtype(h->subtype))
        return "may only be sent by the router";
    return NULL;
}

static void report_violation(UMMRouter *r, int attach_idx,
                             const UMMHeader *h, const char *problem)
{
    AttachInfo *a = &r->attaches[attach_idx];
    uint32_t n = ++a->violations;
    if (n > 10 && n % 100 != 0) return;          /* rate-limit */

    const char *action = r->checks_warn ? "allowed (warn mode)" : "dropped";
    fprintf(stderr, "[UMMRouter] Client %u (%s): message mtype=%d subtype=%d "
                    "ch=%u %s: %s [%u so far]\n",
            a->attach_id, a->process_name[0] ? a->process_name : "anon",
            h->mtype, h->subtype, h->channel, action, problem, n);

    if (!r->checks_warn) {
        char text[200];
        snprintf(text, sizeof text,
                 "message mtype=%d subtype=%d ch=%u refused: %s",
                 h->mtype, h->subtype, h->channel, problem);
        uint8_t pay[256]; size_t plen = 0;
        tlv_encode_string(pay, sizeof pay, &plen, text, MWORD_NONE, META_NONE);
        router_send_to(r, attach_idx, MTYPE_UMM, ST_SYS_ERROR,
                       CHAN_APP, 0, 0, pay, plen);
    }
}

/* Refuse a message the sender's tier does not allow: SysDenied to the
 * sender (rate-limited), MESSAGE_DENIED for any monitor — AttId(sender)
 * Int(mtype) Int(subtype) Char(tier needed).  As UMMRouter._deny_message. */
static void deny_message(UMMRouter *r, int attach_idx, const UMMHeader *h,
                         int need, int tier)
{
    AttachInfo *a = &r->attaches[attach_idx];
    uint32_t n = ++a->denied;
    if (n <= 10 || n % 100 == 0) {
        fprintf(stderr, "[UMMRouter] DENIED %s (attach %u, %s): mtype=%d subtype=%d "
                        "needs %s [%u so far]\n",
                a->process_name[0] ? a->process_name : "anon", a->attach_id,
                TIER_NAMES[tier], h->mtype, h->subtype, TIER_NAMES[need], n);
        char text[160];
        snprintf(text, sizeof text, "message (%d,%d) needs %s; you are %s",
                 h->mtype, h->subtype, TIER_NAMES[need], TIER_NAMES[tier]);
        send_denied(r, attach_idx, text);
    }
    uint8_t pay[128]; size_t plen = 0;
    tlv_encode_attid(pay, sizeof pay, &plen, r->router_id, a->attach_id);
    tlv_encode_int(pay, sizeof pay, &plen, h->mtype, MWORD_NONE, META_NONE);
    tlv_encode_int(pay, sizeof pay, &plen, h->subtype, MWORD_NONE, META_NONE);
    tlv_encode_string(pay, sizeof pay, &plen, TIER_NAMES[need], MWORD_NONE, META_NONE);
    router_publish(r, MTYPE_UMM, ST_MESSAGE_DENIED, CHAN_APP, 0, pay, plen);
}

/* Refuse a message or a subscription on the protected channel.  As
 * UMMRouter._deny_message with protected_why. */
static void deny_protected(UMMRouter *r, int attach_idx, const UMMHeader *h, const char *why)
{
    AttachInfo *a = &r->attaches[attach_idx];
    uint32_t n = ++a->denied;
    if (n <= 10 || n % 100 == 0) {
        fprintf(stderr, "[UMMRouter] DENIED %s (attach %u): mtype=%d subtype=%d on the "
                        "protected channel: %s [%u so far]\n",
                a->process_name[0] ? a->process_name : "anon", a->attach_id,
                h->mtype, h->subtype, why, n);
        char text[240];
        snprintf(text, sizeof text, "message (%d,%d) refused: channel %d is protected, and %s",
                 h->mtype, h->subtype, CHAN_PROTECTED, why);
        send_denied(r, attach_idx, text);
    }
    uint8_t pay[128]; size_t plen = 0;
    tlv_encode_attid(pay, sizeof pay, &plen, r->router_id, a->attach_id);
    tlv_encode_int(pay, sizeof pay, &plen, h->mtype, MWORD_NONE, META_NONE);
    tlv_encode_int(pay, sizeof pay, &plen, h->subtype, MWORD_NONE, META_NONE);
    tlv_encode_string(pay, sizeof pay, &plen, "protected", MWORD_NONE, META_NONE);
    router_publish(r, MTYPE_UMM, ST_MESSAGE_DENIED, CHAN_APP, 0, pay, plen);
}

/* Read-only questions: also answered on the SERVICE channel (see dispatch).
 * The C router implements these five of the Python router's eight. */
static bool query_subtype(int32_t st) {
    return st == ST_LIST_AGENTS || st == ST_LIST_SUBS ||
           st == ST_VERSION_REQUEST || st == ST_CAPABILITY_QUERY ||
           st == ST_RECEIVER_QUERY;
}

/* RECEIVER_COUNT to the sender of a message sent with MSG_SEND_RCVS:
 * MsgRef Int(critical) Int(non-critical) Int(observers).  Stamped with the
 * sender's own matching subscription, as confirms are. */
static void send_receiver_count(UMMRouter *r, int origin_idx,
                                const UMMHeader *orig, const RcvKinds *k)
{
    uint8_t msgref[12];
    uint32_t v;
    v = htonl(orig->origin_router);    memcpy(msgref,     &v, 4);
    v = htonl(orig->origin_id);        memcpy(msgref + 4, &v, 4);
    v = htonl((uint32_t)orig->msg_id); memcpy(msgref + 8, &v, 4);
    uint8_t pay[128]; size_t plen = 0;
    tlv_encode(pay, sizeof pay, &plen, TLV_MSGREF, MWORD_NONE, META_NONE,
               msgref, sizeof msgref);
    tlv_encode_int(pay, sizeof pay, &plen, k->crit, MWORD_NONE, META_NONE);
    tlv_encode_int(pay, sizeof pay, &plen, k->non,  MWORD_NONE, META_NONE);
    tlv_encode_int(pay, sizeof pay, &plen, k->obs,  MWORD_NONE, META_NONE);
    int32_t reg_id = find_origin_reg_id(r, origin_idx, MTYPE_UMM, ST_RECEIVER_COUNT,
                                        CHAN_APP, pay, plen);
    router_send_to(r, origin_idx, MTYPE_UMM, ST_RECEIVER_COUNT, CHAN_APP, 0,
                   reg_id, pay, plen);
}

/* RECEIVER_QUERY: Int(mtype) Int(subtype) [Int(channel)] [fields...] — who
 * would receive it, counted by kind, nothing delivered.  Published as
 * RECEIVER_COUNTS on SERVICE if asked there, else on the app bus.  As
 * UMMRouter._svc_receiver_query. */
static void handle_receiver_query(UMMRouter *r, int attach_idx, const UMMHeader *q,
                                  const uint8_t *payload, size_t pay_len)
{
    int32_t ints[3]; int ni = 0;
    size_t off = 0, rest = 0;
    while (ni < 3 && off < pay_len) {
        size_t at = off;
        UMMTLV t;
        if (!tlv_decode_one(payload, pay_len, &off, &t)) { off = at; break; }
        if (t.type_id != TLV_INT || !tlv_get_int(&t, &ints[ni])) { off = at; break; }
        ni++;
    }
    rest = off;
    if (ni < 2) {
        uint8_t pay[160]; size_t plen = 0;
        tlv_encode_string(pay, sizeof pay, &plen,
                          "ReceiverQuery needs Int mtype, Int subtype [, Int channel]",
                          MWORD_NONE, META_NONE);
        router_send_to(r, attach_idx, MTYPE_UMM, ST_SYS_ERROR, CHAN_APP, 0, 0, pay, plen);
        return;
    }
    int32_t channel = ni > 2 ? ints[2] : CHAN_APP;
    UMMHeader probe = *q;
    probe.mtype = ints[0];
    probe.subtype = ints[1];
    probe.channel = (uint8_t)channel;
    RcvKinds *k = calloc(1, sizeof *k);
    if (!k) return;
    route_message_ex(r, -1, &probe, payload + rest, pay_len - rest, k, true);
    uint8_t pay[128]; size_t plen = 0;
    int32_t vals[6] = { ints[0], ints[1], channel, k->crit, k->non, k->obs };
    for (int i = 0; i < 6; i++)
        tlv_encode_int(pay, sizeof pay, &plen, vals[i], MWORD_NONE, META_NONE);
    free(k);
    router_publish(r, MTYPE_UMM, ST_RECEIVER_COUNTS,
                   q->channel == CHAN_SERVICE ? CHAN_SERVICE : CHAN_APP, 0, pay, plen);
}

/* ── dispatch one message from a client ──────────────────────────────────── */

static void dispatch(UMMRouter *r, int attach_idx,
                     const UMMHeader *hdr,
                     const uint8_t *payload, size_t pay_len)
{
    AttachInfo *a = &r->attaches[attach_idx];
    int delivered = 0;
    RcvKinds *kinds = NULL;

    /* The router, not the client, says who sent a message: attach_id and
     * origin are always the connection's own identity (matches the Python
     * router).  Confirmations are routed by origin. */
    UMMHeader stamped = *hdr;
    stamped.attach_router = r->router_id;
    stamped.attach_id     = a->attach_id;
    stamped.origin_router = r->router_id;
    stamped.origin_id     = a->attach_id;

    /* Basic checks (see check_msg). */
    const char *problem = check_msg(a, &stamped);
    if (problem) {
        report_violation(r, attach_idx, &stamped, problem);
        if (!r->checks_warn) return;
    }

    /* The protected channel: listed identities only, to send or to subscribe
     * (a REGISTER travels on the channel it asks for). */
    if (stamped.channel == CHAN_PROTECTED &&
        !(stamped.mtype == MTYPE_UMM && stamped.subtype == ST_UNREGISTER)) {
        char why[160];
        int relayed = (int)(((uint32_t)stamped.flags & MSG_RELAY_TIER) >> MSG_RELAY_SHIFT);
        if (protected_refused(r, a, stamped.mtype == MTYPE_UMM ? 0 : relayed, why, sizeof why)) {
            deny_protected(r, attach_idx, &stamped, why);
            return;
        }
    }

    /* Permissions: the sender's tier against [permissions]. */
    if (r->perm_active) {
        int need = perm_required(r, stamped.mtype, stamped.subtype);
        int tier = attach_tier(a);
        int relayed = (int)(((uint32_t)stamped.flags & MSG_RELAY_TIER) >> MSG_RELAY_SHIFT);
        if (relayed && relayed - 1 < tier)      /* a bridge's word can only lower it */
            tier = relayed - 1;
        if (tier < need) {
            deny_message(r, attach_idx, &stamped, need, tier);
            return;
        }
    }

    /* Router-control subtypes are recognised only on the app bus, except
     * REGISTER/UNREGISTER, whose channel field is the subscription channel.
     * Off the app bus the numbers are reused by other protocols — e.g. the
     * bridge heartbeat PING is (UMM, 1) on CHAN_HEARTBEAT, not an ATTACH. */
    /* The read-only questions are also answered on the SERVICE channel
     * (same meanings as APP), replying there, so a tool can keep its
     * housekeeping off the app bus (as the Python router's QUERY_SUBTYPES).
     * Every other channel keeps its own meanings. */
    bool control = stamped.mtype == MTYPE_UMM &&
                   (stamped.channel == CHAN_APP ||
                    stamped.subtype == ST_REGISTER ||
                    stamped.subtype == ST_UNREGISTER ||
                    (stamped.channel == CHAN_SERVICE && query_subtype(stamped.subtype)));

    if (control && stamped.subtype == ST_ATTACH_FACTS) {
        /* announced as AGENT_FACTS, not passed on as sent */
        handle_attach_facts(r, attach_idx, payload, pay_len);
        return;
    }

    if (control) {
        /* intercept control subtypes */
        switch (stamped.subtype) {
        case ST_ATTACH:
            handle_attach(r, attach_idx, &stamped, payload, pay_len);
            break;
        case ST_DETACH:
            handle_detach(r, attach_idx);
            break;
        case ST_REGISTER:
            handle_register(r, attach_idx, &stamped, payload, pay_len);
            break;
        case ST_UNREGISTER:
            handle_unregister(r, attach_idx, &stamped);
            break;
        case ST_LIST_AGENTS:
            handle_list_agents(r, attach_idx, stamped.channel);
            break;
        case ST_LIST_SUBS:
            handle_list_subs(r, payload, pay_len, stamped.channel);
            break;
        case ST_VERSION_REQUEST:
        case ST_VERSION:
            handle_version(r, &stamped);
            break;
        case ST_CAPABILITY_QUERY:
            handle_capability_query(r, payload, pay_len);
            break;
        case ST_RECEIVER_QUERY:
            handle_receiver_query(r, attach_idx, &stamped, payload, pay_len);
            break;
        default:
            break;
        }
    }
    /* SEND_RCVS: count the receivers by kind.  Not for the router's own
     * mtype, whose flags field means other things (ATTACH: attach flags). */
    if ((stamped.flags & MSG_SEND_RCVS) && stamped.mtype != MTYPE_UMM)
        kinds = calloc(1, sizeof *kinds);
    /* (control messages too, so monitors see them) */
    delivered = route_message(r, attach_idx, &stamped, payload, pay_len, kinds);

    /* Delivery confirmations, if the sender requested them */
    if (stamped.flags & (MSG_CONFIRM_RTR | MSG_CONFIRM_RCV))
        router_send_confirm(r, attach_idx, &stamped, delivered);
    if (kinds) {
        send_receiver_count(r, attach_idx, &stamped, kinds);
        free(kinds);
    }
}

/* ── main event loop ──────────────────────────────────────────────────────── */

static void accept_client_via(UMMRouter *r, UMMClient *client, int via) {
    int idx = alloc_attach(r, client);
    if (idx < 0) {
        fprintf(stderr, "[UMMRouter] Too many clients — rejecting %s\n",
                client->peer_addr ? client->peer_addr(client) : "?");
        client->destroy(client);
        return;
    }
    r->attaches[idx].via = via;
    int fd = client->fd(client);
    if (fd >= 0) set_nonblock(fd);
    fprintf(stderr, "[UMMRouter] Client connected from %s → attach_id=%u\n",
            client->peer_addr ? client->peer_addr(client) : "?",
            r->attaches[idx].attach_id);
    send_init(r, idx);
}

void umm_router_accept_client(UMMRouter *r, UMMClient *client) {
    accept_client_via(r, client, VIA_TCP);
}

/* Close a client: on EOF, a write error, a full queue, a write timeout, or a
 * framing error.  A permanent agent keeps its slot, its subscriptions and
 * its unsent messages (moved to its offline queue) for when it returns. */
static void close_client(UMMRouter *r, int idx) {
    AttachInfo *a = &r->attaches[idx];
    if (!a->active) return;
    a->closing = false;
    if (strcmp(a->close_reason, "disconnected") == 0)
        fprintf(stderr, "[UMMRouter] Client %u disconnected\n", a->attach_id);
    else
        fprintf(stderr, "[UMMRouter] Disconnecting client %u (%s): %s\n", a->attach_id,
                a->process_name[0] ? a->process_name : "anon", a->close_reason);
    a->close_reason[0] = '\0';

    bool permanent = (a->attach_flags & ATTACH_PERM_KEEP) && !(a->status & EAS_DETACHED);
    if (a->client) { a->client->destroy(a->client); a->client = NULL; }
    if (permanent) {
        /* Unsent messages — including one half written — go to the offline
         * queue whole, so they are delivered in full on re-attach. */
        for (OutMsg *m = a->out_head; m; m = m->next) attach_enqueue(a, m->data, m->len);
        client_free_io(a);
        a->status |= EAS_OFFLINE;
        a->status &= ~EAS_INUSE;
        if (!(a->status & EAS_DETACHED))
            publish_lifecycle(r, ST_AGENT_DETACHED, idx);
    } else {
        if (!(a->status & EAS_DETACHED))
            publish_lifecycle(r, ST_AGENT_DETACHED, idx);
        sub_table_remove_all(&r->subs, idx);
        attach_free_queue(a);
        client_free_io(a);
        a->active = false;
    }
}

static void process_closes(UMMRouter *r) {
    /* Closing one client publishes a lifecycle event, which can overflow
     * another; repeat until nothing is left to close. */
    bool again = true;
    while (again) {
        again = false;
        for (int i = 0; i < MAX_CLIENTS; i++)
            if (r->attaches[i].active && r->attaches[i].closing) {
                close_client(r, i);
                again = true;
            }
    }
}

/* Read what has arrived for one client and dispatch every complete message.
 * Reads never go past the end of the current message, so the connection can
 * move to another slot (permanent re-attach) between messages. */
static void read_client(UMMRouter *r, int idx) {
    AttachInfo *a = &r->attaches[idx];
    UMMClient *c = a->client;
    if (!c) return;
    int fd = c->fd(c);
    size_t budget = READ_BUDGET;

    while (budget > 0 && a->active && a->client == c && !a->closing) {
        uint8_t *dst;
        size_t want;
        if (a->in_state == IN_HEADER) {
            dst = a->in_hdr + a->in_have; want = FRAME_HDR - a->in_have;
        } else {
            dst = a->in_body + a->in_have; want = a->in_padded - a->in_have;
        }
        ssize_t n = read(fd, dst, want);
        if (n == 0) { mark_close(a, "disconnected"); return; }
        if (n < 0) {
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) return;
            mark_close(a, "disconnected");
            return;
        }
        budget = (size_t)n >= budget ? 0 : budget - (size_t)n;
        a->in_have += (size_t)n;

        if (a->in_state == IN_HEADER) {
            if (a->in_have < FRAME_HDR) continue;
            if (!umm_msg_decode_header(a->in_hdr, UMM_FIXED_HEADER_SIZE, &a->in_msg)) {
                mark_close(a, "unreadable message header");
                return;
            }
            if (a->in_msg.umm_ident != UMM_IDENT || a->in_msg.msg_version != UMM_MSG_VERSION) {
                /* Not a UMM peer (or out of step): nothing after this can be
                 * trusted to be framed correctly. */
                mark_close(a, "bad version bytes — not a UMM message");
                return;
            }
            uint32_t len;
            memcpy(&len, a->in_hdr + UMM_FIXED_HEADER_SIZE + 12, 4);
            len = ntohl(len);
            /* Check the raw length first: padding a length near 4 GB wraps to 0. */
            if (len > UMM_MAX_MSG_SIZE) {
                char why[96];
                snprintf(why, sizeof why, "message declares %u bytes (limit %u)",
                         len, (unsigned)UMM_MAX_MSG_SIZE);
                mark_close(a, why);
                return;
            }
            a->in_len = len;
            a->in_padded = tlv_padded_len(len);
            a->in_have = 0;
            if (a->in_padded > a->in_cap) {
                uint8_t *nb = realloc(a->in_body, a->in_padded);
                if (!nb) { mark_close(a, "out of memory"); return; }
                a->in_body = nb;
                a->in_cap = a->in_padded;
            }
            a->in_state = IN_BODY;
            if (a->in_padded > 0) continue;
        } else if (a->in_have < a->in_padded) {
            continue;
        }

        /* A whole message has arrived. */
        a->in_state = IN_HEADER;
        a->in_have = 0;
        dispatch(r, idx, &a->in_msg, a->in_body, a->in_len);
    }
}

void umm_router_step(UMMRouter *r, int timeout_ms) {
    struct pollfd fds[MAX_POLL_FDS];
    int          idx_map[MAX_POLL_FDS]; /* fds[i] → attach index (negative = listener) */
    int          nfds = 0;

    /* Clients that have read nothing for too long are hung: let them go. */
    if (r->write_timeout > 0) {
        double now = mono_now();
        for (int i = 0; i < MAX_CLIENTS; i++) {
            AttachInfo *a = &r->attaches[i];
            if (a->active && a->client && a->out_count &&
                now - a->out_progress > r->write_timeout) {
                char why[96];
                snprintf(why, sizeof why, "no data read for %gs (write timeout)", r->write_timeout);
                mark_close(a, why);
            }
        }
    }
    process_closes(r);

    for (int i = 0; i < r->listener_count; i++) {
        int fd = r->listeners[i]->accept_fd(r->listeners[i]);
        if (fd < 0) continue;
        fds[nfds].fd      = fd;
        fds[nfds].events  = POLLIN;
        idx_map[nfds]     = -(i + 1);
        nfds++;
    }
    for (int i = 0; i < MAX_CLIENTS; i++) {
        AttachInfo *a = &r->attaches[i];
        if (!a->active || !a->client) continue;
        if (a->status & EAS_OFFLINE) continue;
        int fd = a->client->fd(a->client);
        if (fd < 0) continue;
        fds[nfds].fd      = fd;
        fds[nfds].events  = POLLIN | (a->out_count ? POLLOUT : 0);
        idx_map[nfds]     = i;
        nfds++;
    }
    if (nfds == 0) return;

    int ret = poll(fds, nfds, timeout_ms);
    if (ret <= 0) return;

    for (int i = 0; i < nfds; i++) {
        short ev = fds[i].revents;
        if (!ev) continue;
        int map = idx_map[i];
        if (map < 0) {
            if (ev & POLLIN) {
                int li = -(map + 1);
                UMMClient *c = r->listeners[li]->accept(r->listeners[li], r);
                if (c) accept_client_via(r, c, r->listeners[li]->via);
            }
            continue;
        }
        AttachInfo *a = &r->attaches[map];
        if (!a->active || !a->client || a->client->fd(a->client) != fds[i].fd) continue;
        if (ev & POLLOUT) flush_out(a);
        if (ev & (POLLIN | POLLHUP | POLLERR)) read_client(r, map);
    }
    process_closes(r);
}

void umm_router_run(UMMRouter *r) {
    /* start all listeners */
    for (int i = 0; i < r->listener_count; i++) {
        if (!r->listeners[i]->start(r->listeners[i], r)) {
            fprintf(stderr, "[UMMRouter] Failed to start listener '%s'\n",
                    r->listeners[i]->name);
        }
    }

    r->stopping = false;
    while (!r->stopping)
        umm_router_step(r, 100);   /* 100ms poll timeout */

    /* stop all listeners */
    for (int i = 0; i < r->listener_count; i++)
        r->listeners[i]->stop(r->listeners[i]);
}

void umm_router_stop(UMMRouter *r) {
    r->stopping = true;
}
