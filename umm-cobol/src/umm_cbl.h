/**
 * umm_cbl.h  —  COBOL-callable veneer over the umm-c agent library.
 *
 * These entry points are shaped for GnuCOBOL's CALL convention: every
 * argument is passed BY REFERENCE (i.e. as a pointer), matching a COBOL
 *   CALL "umm_cbl_xxx" USING field-1 field-2 ...
 *
 * The shim owns a single global agent, which is all a one-service
 * process needs.  It hides the wire format entirely: the service
 * receives already-decoded native values (C double / int) and hands
 * back a formatted string plus packed-decimal (COMP-3 / BCD) bytes.
 *
 * (c) Philip Braham.  Business Source Licence 1.1 - see LICENSE.
 */
#ifndef UMM_CBL_H
#define UMM_CBL_H

#ifdef __cplusplus
extern "C" {
#endif

/* Connect and attach.  name/host are COBOL PIC X fields (space-padded;
 * trailing spaces trimmed).  *port is a native int (COMP-5).
 * Returns 1 on success, 0 on failure. */
int umm_cbl_connect(const char *name, const char *host, const int *port);

/* Register this service's request subscription on the APP channel.
 * Returns the registration id (>0) or 0 on failure. */
int umm_cbl_register_request(const int *mtype, const int *subtype);

/* Block until one request arrives, then return its decoded fields:
 *   *a, *b   the two operands (first two Float TLVs, in order)
 *   *op      operation code (first Int TLV): 0=ADD 1=SUB 2=MUL 3=DIV
 *   *scale   decimal places / "format" (second Int TLV)
 *   *valid   1 if two floats were present, else 0
 * Returns 0 on a delivered request, -1 on disconnect/error. */
int umm_cbl_wait_request(double *a, double *b,
                         int *op, int *scale, int *valid);

/* Publish the reply on (request-mtype, *resp_subtype, APP).  Payload:
 *   String(text)        meta=0   human-readable formatted result
 *   Int(scale)          meta=1   decimal places
 *   Int(status)         meta=2   0=ok 1=div-by-zero 2=overflow 3=bad-op
 *   Raw(packed_len)     meta=3   the COMP-3 packed-decimal (BCD) bytes
 * Returns 0 on success, -1 on failure. */
int umm_cbl_reply(const int *resp_subtype,
                  const char *text,   const int *text_len,
                  const char *packed, const int *packed_len,
                  const int *scale,   const int *status);

/* ── multi-subtype dispatch ────────────────────────────────────────────
 * A service that answers more than one request subtype registers each with
 * umm_cbl_register_request, then loops on umm_cbl_wait (instead of
 * umm_cbl_wait_request) to learn which subtype arrived, and pulls the decoded
 * fields with the matching getter.  umm_cbl_wait_request still works for a
 * single-subtype arithmetic service and is kept for compatibility. */

/* Block until one request arrives on any registered subscription.
 * *subtype receives the arrived subtype so the caller can dispatch.
 * Returns 0 on a delivered request, -1 on disconnect/error. */
int umm_cbl_wait(int *subtype);

/* Pull the last request decoded as the arithmetic shape (two Floats + two
 * Ints).  Call after umm_cbl_wait when *subtype is the arithmetic request. */
int umm_cbl_get_arith(double *a, double *b, int *op, int *scale, int *valid);

/* Pull the last request decoded as a single number: the first Int or Float
 * TLV is *value; an Int following it (if any) is *scale (else 0).  *is_float
 * is 1 if the value arrived as a Float, 0 if as an Int.  *valid is 1 if a
 * number was present.  Call after umm_cbl_wait for the convert request. */
int umm_cbl_get_value(double *value, int *scale, int *is_float, int *valid);

/* Publish a BCD-conversion reply on (request-mtype, *resp_subtype, APP):
 *   String(decimal)  meta=0  signed decimal text, e.g. "-12.34"
 *   String(bcd_hex)  meta=1  packed bytes as uppercase hex, e.g. "00..205C"
 *   Int(status)      meta=2  0=ok, non-zero=error
 *   Raw(packed)      meta=3  the COMP-3 packed-decimal (BCD) bytes verbatim
 * The hex string is derived from packed/packed_len by the shim.
 * Returns 0 on success, -1 on failure. */
int umm_cbl_reply_bcd(const int *resp_subtype,
                      const char *decimal, const int *decimal_len,
                      const char *packed,  const int *packed_len,
                      const int *status);

/* ── generic TLV access (for any COBOL agent) ──────────────────────────
 * After umm_cbl_wait, a request's fields can be pulled by position and type:
 * the Nth Int, the Nth Float, the first String, the first Raw.  Build a reply
 * of any shape with reply_start … reply_int/string/raw … reply_send.  These
 * coexist with the decimal-specific helpers above; an agent uses whichever
 * suits it. */

/* Fetch the *index-th (0-based) Int / Float TLV of the last request into *out.
 * Returns 1 if that field was present, 0 otherwise (out untouched). */
int umm_cbl_arg_int(const int *index, int *out);
int umm_cbl_arg_float(const int *index, double *out);

/* Copy the first String TLV of the last request into a COBOL PIC X(*buflen)
 * field, space-padded like COBOL.  Returns 1 if a string was present. */
int umm_cbl_arg_string(char *buf, const int *buflen);

/* Build and send a reply of arbitrary shape on (request-mtype, subtype, APP).
 * Call reply_start once, then any number of reply_int/string/raw (each with
 * its meta word), then reply_send.  *len is the byte length for string/raw. */
int umm_cbl_reply_start(const int *resp_subtype);
int umm_cbl_reply_int(const int *val, const int *meta);
int umm_cbl_reply_string(const char *str, const int *len, const int *meta);
int umm_cbl_reply_raw(const char *bytes, const int *len, const int *meta);
int umm_cbl_reply_send(void);

/* Override *port and the NUL-terminated host/name buffers in place from
 * --router/--host, --port and --name found in a command-line string (as
 * returned by COBOL's ACCEPT FROM COMMAND-LINE; space-padded, length
 * cmdline_len).  A flag that is absent leaves its target unchanged, so the
 * caller sets defaults first.  host/name are written NUL-terminated within
 * their capacities (which include room for the NUL). */
void umm_cbl_apply_cli(const char *cmdline, const int *cmdline_len,
                       char *host, const int *host_cap,
                       int  *port,
                       char *name, const int *name_cap);

/* Detach and close. */
void umm_cbl_disconnect(void);

#ifdef __cplusplus
}
#endif

#endif /* UMM_CBL_H */
