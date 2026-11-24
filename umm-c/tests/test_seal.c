/* make test-seal: umm_seal against RFC 8439, the XChaCha draft and RFC 4231,
 * and a seal/open round trip with refusals. */
#include "umm_seal.h"
#include "umm_tlv.h"
#include "umm_types.h"
#include <stdio.h>
#include <string.h>

static void unhex(const char *s, uint8_t *o) { for (size_t i = 0; s[2*i]; i++) sscanf(s + 2*i, "%2hhx", &o[i]); }
static int fails;
static void check(const char *what, bool ok) { printf("%s: %s\n", what, ok ? "ok" : "FAIL"); fails += !ok; }

int main(void) {
    uint8_t key[32], nonce[12], aad[12], otk[64], ct[200], tag[16], h[32], want[32];
    for (int i = 0; i < 32; i++) key[i] = (uint8_t)(0x80 + i);
    unhex("070000004041424344454647", nonce); unhex("50515253c0c1c2c3c4c5c6c7", aad);
    const char *pt = "Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it.";
    size_t n = strlen(pt);
    /* RFC 8439 2.8.2 through the primitives */
    umm_chacha20_block(key, 0, nonce, otk);
    uint8_t ks[64];
    for (size_t off = 0; off < n; off += 64) {
        umm_chacha20_block(key, 1 + (uint32_t)(off / 64), nonce, ks);
        for (size_t i = 0; i < 64 && off + i < n; i++) ct[off + i] = (uint8_t)pt[off + i] ^ ks[i];
    }
    uint8_t mac[16 + 128 + 16] = {0};
    memcpy(mac, aad, 12); memcpy(mac + 16, ct, n);
    mac[16 + 128] = 12; mac[16 + 128 + 8] = (uint8_t)n;
    umm_poly1305(otk, mac, sizeof mac, tag);
    unhex("d31a8d34648e60db7b86afbc53ef7ec2", want);
    check("rfc8439 ciphertext", memcmp(ct, want, 16) == 0);
    unhex("1ae10b594f09e26a7e902ecbd0600691", want);
    check("rfc8439 tag", memcmp(tag, want, 16) == 0);
    uint8_t k2[32], n16[16];
    for (int i = 0; i < 32; i++) k2[i] = (uint8_t)i;
    unhex("000000090000004a0000000031415927", n16);
    umm_hchacha20(k2, n16, h);
    unhex("82413b4227b27bfed30e42508a877d73a0f9e4d58a74a853c12ec41326d3ecdc", want);
    check("hchacha20", memcmp(h, want, 32) == 0);
    umm_hmac_sha256((const uint8_t *)"Jefe", 4, (const uint8_t *)"what do ya want for nothing?", 28, h);
    unhex("5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843", want);
    check("hmac-sha256 (rfc4231)", memcmp(h, want, 32) == 0);
    /* seal, open, refuse */
    uint8_t fields[64], out[512], back[512]; size_t flen = 0, olen = 0, blen = 0; double at = 0;
    tlv_encode_int(fields, sizeof fields, &flen, 3, MWORD_NONE, META_NONE);
    check("seal", umm_seal(key, "door", 5001, 101, fields, flen, out, sizeof out, &olen));
    UMMTLV s; size_t off = 0; tlv_decode_one(out, olen, &off, &s);
    check("open", umm_seal_open(key, "door", 5001, 101, s.value, s.length, back, sizeof back, &blen, &at) == 0
          && blen == flen && memcmp(back, fields, flen) == 0);
    check("moved seal refused", umm_seal_open(key, "door", 5001, 102, s.value, s.length, back, sizeof back, &blen, &at) == -3);
    check("other key name refused", umm_seal_open(key, "gate", 5001, 101, s.value, s.length, back, sizeof back, &blen, &at) == -2);
    /* the match token Python gives for Int 3 under this key */
    uint8_t iv[4] = {0, 0, 0, 3}, tok[64]; size_t tlen = 0; UMMTLV tt; size_t toff = 0;
    umm_seal_token(key, TLV_INT, 0, iv, 4, 0, 0, tok, sizeof tok, &tlen);
    tlv_decode_one(tok, tlen, &toff, &tt);
    unhex("91bcb2fe23915d9df2d6214604e026fe", want);
    check("token matches python", tt.length == 16 && memcmp(tt.value, want, 16) == 0 && tt.meta == UMM_SEAL_META_TOKEN);
    UMMReplayGuard g = {0};
    check("replay guard", umm_seal_check_replay(&g, s.value, s.length, at) && !umm_seal_check_replay(&g, s.value, s.length, at));
    return fails ? 1 : 0;
}
