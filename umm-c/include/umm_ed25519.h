/*
 * umm_ed25519.h — Ed25519 signing (RFC 8032 §5.1) and SHA-512
 *
 * What an agent needs to prove an identity when attaching through an
 * authenticating link (umm_link --auth): one signature per attach.  Plain
 * C, no dependencies; not constant-time.  Checked against RFC 8032's test
 * vectors by `make test-ed25519`.
 */
#ifndef UMM_ED25519_H
#define UMM_ED25519_H

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>

/** SHA-512 of msg[0..len) into out[64]. */
void umm_sha512(const uint8_t *msg, size_t len, uint8_t out[64]);

/** The 32-byte public key for a 32-byte private key (seed). */
void umm_ed25519_public_key(const uint8_t seed[32], uint8_t pk[32]);

/** A 64-byte signature of msg[0..len). */
void umm_ed25519_sign(const uint8_t seed[32], const uint8_t *msg, size_t len,
                      uint8_t sig[64]);

/** Read a key file written by `runumm identity new NAME` ("ed25519:" + base64).
 *  Returns false if it cannot be read or is not a 32-byte ed25519 key. */
bool umm_read_key(const char *path, uint8_t seed[32]);

#endif
