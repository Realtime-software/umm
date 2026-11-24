/*
 * umm_seal.c — sealed fields and match tokens (see umm_seal.h)
 *
 * SHA-256, HMAC-SHA256, ChaCha20, HChaCha20 and Poly1305 (26-bit limbs, in
 * the manner of poly1305-donna) written out here; kept in step with
 * umm-rust/src/seal.rs and umm/core/seal.py.
 */
#include "umm_seal.h"
#include "umm_tlv.h"
#include "umm_types.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <sys/time.h>

/* ── SHA-256 and HMAC ─────────────────────────────────────────────────────── */

static const uint32_t K256[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
};

static uint32_t ror(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }

static void sha256_block(uint32_t h[8], const uint8_t *p) {
    uint32_t w[64];
    for (int i = 0; i < 16; i++)
        w[i] = (uint32_t)p[4*i] << 24 | (uint32_t)p[4*i+1] << 16 | (uint32_t)p[4*i+2] << 8 | p[4*i+3];
    for (int i = 16; i < 64; i++) {
        uint32_t s0 = ror(w[i-15], 7) ^ ror(w[i-15], 18) ^ (w[i-15] >> 3);
        uint32_t s1 = ror(w[i-2], 17) ^ ror(w[i-2], 19) ^ (w[i-2] >> 10);
        w[i] = w[i-16] + s0 + w[i-7] + s1;
    }
    uint32_t a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], hh = h[7];
    for (int i = 0; i < 64; i++) {
        uint32_t t1 = hh + (ror(e, 6) ^ ror(e, 11) ^ ror(e, 25)) + ((e & f) ^ (~e & g)) + K256[i] + w[i];
        uint32_t t2 = (ror(a, 2) ^ ror(a, 13) ^ ror(a, 22)) + ((a & b) ^ (a & c) ^ (b & c));
        hh = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
    }
    h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
}

void umm_sha256(const uint8_t *msg, size_t len, uint8_t out[32]) {
    uint32_t h[8] = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                     0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};
    size_t off = 0;
    for (; off + 64 <= len; off += 64) sha256_block(h, msg + off);
    uint8_t tail[128] = {0};
    size_t rest = len - off;
    memcpy(tail, msg + off, rest);
    tail[rest] = 0x80;
    size_t tl = rest + 9 <= 64 ? 64 : 128;
    uint64_t bits = (uint64_t)len * 8;
    for (int i = 0; i < 8; i++) tail[tl - 1 - i] = (uint8_t)(bits >> (8 * i));
    sha256_block(h, tail);
    if (tl == 128) sha256_block(h, tail + 64);
    for (int i = 0; i < 8; i++) {
        out[4*i] = (uint8_t)(h[i] >> 24); out[4*i+1] = (uint8_t)(h[i] >> 16);
        out[4*i+2] = (uint8_t)(h[i] >> 8); out[4*i+3] = (uint8_t)h[i];
    }
}

void umm_hmac_sha256(const uint8_t *key, size_t key_len, const uint8_t *msg, size_t len,
                     uint8_t out[32]) {
    uint8_t k[64] = {0}, inner[32];
    if (key_len > 64) umm_sha256(key, key_len, k); else memcpy(k, key, key_len);
    uint8_t *buf = malloc(64 + (len > 32 ? len : 32));
    if (!buf) { memset(out, 0, 32); return; }
    for (int i = 0; i < 64; i++) buf[i] = k[i] ^ 0x36;
    memcpy(buf + 64, msg, len);
    umm_sha256(buf, 64 + len, inner);
    for (int i = 0; i < 64; i++) buf[i] = k[i] ^ 0x5c;
    memcpy(buf + 64, inner, 32);
    umm_sha256(buf, 96, out);
    free(buf);
}

/* ── ChaCha20, HChaCha20, Poly1305 ───────────────────────────────────────── */

static uint32_t rol(uint32_t x, int n) { return (x << n) | (x >> (32 - n)); }
static uint32_t le32(const uint8_t *b) {
    return (uint32_t)b[0] | (uint32_t)b[1] << 8 | (uint32_t)b[2] << 16 | (uint32_t)b[3] << 24;
}
static void put_le32(uint8_t *b, uint32_t v) {
    b[0] = (uint8_t)v; b[1] = (uint8_t)(v >> 8); b[2] = (uint8_t)(v >> 16); b[3] = (uint8_t)(v >> 24);
}

#define QR(a, b, c, d) \
    s[a] += s[b]; s[d] = rol(s[d] ^ s[a], 16); s[c] += s[d]; s[b] = rol(s[b] ^ s[c], 12); \
    s[a] += s[b]; s[d] = rol(s[d] ^ s[a], 8);  s[c] += s[d]; s[b] = rol(s[b] ^ s[c], 7)

static void rounds(uint32_t s[16]) {
    for (int i = 0; i < 10; i++) {
        QR(0, 4, 8, 12); QR(1, 5, 9, 13); QR(2, 6, 10, 14); QR(3, 7, 11, 15);
        QR(0, 5, 10, 15); QR(1, 6, 11, 12); QR(2, 7, 8, 13); QR(3, 4, 9, 14);
    }
}

static void init_state(uint32_t s[16], const uint8_t key[32]) {
    s[0] = 0x61707865; s[1] = 0x3320646e; s[2] = 0x79622d32; s[3] = 0x6b206574;
    for (int i = 0; i < 8; i++) s[4 + i] = le32(key + 4 * i);
}

void umm_chacha20_block(const uint8_t key[32], uint32_t counter, const uint8_t nonce[12],
                        uint8_t out[64]) {
    uint32_t init[16], s[16];
    init_state(init, key);
    init[12] = counter; init[13] = le32(nonce); init[14] = le32(nonce + 4); init[15] = le32(nonce + 8);
    memcpy(s, init, sizeof s);
    rounds(s);
    for (int i = 0; i < 16; i++) put_le32(out + 4 * i, s[i] + init[i]);
}

void umm_hchacha20(const uint8_t key[32], const uint8_t nonce16[16], uint8_t out[32]) {
    uint32_t s[16];
    init_state(s, key);
    for (int i = 0; i < 4; i++) s[12 + i] = le32(nonce16 + 4 * i);
    rounds(s);
    for (int i = 0; i < 4; i++) { put_le32(out + 4 * i, s[i]); put_le32(out + 16 + 4 * i, s[12 + i]); }
}

static void chacha20_xor(const uint8_t key[32], uint32_t counter, const uint8_t nonce[12],
                         const uint8_t *in, size_t len, uint8_t *out) {
    uint8_t ks[64];
    for (size_t off = 0; off < len; off += 64, counter++) {
        umm_chacha20_block(key, counter, nonce, ks);
        size_t n = len - off < 64 ? len - off : 64;
        for (size_t i = 0; i < n; i++) out[off + i] = in[off + i] ^ ks[i];
    }
}

void umm_poly1305(const uint8_t key[32], const uint8_t *msg, size_t len, uint8_t out[16]) {
    const uint32_t M = 0x3ffffff;
    uint32_t r0 = le32(key) & 0x3ffffff, r1 = (le32(key + 3) >> 2) & 0x3ffff03,
             r2 = (le32(key + 6) >> 4) & 0x3ffc0ff, r3 = (le32(key + 9) >> 6) & 0x3f03fff,
             r4 = (le32(key + 12) >> 8) & 0x00fffff;
    uint32_t s1 = r1 * 5, s2 = r2 * 5, s3 = r3 * 5, s4 = r4 * 5;
    uint32_t h0 = 0, h1 = 0, h2 = 0, h3 = 0, h4 = 0;
    for (size_t off = 0; off < len; off += 16) {
        uint8_t b[17] = {0};
        size_t n = len - off < 16 ? len - off : 16;
        memcpy(b, msg + off, n);
        b[n] = 1;
        uint32_t hibit = n == 16 ? (1u << 24) : 0;
        h0 += le32(b) & M; h1 += (le32(b + 3) >> 2) & M; h2 += (le32(b + 6) >> 4) & M;
        h3 += (le32(b + 9) >> 6) & M; h4 += (le32(b + 12) >> 8) | hibit;
        uint64_t d0 = (uint64_t)h0*r0 + (uint64_t)h1*s4 + (uint64_t)h2*s3 + (uint64_t)h3*s2 + (uint64_t)h4*s1;
        uint64_t d1 = (uint64_t)h0*r1 + (uint64_t)h1*r0 + (uint64_t)h2*s4 + (uint64_t)h3*s3 + (uint64_t)h4*s2;
        uint64_t d2 = (uint64_t)h0*r2 + (uint64_t)h1*r1 + (uint64_t)h2*r0 + (uint64_t)h3*s4 + (uint64_t)h4*s3;
        uint64_t d3 = (uint64_t)h0*r3 + (uint64_t)h1*r2 + (uint64_t)h2*r1 + (uint64_t)h3*r0 + (uint64_t)h4*s4;
        uint64_t d4 = (uint64_t)h0*r4 + (uint64_t)h1*r3 + (uint64_t)h2*r2 + (uint64_t)h3*r1 + (uint64_t)h4*r0;
        uint64_t c = d0 >> 26; h0 = (uint32_t)d0 & M;
        d1 += c; c = d1 >> 26; h1 = (uint32_t)d1 & M;
        d2 += c; c = d2 >> 26; h2 = (uint32_t)d2 & M;
        d3 += c; c = d3 >> 26; h3 = (uint32_t)d3 & M;
        d4 += c; c = d4 >> 26; h4 = (uint32_t)d4 & M;
        h0 += (uint32_t)c * 5; uint32_t c2 = h0 >> 26; h0 &= M; h1 += c2;
    }
    uint32_t c = h1 >> 26; h1 &= M;
    h2 += c; c = h2 >> 26; h2 &= M;
    h3 += c; c = h3 >> 26; h3 &= M;
    h4 += c; c = h4 >> 26; h4 &= M;
    h0 += c * 5; c = h0 >> 26; h0 &= M; h1 += c;
    uint32_t g0 = h0 + 5; c = g0 >> 26; g0 &= M;
    uint32_t g1 = h1 + c; c = g1 >> 26; g1 &= M;
    uint32_t g2 = h2 + c; c = g2 >> 26; g2 &= M;
    uint32_t g3 = h3 + c; c = g3 >> 26; g3 &= M;
    uint32_t g4 = h4 + c - (1u << 26);
    uint32_t mask = (g4 >> 31) - 1;
    g0 &= mask; g1 &= mask; g2 &= mask; g3 &= mask; g4 &= mask;
    mask = ~mask;
    h0 = (h0 & mask) | g0; h1 = (h1 & mask) | g1; h2 = (h2 & mask) | g2;
    h3 = (h3 & mask) | g3; h4 = (h4 & mask) | g4;
    uint32_t w0 = h0 | (h1 << 26), w1 = (h1 >> 6) | (h2 << 20),
             w2 = (h2 >> 12) | (h3 << 14), w3 = (h3 >> 18) | (h4 << 8);
    uint64_t f = (uint64_t)w0 + le32(key + 16);              put_le32(out, (uint32_t)f);
    f = (uint64_t)w1 + le32(key + 20) + (f >> 32);           put_le32(out + 4, (uint32_t)f);
    f = (uint64_t)w2 + le32(key + 24) + (f >> 32);           put_le32(out + 8, (uint32_t)f);
    f = (uint64_t)w3 + le32(key + 28) + (f >> 32);           put_le32(out + 12, (uint32_t)f);
}

static void aead_tag(const uint8_t otk[32], const uint8_t *aad, size_t aad_len,
                     const uint8_t *ct, size_t ct_len, uint8_t tag[16]) {
    size_t a = (aad_len + 15) & ~(size_t)15, c = (ct_len + 15) & ~(size_t)15;
    uint8_t *mac = calloc(1, a + c + 16);
    if (!mac) { memset(tag, 0, 16); return; }
    memcpy(mac, aad, aad_len);
    memcpy(mac + a, ct, ct_len);
    for (int i = 0; i < 8; i++) {
        mac[a + c + i] = (uint8_t)((uint64_t)aad_len >> (8 * i));
        mac[a + c + 8 + i] = (uint8_t)((uint64_t)ct_len >> (8 * i));
    }
    umm_poly1305(otk, mac, a + c + 16, tag);
    free(mac);
}

static void subkey(const uint8_t key[32], const uint8_t nonce[24], uint8_t k[32], uint8_t n[12]) {
    umm_hchacha20(key, nonce, k);
    memset(n, 0, 4);
    memcpy(n + 4, nonce + 16, 8);
}

size_t umm_xchacha_encrypt(const uint8_t key[32], const uint8_t nonce[24],
                           const uint8_t *plain, size_t len, const uint8_t *aad, size_t aad_len,
                           uint8_t *out) {
    uint8_t k[32], n[12], block[64];
    subkey(key, nonce, k, n);
    umm_chacha20_block(k, 0, n, block);
    chacha20_xor(k, 1, n, plain, len, out);
    aead_tag(block, aad, aad_len, out, len, out + len);
    return len + 16;
}

bool umm_xchacha_decrypt(const uint8_t key[32], const uint8_t nonce[24],
                         const uint8_t *sealed, size_t len, const uint8_t *aad, size_t aad_len,
                         uint8_t *out) {
    if (len < 16) return false;
    uint8_t k[32], n[12], block[64], tag[16];
    subkey(key, nonce, k, n);
    umm_chacha20_block(k, 0, n, block);
    aead_tag(block, aad, aad_len, sealed, len - 16, tag);
    uint8_t d = 0;
    for (int i = 0; i < 16; i++) d |= tag[i] ^ sealed[len - 16 + i];
    if (d) return false;
    chacha20_xor(k, 1, n, sealed, len - 16, out);
    return true;
}

/* ── keys, seals, tokens ──────────────────────────────────────────────────── */

bool umm_seal_read_key(const char *path, uint8_t key[32]) {
    static const char *A = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    char text[256];
    FILE *f = fopen(path, "r");
    if (!f) return false;
    size_t n = fread(text, 1, sizeof text - 1, f);
    fclose(f);
    text[n] = '\0';
    if (strncmp(text, "xchacha20:", 10) != 0) return false;
    uint32_t acc = 0; int bits = 0; size_t out = 0;
    for (const char *c = text + 10; *c; c++) {
        const char *v = strchr(A, *c);
        if (!v) continue;
        acc = (acc << 6) | (uint32_t)(v - A);
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            if (out >= 32) return false;
            key[out++] = (uint8_t)(acc >> bits);
            acc &= (1u << bits) - 1;
        }
    }
    return out == 32;
}

static void derive(const uint8_t key[32], const char *purpose, uint8_t out[32]) {
    char label[32];
    snprintf(label, sizeof label, "UMM-SEAL-%s", purpose);
    umm_hmac_sha256(key, 32, (const uint8_t *)label, strlen(label), out);
}

static size_t make_aad(uint8_t *aad, int32_t mtype, int32_t subtype, const char *name) {
    size_t nl = strlen(name);
    memcpy(aad, "UMM-SEAL\0", 9);
    uint32_t m = (uint32_t)mtype, s = (uint32_t)subtype;
    for (int i = 0; i < 4; i++) { aad[9 + i] = (uint8_t)(m >> (24 - 8 * i)); aad[13 + i] = (uint8_t)(s >> (24 - 8 * i)); }
    memcpy(aad + 17, name, nl);
    return 17 + nl;
}

static bool random_bytes(uint8_t *b, size_t n) {
    FILE *f = fopen("/dev/urandom", "rb");
    if (!f) return false;
    bool ok = fread(b, 1, n, f) == n;
    fclose(f);
    return ok;
}

bool umm_seal(const uint8_t key[32], const char *name, int32_t mtype, int32_t subtype,
              const uint8_t *fields, size_t fields_len,
              uint8_t *out, size_t out_size, size_t *off) {
    size_t nl = strlen(name);
    if (nl == 0 || nl > 64) return false;
    /* plain = UTime (when sealed) + the fields */
    size_t plen = 0, cap = 64 + fields_len;
    uint8_t *plain = malloc(cap), *ct = malloc(cap + 16), *inner = malloc(cap + 256);
    bool ok = false;
    if (!plain || !ct || !inner) goto done;
    struct timeval tv;
    gettimeofday(&tv, NULL);
    uint8_t ut[12] = {0};
    uint32_t secs = (uint32_t)tv.tv_sec; uint16_t ms = (uint16_t)(tv.tv_usec / 1000);
    ut[0] = (uint8_t)(secs >> 24); ut[1] = (uint8_t)(secs >> 16); ut[2] = (uint8_t)(secs >> 8); ut[3] = (uint8_t)secs;
    ut[4] = (uint8_t)(ms >> 8); ut[5] = (uint8_t)ms;
    if (!tlv_encode(plain, cap, &plen, TLV_UTIME, 0, 0, ut, 12)) goto done;
    memcpy(plain + plen, fields, fields_len);
    plen += fields_len;

    uint8_t k[32], nonce[24], aad[17 + 65];
    if (!random_bytes(nonce, 24)) goto done;
    derive(key, "ENC", k);
    size_t alen = make_aad(aad, mtype, subtype, name);
    size_t clen = umm_xchacha_encrypt(k, nonce, plain, plen, aad, alen, ct);

    size_t ilen = 0;
    if (!tlv_encode_string(inner, cap + 256, &ilen, name, 0, 0)) goto done;
    if (!tlv_encode(inner, cap + 256, &ilen, TLV_RAW, 0, 0, nonce, 24)) goto done;
    if (!tlv_encode(inner, cap + 256, &ilen, TLV_RAW, 0, 0, ct, (uint32_t)clen)) goto done;
    ok = tlv_encode(out, out_size, off, TLV_SEALED, 0, 0, inner, (uint32_t)ilen);
done:
    free(plain); free(ct); free(inner);
    return ok;
}

static bool seal_parts(const uint8_t *value, size_t value_len, UMMTLV *name, UMMTLV *nonce, UMMTLV *ct) {
    size_t off = 0;
    return tlv_decode_one(value, value_len, &off, name) && name->type_id == TLV_STRING &&
           tlv_decode_one(value, value_len, &off, nonce) && nonce->type_id == TLV_RAW &&
           nonce->length == 24 &&
           tlv_decode_one(value, value_len, &off, ct) && ct->type_id == TLV_RAW;
}

void umm_seal_name(const uint8_t *value, size_t value_len, char *name_out, size_t name_size) {
    UMMTLV n, no, c;
    name_out[0] = '\0';
    if (!seal_parts(value, value_len, &n, &no, &c)) return;
    size_t l = 0;
    while (l < n.length && n.value[l]) l++;
    if (l >= name_size) l = name_size - 1;
    memcpy(name_out, n.value, l);
    name_out[l] = '\0';
}

int umm_seal_open(const uint8_t key[32], const char *name, int32_t mtype, int32_t subtype,
                  const uint8_t *value, size_t value_len,
                  uint8_t *out, size_t out_size, size_t *out_len, double *sealed_at) {
    UMMTLV n, nonce, ct;
    if (!seal_parts(value, value_len, &n, &nonce, &ct) || ct.length < 16) return -1;
    char have[66];
    umm_seal_name(value, value_len, have, sizeof have);
    if (strcmp(have, name) != 0) return -2;
    uint8_t k[32], aad[17 + 65];
    derive(key, "ENC", k);
    size_t alen = make_aad(aad, mtype, subtype, name);
    uint8_t *plain = malloc(ct.length);
    if (!plain) return -4;
    if (!umm_xchacha_decrypt(k, nonce.value, ct.value, ct.length, aad, alen, plain)) {
        free(plain);
        return -3;
    }
    size_t plen = ct.length - 16, off = 0;
    UMMTLV ut;
    if (!tlv_decode_one(plain, plen, &off, &ut) || ut.type_id != TLV_UTIME || ut.length < 6) {
        free(plain);
        return -1;
    }
    if (sealed_at)
        *sealed_at = (double)((uint32_t)ut.value[0] << 24 | (uint32_t)ut.value[1] << 16 |
                              (uint32_t)ut.value[2] << 8 | ut.value[3]) +
                     ((ut.value[4] << 8) | ut.value[5]) / 1000.0;
    if (plen - off > out_size) { free(plain); return -4; }
    memcpy(out, plain + off, plen - off);
    *out_len = plen - off;
    free(plain);
    return 0;
}

bool umm_seal_check_replay(UMMReplayGuard *g, const uint8_t *value, size_t value_len,
                           double sealed_at) {
    UMMTLV n, nonce, ct;
    if (!seal_parts(value, value_len, &n, &nonce, &ct)) return false;
    struct timeval tv;
    gettimeofday(&tv, NULL);
    double now = tv.tv_sec + tv.tv_usec / 1e6;
    if (sealed_at < now - UMM_SEAL_WINDOW || sealed_at > now + UMM_SEAL_WINDOW) return false;
    for (int i = 0; i < g->count; i++)
        if (memcmp(g->nonce[i], nonce.value, 24) == 0) return false;
    memcpy(g->nonce[g->next], nonce.value, 24);
    g->next = (g->next + 1) % 64;
    if (g->count < 64) g->count++;
    return true;
}

bool umm_seal_token(const uint8_t key[32], uint32_t type_id, uint32_t meta,
                    const uint8_t *value, size_t value_len, uint32_t slot, uint32_t match,
                    uint8_t *out, size_t out_size, size_t *off) {
    if (slot > 15) return false;
    uint8_t k[32], t[32];
    derive(key, "TOKEN", k);
    uint8_t *m = malloc(8 + value_len);
    if (!m) return false;
    for (int i = 0; i < 4; i++) { m[i] = (uint8_t)(type_id >> (24 - 8 * i)); m[4 + i] = (uint8_t)(meta >> (24 - 8 * i)); }
    memcpy(m + 8, value, value_len);
    umm_hmac_sha256(k, 32, m, 8 + value_len, t);
    free(m);
    return tlv_encode(out, out_size, off, TLV_RAW, match, UMM_SEAL_META_TOKEN + slot, t, 16);
}
