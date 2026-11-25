/*
 * umm_seal.h — sealed fields and match tokens (security stage 4, Security Guide, Chapter 17)
 *
 * Fields encrypted with a named key: the message stays visible on the bus,
 * but only holders of the key can read the sealed fields, and nobody can
 * alter them unseen.  XChaCha20-Poly1305, bound to the message's mtype,
 * subtype and key name — the same format as umm/core/seal.py.  Plain C, no
 * dependencies; nonces from /dev/urandom.  `make test-seal` checks it against
 * RFC 8439.
 *
 *   uint8_t key[32];
 *   umm_seal_read_key("keys/seal/door.key", key);
 *   uint8_t fields[64]; size_t flen = 0;
 *   tlv_encode_int(fields, sizeof fields, &flen, 3, MWORD_NONE, META_NONE);
 *   uint8_t pay[256]; size_t plen = 0;
 *   umm_seal(key, "door", 5001, 101, fields, flen, pay, sizeof pay, &plen);
 *   umm_agent_send(ag, 5001, 101, CHAN_APP, 0, pay, plen);
 */
#ifndef UMM_SEAL_H
#define UMM_SEAL_H

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>

#define UMM_SEAL_META_TOKEN 0x55430010u    /* + slot 0-15 */
#define UMM_SEAL_WINDOW     300.0          /* seconds a seal is accepted for */

/* Read keys/seal/NAME.key ("xchacha20:" + base64).  False if unreadable. */
bool umm_seal_read_key(const char *path, uint8_t key[32]);

/* Append a Sealed TLV (type 21) holding `fields` (encoded TLVs) to out at
 * *off, for a message (mtype, subtype).  False if out is too small or no
 * random nonce could be had. */
bool umm_seal(const uint8_t key[32], const char *name, int32_t mtype, int32_t subtype,
              const uint8_t *fields, size_t fields_len,
              uint8_t *out, size_t out_size, size_t *off);

/* Open a Sealed TLV's value (the three fields inside it).  On success the
 * sealed fields (encoded TLVs) are copied to out, *out_len is set, and
 * *sealed_at (if not NULL) is the seal time.  name is the key's name: a seal
 * made with another key name is refused.  Returns 0, or -1 malformed,
 * -2 another key's seal, -3 does not open (altered, wrong key, other message),
 * -4 out too small. */
int umm_seal_open(const uint8_t key[32], const char *name, int32_t mtype, int32_t subtype,
                  const uint8_t *value, size_t value_len,
                  uint8_t *out, size_t out_size, size_t *out_len, double *sealed_at);

/* The key name of a Sealed TLV's value, copied to name_out ("" if malformed). */
void umm_seal_name(const uint8_t *value, size_t value_len, char *name_out, size_t name_size);

/* Replay check for agents that act on seals: refuses a seal sealed more than
 * UMM_SEAL_WINDOW seconds from now, or one whose nonce was seen before. */
typedef struct {
    uint8_t nonce[64][24];
    int     next, count;
} UMMReplayGuard;
bool umm_seal_check_replay(UMMReplayGuard *g, const uint8_t *value, size_t value_len,
                           double sealed_at);

/* Append the match token of a field's value: a Raw TLV, meta
 * UMM_SEAL_META_TOKEN + slot, for sending beside the seal or subscribing. */
bool umm_seal_token(const uint8_t key[32], uint32_t type_id, uint32_t meta,
                    const uint8_t *value, size_t value_len, uint32_t slot, uint32_t match,
                    uint8_t *out, size_t out_size, size_t *off);

/* The primitives, for tests. */
void umm_sha256(const uint8_t *msg, size_t len, uint8_t out[32]);
void umm_hmac_sha256(const uint8_t *key, size_t key_len, const uint8_t *msg, size_t len,
                     uint8_t out[32]);
void umm_chacha20_block(const uint8_t key[32], uint32_t counter, const uint8_t nonce[12],
                        uint8_t out[64]);
void umm_hchacha20(const uint8_t key[32], const uint8_t nonce16[16], uint8_t out[32]);
void umm_poly1305(const uint8_t key[32], const uint8_t *msg, size_t len, uint8_t out[16]);
size_t umm_xchacha_encrypt(const uint8_t key[32], const uint8_t nonce[24],
                           const uint8_t *plain, size_t len, const uint8_t *aad, size_t aad_len,
                           uint8_t *out);                      /* out: len + 16 bytes */
bool umm_xchacha_decrypt(const uint8_t key[32], const uint8_t nonce[24],
                         const uint8_t *sealed, size_t len, const uint8_t *aad, size_t aad_len,
                         uint8_t *out);                        /* out: len - 16 bytes */

#endif
