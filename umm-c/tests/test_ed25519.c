/* RFC 8032 §7.1 test vectors for umm_ed25519 (make test-ed25519) */
#include "umm_ed25519.h"
#include <stdio.h>
#include <string.h>

static void unhex(const char *s, uint8_t *out) {
    for (size_t i = 0; s[2 * i]; i++) sscanf(s + 2 * i, "%2hhx", &out[i]);
}

int main(void) {
    static const char *v[][4] = {
        {"9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
         "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"},
        {"4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
         "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
         "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"},
        {"c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
         "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
         "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"},
    };
    int fails = 0;
    for (int k = 0; k < 3; k++) {
        uint8_t seed[32], pk[32], want_pk[32], msg[8], sig[64], want_sig[64];
        unhex(v[k][0], seed); unhex(v[k][1], want_pk); unhex(v[k][3], want_sig);
        size_t ml = strlen(v[k][2]) / 2; unhex(v[k][2], msg);
        umm_ed25519_public_key(seed, pk);
        umm_ed25519_sign(seed, msg, ml, sig);
        bool ok = !memcmp(pk, want_pk, 32) && !memcmp(sig, want_sig, 64);
        printf("vector %d: %s\n", k + 1, ok ? "ok" : "FAIL");
        fails += !ok;
    }
    uint8_t h[64];
    umm_sha512((const uint8_t *)"abc", 3, h);
    bool ok = h[0] == 0xdd && h[1] == 0xaf && h[63] == 0x9f;
    printf("sha512: %s\n", ok ? "ok" : "FAIL");
    fails += !ok;
    return fails ? 1 : 0;
}
