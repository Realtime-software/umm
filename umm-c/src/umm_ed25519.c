/*
 * umm_ed25519.c — Ed25519 signing and SHA-512 (see umm_ed25519.h)
 *
 * Field arithmetic in sixteen 16-bit limbs, in the manner of TweetNaCl
 * (public domain); the curve constants are worked out at first use rather
 * than written out.  Kept in step with umm-rust/src/ed25519.rs.
 */
#include "umm_ed25519.h"

#include <stdio.h>
#include <string.h>

typedef int64_t gf[16];

/* ── SHA-512 ──────────────────────────────────────────────────────────────── */

static const uint64_t K[80] = {
    0x428a2f98d728ae22ULL, 0x7137449123ef65cdULL, 0xb5c0fbcfec4d3b2fULL, 0xe9b5dba58189dbbcULL,
    0x3956c25bf348b538ULL, 0x59f111f1b605d019ULL, 0x923f82a4af194f9bULL, 0xab1c5ed5da6d8118ULL,
    0xd807aa98a3030242ULL, 0x12835b0145706fbeULL, 0x243185be4ee4b28cULL, 0x550c7dc3d5ffb4e2ULL,
    0x72be5d74f27b896fULL, 0x80deb1fe3b1696b1ULL, 0x9bdc06a725c71235ULL, 0xc19bf174cf692694ULL,
    0xe49b69c19ef14ad2ULL, 0xefbe4786384f25e3ULL, 0x0fc19dc68b8cd5b5ULL, 0x240ca1cc77ac9c65ULL,
    0x2de92c6f592b0275ULL, 0x4a7484aa6ea6e483ULL, 0x5cb0a9dcbd41fbd4ULL, 0x76f988da831153b5ULL,
    0x983e5152ee66dfabULL, 0xa831c66d2db43210ULL, 0xb00327c898fb213fULL, 0xbf597fc7beef0ee4ULL,
    0xc6e00bf33da88fc2ULL, 0xd5a79147930aa725ULL, 0x06ca6351e003826fULL, 0x142929670a0e6e70ULL,
    0x27b70a8546d22ffcULL, 0x2e1b21385c26c926ULL, 0x4d2c6dfc5ac42aedULL, 0x53380d139d95b3dfULL,
    0x650a73548baf63deULL, 0x766a0abb3c77b2a8ULL, 0x81c2c92e47edaee6ULL, 0x92722c851482353bULL,
    0xa2bfe8a14cf10364ULL, 0xa81a664bbc423001ULL, 0xc24b8b70d0f89791ULL, 0xc76c51a30654be30ULL,
    0xd192e819d6ef5218ULL, 0xd69906245565a910ULL, 0xf40e35855771202aULL, 0x106aa07032bbd1b8ULL,
    0x19a4c116b8d2d0c8ULL, 0x1e376c085141ab53ULL, 0x2748774cdf8eeb99ULL, 0x34b0bcb5e19b48a8ULL,
    0x391c0cb3c5c95a63ULL, 0x4ed8aa4ae3418acbULL, 0x5b9cca4f7763e373ULL, 0x682e6ff3d6b2b8a3ULL,
    0x748f82ee5defb2fcULL, 0x78a5636f43172f60ULL, 0x84c87814a1f0ab72ULL, 0x8cc702081a6439ecULL,
    0x90befffa23631e28ULL, 0xa4506cebde82bde9ULL, 0xbef9a3f7b2c67915ULL, 0xc67178f2e372532bULL,
    0xca273eceea26619cULL, 0xd186b8c721c0c207ULL, 0xeada7dd6cde0eb1eULL, 0xf57d4f7fee6ed178ULL,
    0x06f067aa72176fbaULL, 0x0a637dc5a2c898a6ULL, 0x113f9804bef90daeULL, 0x1b710b35131c471bULL,
    0x28db77f523047d84ULL, 0x32caab7b40c72493ULL, 0x3c9ebe0a15c9bebcULL, 0x431d67c49c100d4cULL,
    0x4cc5d4becb3e42b6ULL, 0x597f299cfc657e2aULL, 0x5fcb6fab3ad6faecULL, 0x6c44198c4a475817ULL,
};

static uint64_t rotr(uint64_t x, int n) { return (x >> n) | (x << (64 - n)); }

static void sha512_block(uint64_t h[8], const uint8_t *p) {
    uint64_t w[80];
    for (int i = 0; i < 16; i++) {
        w[i] = 0;
        for (int j = 0; j < 8; j++) w[i] = (w[i] << 8) | p[8 * i + j];
    }
    for (int i = 16; i < 80; i++) {
        uint64_t s0 = rotr(w[i-15], 1) ^ rotr(w[i-15], 8) ^ (w[i-15] >> 7);
        uint64_t s1 = rotr(w[i-2], 19) ^ rotr(w[i-2], 61) ^ (w[i-2] >> 6);
        w[i] = w[i-16] + s0 + w[i-7] + s1;
    }
    uint64_t a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], hh = h[7];
    for (int i = 0; i < 80; i++) {
        uint64_t s1 = rotr(e, 14) ^ rotr(e, 18) ^ rotr(e, 41);
        uint64_t t1 = hh + s1 + ((e & f) ^ (~e & g)) + K[i] + w[i];
        uint64_t s0 = rotr(a, 28) ^ rotr(a, 34) ^ rotr(a, 39);
        uint64_t t2 = s0 + ((a & b) ^ (a & c) ^ (b & c));
        hh = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
    }
    h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
}

void umm_sha512(const uint8_t *msg, size_t len, uint8_t out[64]) {
    uint64_t h[8] = {
        0x6a09e667f3bcc908ULL, 0xbb67ae8584caa73bULL, 0x3c6ef372fe94f82bULL, 0xa54ff53a5f1d36f1ULL,
        0x510e527fade682d1ULL, 0x9b05688c2b3e6c1fULL, 0x1f83d9abfb41bd6bULL, 0x5be0cd19137e2179ULL,
    };
    size_t off = 0;
    for (; off + 128 <= len; off += 128) sha512_block(h, msg + off);
    uint8_t tail[256] = {0};
    size_t rest = len - off;
    memcpy(tail, msg + off, rest);
    tail[rest] = 0x80;
    size_t tl = (rest + 17 <= 128) ? 128 : 256;
    uint64_t bits = (uint64_t)len * 8;
    for (int i = 0; i < 8; i++) tail[tl - 1 - i] = (uint8_t)(bits >> (8 * i));
    sha512_block(h, tail);
    if (tl == 256) sha512_block(h, tail + 128);
    for (int i = 0; i < 8; i++)
        for (int j = 0; j < 8; j++) out[8 * i + j] = (uint8_t)(h[i] >> (56 - 8 * j));
}

/* ── the field GF(2^255 - 19) ─────────────────────────────────────────────── */

static void set_int(gf o, int64_t n) { memset(o, 0, sizeof(gf)); o[0] = n; }

static void car(gf o) {
    for (int i = 0; i < 16; i++) {
        o[i] += (int64_t)1 << 16;
        int64_t c = o[i] >> 16;
        if (i < 15) o[i + 1] += c - 1; else o[0] += 38 * (c - 1);
        o[i] -= c * ((int64_t)1 << 16);
    }
}

static void fadd(gf o, const gf a, const gf b) { for (int i = 0; i < 16; i++) o[i] = a[i] + b[i]; }
static void fsub(gf o, const gf a, const gf b) { for (int i = 0; i < 16; i++) o[i] = a[i] - b[i]; }

static void fmul(gf o, const gf a, const gf b) {
    int64_t t[31] = {0};
    for (int i = 0; i < 16; i++)
        for (int j = 0; j < 16; j++) t[i + j] += a[i] * b[j];
    for (int i = 0; i < 15; i++) t[i] += 38 * t[i + 16];
    for (int i = 0; i < 16; i++) o[i] = t[i];
    car(o); car(o);
}

static void fpow(gf o, const gf base, const uint8_t e[32]) {
    gf r, b;
    memcpy(b, base, sizeof(gf));
    set_int(r, 1);
    for (int i = 255; i >= 0; i--) {
        fmul(r, r, r);
        if ((e[i / 8] >> (i & 7)) & 1) fmul(r, r, b);
    }
    memcpy(o, r, sizeof(gf));
}

static void exponent(uint8_t e[32], uint8_t low, uint8_t high) {
    memset(e, 0xff, 32); e[0] = low; e[31] = high;
}

static void finv(gf o, const gf a) { uint8_t e[32]; exponent(e, 0xeb, 0x7f); fpow(o, a, e); }

static void pack25519(uint8_t o[32], const gf n) {
    gf t, m;
    memcpy(t, n, sizeof(gf));
    car(t); car(t); car(t);
    for (int k = 0; k < 2; k++) {
        m[0] = t[0] - 0xffed;
        for (int i = 1; i < 15; i++) {
            m[i] = t[i] - 0xffff - ((m[i - 1] >> 16) & 1);
            m[i - 1] &= 0xffff;
        }
        m[15] = t[15] - 0x7fff - ((m[14] >> 16) & 1);
        int64_t b = (m[15] >> 16) & 1;
        m[14] &= 0xffff;
        if (b == 0) memcpy(t, m, sizeof(gf));     /* t >= p: use t - p */
    }
    for (int i = 0; i < 16; i++) {
        o[2 * i] = (uint8_t)(t[i] & 0xff);
        o[2 * i + 1] = (uint8_t)(t[i] >> 8);
    }
}

static int parity(const gf a) { uint8_t d[32]; pack25519(d, a); return d[0] & 1; }
static bool fequal(const gf a, const gf b) {
    uint8_t x[32], y[32]; pack25519(x, a); pack25519(y, b); return memcmp(x, y, 32) == 0;
}

/* ── the curve ────────────────────────────────────────────────────────────── */

typedef struct { gf x, y, z, t; } Point;

static gf D2;
static Point BASE;
static bool curve_ready;

static void curve_init(void) {
    if (curve_ready) return;
    gf a, b, d, y, y2, num, den, x2, x;
    uint8_t e[32];
    set_int(a, 0); set_int(b, 121665); fsub(a, a, b);
    set_int(b, 121666); finv(b, b); fmul(d, a, b);
    fadd(D2, d, d);
    set_int(a, 4); set_int(b, 5); finv(b, b); fmul(y, a, b);   /* y = 4/5 */
    fmul(y2, y, y);
    set_int(a, 1); fsub(num, y2, a);
    fmul(den, d, y2); fadd(den, den, a);
    finv(b, den); fmul(x2, num, b);
    exponent(e, 0xfe, 0x0f); fpow(x, x2, e);                   /* (p + 3) / 8 */
    fmul(a, x, x);
    if (!fequal(a, x2)) {
        gf two, sqrt_m1;
        set_int(two, 2); exponent(e, 0xfb, 0x1f); fpow(sqrt_m1, two, e);   /* (p - 1) / 4 */
        fmul(x, x, sqrt_m1);
    }
    if (parity(x)) { set_int(a, 0); fsub(x, a, x); }
    memcpy(BASE.x, x, sizeof(gf)); memcpy(BASE.y, y, sizeof(gf));
    set_int(BASE.z, 1); fmul(BASE.t, x, y);
    curve_ready = true;
}

static void point_add(Point *o, const Point *p, const Point *q) {
    gf a, b, c, d, e, f, g, h, t;
    fsub(a, p->y, p->x); fsub(t, q->y, q->x); fmul(a, a, t);
    fadd(b, p->x, p->y); fadd(t, q->x, q->y); fmul(b, b, t);
    fmul(c, p->t, q->t); fmul(c, c, D2);
    fmul(d, p->z, q->z); fadd(d, d, d);
    fsub(e, b, a); fsub(f, d, c); fadd(g, d, c); fadd(h, b, a);
    fmul(o->x, e, f); fmul(o->y, h, g); fmul(o->z, g, f); fmul(o->t, e, h);
}

static void scalar_base(Point *r, const uint8_t s[32]) {
    Point q = BASE, acc;
    set_int(acc.x, 0); set_int(acc.y, 1); set_int(acc.z, 1); set_int(acc.t, 0);
    for (int i = 0; i < 256; i++) {
        if ((s[i / 8] >> (i & 7)) & 1) point_add(&acc, &acc, &q);
        point_add(&q, &q, &q);
    }
    *r = acc;
}

static void pack_point(uint8_t r[32], const Point *p) {
    gf zi, x, y;
    finv(zi, p->z); fmul(x, p->x, zi); fmul(y, p->y, zi);
    pack25519(r, y);
    r[31] ^= (uint8_t)(parity(x) << 7);
}

/* ── scalars mod L ────────────────────────────────────────────────────────── */

static const int64_t L[32] = {
    0xed, 0xd3, 0xf5, 0x5c, 0x1a, 0x63, 0x12, 0x58, 0xd6, 0x9c, 0xf7, 0xa2, 0xde, 0xf9, 0xde, 0x14,
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x10,
};

static void mod_l(uint8_t r[32], int64_t x[64]) {
    for (int i = 63; i >= 32; i--) {
        int64_t carry = 0;
        int j;
        for (j = i - 32; j < i - 12; j++) {
            x[j] += carry - 16 * x[i] * L[j - (i - 32)];
            carry = (x[j] + 128) >> 8;
            x[j] -= carry * 256;
        }
        x[j] += carry;
        x[i] = 0;
    }
    int64_t carry = 0;
    for (int j = 0; j < 32; j++) {
        x[j] += carry - (x[31] >> 4) * L[j];
        carry = x[j] >> 8;
        x[j] &= 255;
    }
    for (int j = 0; j < 32; j++) x[j] -= carry * L[j];
    for (int i = 0; i < 32; i++) {
        x[i + 1] += x[i] >> 8;
        r[i] = (uint8_t)(x[i] & 255);
    }
}

static void reduce(uint8_t r[32], const uint8_t h[64]) {
    int64_t x[64];
    for (int i = 0; i < 64; i++) x[i] = h[i];
    mod_l(r, x);
}

static void expand(const uint8_t seed[32], uint8_t a[32], uint8_t prefix[32]) {
    uint8_t h[64];
    umm_sha512(seed, 32, h);
    memcpy(a, h, 32);
    a[0] &= 248; a[31] &= 127; a[31] |= 64;
    memcpy(prefix, h + 32, 32);
}

/* ── public API ───────────────────────────────────────────────────────────── */

void umm_ed25519_public_key(const uint8_t seed[32], uint8_t pk[32]) {
    uint8_t a[32], prefix[32];
    Point p;
    curve_init();
    expand(seed, a, prefix);
    scalar_base(&p, a);
    pack_point(pk, &p);
}

void umm_ed25519_sign(const uint8_t seed[32], const uint8_t *msg, size_t len, uint8_t sig[64]) {
    uint8_t a[32], prefix[32], pk[32], r[32], rs[32], h[32], hash[64];
    uint8_t buf[64 + 1024];
    Point p;
    curve_init();
    expand(seed, a, prefix);
    scalar_base(&p, a); pack_point(pk, &p);
    if (len > 1024) len = 1024;                 /* UMM signs short proofs only */
    memcpy(buf, prefix, 32); memcpy(buf + 32, msg, len);
    umm_sha512(buf, 32 + len, hash); reduce(r, hash);
    scalar_base(&p, r); pack_point(rs, &p);
    memcpy(buf, rs, 32); memcpy(buf + 32, pk, 32); memcpy(buf + 64, msg, len);
    umm_sha512(buf, 64 + len, hash); reduce(h, hash);
    int64_t x[64] = {0};
    for (int i = 0; i < 32; i++) x[i] = r[i];
    for (int i = 0; i < 32; i++)
        for (int j = 0; j < 32; j++) x[i + j] += (int64_t)h[i] * a[j];
    memcpy(sig, rs, 32);
    mod_l(sig + 32, x);
}

bool umm_read_key(const char *path, uint8_t seed[32]) {
    static const char *A = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    char text[256];
    FILE *f = fopen(path, "r");
    if (!f) return false;
    size_t n = fread(text, 1, sizeof text - 1, f);
    fclose(f);
    text[n] = '\0';
    if (strncmp(text, "ed25519:", 8) != 0) return false;
    uint32_t acc = 0; int bits = 0; size_t out = 0;
    for (const char *c = text + 8; *c; c++) {
        const char *v = strchr(A, *c);
        if (!v || !*c) continue;
        acc = (acc << 6) | (uint32_t)(v - A);
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            if (out >= 32) return false;
            seed[out++] = (uint8_t)(acc >> bits);
            acc &= (1u << bits) - 1;
        }
    }
    return out == 32;
}
