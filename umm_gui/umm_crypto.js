/*
 * umm_crypto.js — what the console needs to log in with a password identity
 * =========================================================================
 * The browser turns the password into the identity's key and signs the
 * challenge itself, so the password never leaves the page (umm.core.identity):
 *
 *   seed  = scrypt(NFC(password), "UMM-PW\0" + salt + name, N=2^15, r=8, p=1, 32)
 *   proof = Ed25519-sign(seed, "UMM-ATTACH\0" + challenge + router(4) + attach(4) + name)
 *
 * Plain JavaScript (SHA-256, HMAC, PBKDF2, scrypt, SHA-512, Ed25519 from RFC
 * 7914 and RFC 8032): browsers keep WebCrypto from pages loaded over plain
 * http, which is how the console is reached from another machine.  Checked
 * against the Python implementation in tests/test_console_login.py.
 */
(function (root) {
  'use strict';

  // ── bytes ──────────────────────────────────────────────────────────────────
  function utf8(s) {
    const out = [];
    for (const ch of s) {
      let c = ch.codePointAt(0);
      if (c < 0x80) out.push(c);
      else if (c < 0x800) out.push(0xc0 | c >> 6, 0x80 | c & 63);
      else if (c < 0x10000) out.push(0xe0 | c >> 12, 0x80 | c >> 6 & 63, 0x80 | c & 63);
      else out.push(0xf0 | c >> 18, 0x80 | c >> 12 & 63, 0x80 | c >> 6 & 63, 0x80 | c & 63);
    }
    return new Uint8Array(out);
  }
  function concat(...parts) {
    let n = 0; for (const p of parts) n += p.length;
    const out = new Uint8Array(n); let o = 0;
    for (const p of parts) { out.set(p, o); o += p.length; }
    return out;
  }
  const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  function toB64(b) {
    let s = '';
    for (let i = 0; i < b.length; i += 3) {
      const n = b[i] << 16 | (b[i + 1] || 0) << 8 | (b[i + 2] || 0);
      s += B64[n >> 18 & 63] + B64[n >> 12 & 63] +
           (i + 1 < b.length ? B64[n >> 6 & 63] : '=') + (i + 2 < b.length ? B64[n & 63] : '=');
    }
    return s;
  }
  function fromB64(s) {
    s = s.replace(/[^A-Za-z0-9+/]/g, '');
    const out = [];
    for (let i = 0; i < s.length; i += 4) {
      const n = (B64.indexOf(s[i]) << 18) | (B64.indexOf(s[i + 1]) << 12) |
                ((i + 2 < s.length ? B64.indexOf(s[i + 2]) : 0) << 6) |
                (i + 3 < s.length ? B64.indexOf(s[i + 3]) : 0);
      out.push(n >> 16 & 255);
      if (i + 2 < s.length) out.push(n >> 8 & 255);
      if (i + 3 < s.length) out.push(n & 255);
    }
    return new Uint8Array(out);
  }
  function hex(b) { return Array.from(b, x => x.toString(16).padStart(2, '0')).join(''); }

  // ── SHA-256 ────────────────────────────────────────────────────────────────
  const K256 = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
  function sha256(msg) {
    const l = msg.length, nb = ((l + 9 + 63) >> 6) << 6;
    const m = new Uint8Array(nb); m.set(msg); m[l] = 0x80;
    const bits = l * 8;
    m[nb - 4] = bits >>> 24; m[nb - 3] = bits >>> 16; m[nb - 2] = bits >>> 8; m[nb - 1] = bits;
    m[nb - 8] = Math.floor(l / 0x20000000);
    const H = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                               0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
    const W = new Uint32Array(64);
    for (let off = 0; off < nb; off += 64) {
      for (let i = 0; i < 16; i++)
        W[i] = m[off + 4 * i] << 24 | m[off + 4 * i + 1] << 16 | m[off + 4 * i + 2] << 8 | m[off + 4 * i + 3];
      for (let i = 16; i < 64; i++) {
        const a = W[i - 15], b = W[i - 2];
        const s0 = (a >>> 7 | a << 25) ^ (a >>> 18 | a << 14) ^ (a >>> 3);
        const s1 = (b >>> 17 | b << 15) ^ (b >>> 19 | b << 13) ^ (b >>> 10);
        W[i] = W[i - 16] + s0 + W[i - 7] + s1;
      }
      let a = H[0], b = H[1], c = H[2], d = H[3], e = H[4], f = H[5], g = H[6], h = H[7];
      for (let i = 0; i < 64; i++) {
        const S1 = (e >>> 6 | e << 26) ^ (e >>> 11 | e << 21) ^ (e >>> 25 | e << 7);
        const t1 = (h + S1 + (e & f ^ ~e & g) + K256[i] + W[i]) | 0;
        const S0 = (a >>> 2 | a << 30) ^ (a >>> 13 | a << 19) ^ (a >>> 22 | a << 10);
        const t2 = (S0 + (a & b ^ a & c ^ b & c)) | 0;
        h = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
      }
      H[0] += a; H[1] += b; H[2] += c; H[3] += d; H[4] += e; H[5] += f; H[6] += g; H[7] += h;
    }
    const out = new Uint8Array(32);
    for (let i = 0; i < 8; i++) {
      out[4 * i] = H[i] >>> 24; out[4 * i + 1] = H[i] >>> 16; out[4 * i + 2] = H[i] >>> 8; out[4 * i + 3] = H[i];
    }
    return out;
  }

  function hmac256(key, msg) {
    if (key.length > 64) key = sha256(key);
    const k = new Uint8Array(64); k.set(key);
    const ip = k.map(x => x ^ 0x36), op = k.map(x => x ^ 0x5c);
    return sha256(concat(op, sha256(concat(ip, msg))));
  }

  // PBKDF2-HMAC-SHA256 with one iteration (all scrypt needs)
  function pbkdf2_1(pw, salt, len) {
    const out = new Uint8Array(len);
    for (let i = 1, o = 0; o < len; i++, o += 32) {
      const t = hmac256(pw, concat(salt, new Uint8Array([i >>> 24, i >>> 16, i >>> 8, i])));
      out.set(t.subarray(0, Math.min(32, len - o)), o);
    }
    return out;
  }

  // ── scrypt (RFC 7914) ──────────────────────────────────────────────────────
  function salsa8(B, x) {
    x.set(B);
    for (let i = 0; i < 8; i += 2) {
      const R = (a, b) => (a << b) | (a >>> (32 - b));
      x[4] ^= R(x[0] + x[12], 7); x[8] ^= R(x[4] + x[0], 9); x[12] ^= R(x[8] + x[4], 13); x[0] ^= R(x[12] + x[8], 18);
      x[9] ^= R(x[5] + x[1], 7); x[13] ^= R(x[9] + x[5], 9); x[1] ^= R(x[13] + x[9], 13); x[5] ^= R(x[1] + x[13], 18);
      x[14] ^= R(x[10] + x[6], 7); x[2] ^= R(x[14] + x[10], 9); x[6] ^= R(x[2] + x[14], 13); x[10] ^= R(x[6] + x[2], 18);
      x[3] ^= R(x[15] + x[11], 7); x[7] ^= R(x[3] + x[15], 9); x[11] ^= R(x[7] + x[3], 13); x[15] ^= R(x[11] + x[7], 18);
      x[1] ^= R(x[0] + x[3], 7); x[2] ^= R(x[1] + x[0], 9); x[3] ^= R(x[2] + x[1], 13); x[0] ^= R(x[3] + x[2], 18);
      x[6] ^= R(x[5] + x[4], 7); x[7] ^= R(x[6] + x[5], 9); x[4] ^= R(x[7] + x[6], 13); x[5] ^= R(x[4] + x[7], 18);
      x[11] ^= R(x[10] + x[9], 7); x[8] ^= R(x[11] + x[10], 9); x[9] ^= R(x[8] + x[11], 13); x[10] ^= R(x[9] + x[8], 18);
      x[12] ^= R(x[15] + x[14], 7); x[13] ^= R(x[12] + x[15], 9); x[14] ^= R(x[13] + x[12], 13); x[15] ^= R(x[14] + x[13], 18);
    }
    for (let i = 0; i < 16; i++) B[i] = (B[i] + x[i]) | 0;
  }
  function blockMix(B, Y, r, x, t) {     // B: 32r words
    t.set(B.subarray((2 * r - 1) * 16, 2 * r * 16));
    for (let i = 0; i < 2 * r; i++) {
      for (let j = 0; j < 16; j++) t[j] ^= B[i * 16 + j];
      salsa8(t, x);
      Y.set(t, ((i & 1) ? r + (i >> 1) : (i >> 1)) * 16);
    }
    B.set(Y);
  }
  function scrypt(pw, salt, N, r, p, dkLen) {
    const blen = 128 * r, words = 32 * r;
    const Bb = pbkdf2_1(pw, salt, p * blen);
    const X = new Uint32Array(words), Y = new Uint32Array(words);
    const V = new Uint32Array(words * N), x = new Uint32Array(16), t = new Uint32Array(16);
    for (let k = 0; k < p; k++) {
      const o = k * blen;
      for (let i = 0; i < words; i++)
        X[i] = Bb[o + 4 * i] | Bb[o + 4 * i + 1] << 8 | Bb[o + 4 * i + 2] << 16 | Bb[o + 4 * i + 3] << 24;
      for (let i = 0; i < N; i++) { V.set(X, i * words); blockMix(X, Y, r, x, t); }
      for (let i = 0; i < N; i++) {
        const j = (X[(2 * r - 1) * 16] >>> 0) & (N - 1);
        for (let w = 0; w < words; w++) X[w] ^= V[j * words + w];
        blockMix(X, Y, r, x, t);
      }
      for (let i = 0; i < words; i++) {
        Bb[o + 4 * i] = X[i]; Bb[o + 4 * i + 1] = X[i] >>> 8;
        Bb[o + 4 * i + 2] = X[i] >>> 16; Bb[o + 4 * i + 3] = X[i] >>> 24;
      }
    }
    return pbkdf2_1(pw, Bb, dkLen);
  }

  // ── SHA-512 (BigInt; only a few short messages per login) ──────────────────
  const M64 = (1n << 64n) - 1n;
  const K512 = [
    '428a2f98d728ae22', '7137449123ef65cd', 'b5c0fbcfec4d3b2f', 'e9b5dba58189dbbc', '3956c25bf348b538',
    '59f111f1b605d019', '923f82a4af194f9b', 'ab1c5ed5da6d8118', 'd807aa98a3030242', '12835b0145706fbe',
    '243185be4ee4b28c', '550c7dc3d5ffb4e2', '72be5d74f27b896f', '80deb1fe3b1696b1', '9bdc06a725c71235',
    'c19bf174cf692694', 'e49b69c19ef14ad2', 'efbe4786384f25e3', '0fc19dc68b8cd5b5', '240ca1cc77ac9c65',
    '2de92c6f592b0275', '4a7484aa6ea6e483', '5cb0a9dcbd41fbd4', '76f988da831153b5', '983e5152ee66dfab',
    'a831c66d2db43210', 'b00327c898fb213f', 'bf597fc7beef0ee4', 'c6e00bf33da88fc2', 'd5a79147930aa725',
    '06ca6351e003826f', '142929670a0e6e70', '27b70a8546d22ffc', '2e1b21385c26c926', '4d2c6dfc5ac42aed',
    '53380d139d95b3df', '650a73548baf63de', '766a0abb3c77b2a8', '81c2c92e47edaee6', '92722c851482353b',
    'a2bfe8a14cf10364', 'a81a664bbc423001', 'c24b8b70d0f89791', 'c76c51a30654be30', 'd192e819d6ef5218',
    'd69906245565a910', 'f40e35855771202a', '106aa07032bbd1b8', '19a4c116b8d2d0c8', '1e376c085141ab53',
    '2748774cdf8eeb99', '34b0bcb5e19b48a8', '391c0cb3c5c95a63', '4ed8aa4ae3418acb', '5b9cca4f7763e373',
    '682e6ff3d6b2b8a3', '748f82ee5defb2fc', '78a5636f43172f60', '84c87814a1f0ab72', '8cc702081a6439ec',
    '90befffa23631e28', 'a4506cebde82bde9', 'bef9a3f7b2c67915', 'c67178f2e372532b', 'ca273eceea26619c',
    'd186b8c721c0c207', 'eada7dd6cde0eb1e', 'f57d4f7fee6ed178', '06f067aa72176fba', '0a637dc5a2c898a6',
    '113f9804bef90dae', '1b710b35131c471b', '28db77f523047d84', '32caab7b40c72493', '3c9ebe0a15c9bebc',
    '431d67c49c100d4c', '4cc5d4becb3e42b6', '597f299cfc657e2a', '5fcb6fab3ad6faec', '6c44198c4a475817'
  ].map(h => BigInt('0x' + h));
  const rotr = (x, n) => ((x >> BigInt(n)) | (x << BigInt(64 - n))) & M64;
  function sha512(msg) {
    const l = msg.length, nb = ((l + 17 + 127) >> 7) << 7;
    const m = new Uint8Array(nb); m.set(msg); m[l] = 0x80;
    let bits = BigInt(l) * 8n;
    for (let i = 0; i < 16; i++) { m[nb - 1 - i] = Number(bits & 255n); bits >>= 8n; }
    const H = ['6a09e667f3bcc908', 'bb67ae8584caa73b', '3c6ef372fe94f82b', 'a54ff53a5f1d36f1',
               '510e527fade682d1', '9b05688c2b3e6c1f', '1f83d9abfb41bd6b', '5be0cd19137e2179']
      .map(h => BigInt('0x' + h));
    const W = new Array(80);
    for (let off = 0; off < nb; off += 128) {
      for (let i = 0; i < 16; i++) {
        let w = 0n;
        for (let j = 0; j < 8; j++) w = (w << 8n) | BigInt(m[off + 8 * i + j]);
        W[i] = w;
      }
      for (let i = 16; i < 80; i++) {
        const s0 = rotr(W[i - 15], 1) ^ rotr(W[i - 15], 8) ^ (W[i - 15] >> 7n);
        const s1 = rotr(W[i - 2], 19) ^ rotr(W[i - 2], 61) ^ (W[i - 2] >> 6n);
        W[i] = (W[i - 16] + s0 + W[i - 7] + s1) & M64;
      }
      let [a, b, c, d, e, f, g, h] = H;
      for (let i = 0; i < 80; i++) {
        const S1 = rotr(e, 14) ^ rotr(e, 18) ^ rotr(e, 41);
        const t1 = (h + S1 + ((e & f) ^ (~e & M64 & g)) + K512[i] + W[i]) & M64;
        const S0 = rotr(a, 28) ^ rotr(a, 34) ^ rotr(a, 39);
        const t2 = (S0 + ((a & b) ^ (a & c) ^ (b & c))) & M64;
        h = g; g = f; f = e; e = (d + t1) & M64; d = c; c = b; b = a; a = (t1 + t2) & M64;
      }
      const v = [a, b, c, d, e, f, g, h];
      for (let i = 0; i < 8; i++) H[i] = (H[i] + v[i]) & M64;
    }
    const out = new Uint8Array(64);
    for (let i = 0; i < 8; i++) {
      let w = H[i];
      for (let j = 7; j >= 0; j--) { out[8 * i + j] = Number(w & 255n); w >>= 8n; }
    }
    return out;
  }

  // ── Ed25519 (RFC 8032 §5.1), as umm/core/ed25519.py ──────────────────────────
  const P = (1n << 255n) - 19n;
  const Q = (1n << 252n) + 27742317777372353535851937790883648493n;
  const mod = (a, m = P) => { const r = a % m; return r < 0n ? r + m : r; };
  function pow(b, e, m = P) {
    let r = 1n; b = mod(b, m);
    while (e > 0n) { if (e & 1n) r = r * b % m; b = b * b % m; e >>= 1n; }
    return r;
  }
  const inv = x => pow(x, P - 2n);
  const D = mod(-121665n * inv(121666n));
  const SQRT_M1 = pow(2n, (P - 1n) / 4n);
  function add(p1, p2) {
    const A = mod((p1[1] - p1[0]) * (p2[1] - p2[0])), B = mod((p1[1] + p1[0]) * (p2[1] + p2[0]));
    const C = mod(2n * p1[3] * p2[3] * D), Dd = mod(2n * p1[2] * p2[2]);
    const E = B - A, F = Dd - C, G = Dd + C, H = B + A;
    return [mod(E * F), mod(G * H), mod(F * G), mod(E * H)];
  }
  function mul(s, pt) {
    let q = [0n, 1n, 1n, 0n];
    while (s > 0n) { if (s & 1n) q = add(q, pt); pt = add(pt, pt); s >>= 1n; }
    return q;
  }
  function recoverX(y, sign) {
    const x2 = mod((y * y - 1n) * inv(D * y * y + 1n));
    if (x2 === 0n) return 0n;
    let x = pow(x2, (P + 3n) / 8n);
    if (mod(x * x - x2) !== 0n) x = mod(x * SQRT_M1);
    if (Number(x & 1n) !== sign) x = P - x;
    return x;
  }
  const GY = mod(4n * inv(5n)), GX = recoverX(GY, 0);
  const G = [GX, GY, 1n, mod(GX * GY)];
  const le = b => { let n = 0n; for (let i = b.length - 1; i >= 0; i--) n = (n << 8n) | BigInt(b[i]); return n; };
  const toLe = (n, len) => { const o = new Uint8Array(len); for (let i = 0; i < len; i++) { o[i] = Number(n & 255n); n >>= 8n; } return o; };
  function compress(pt) {
    const zi = inv(pt[2]), x = mod(pt[0] * zi), y = mod(pt[1] * zi);
    return toLe(y | ((x & 1n) << 255n), 32);
  }
  function expand(seed) {
    const h = sha512(seed);
    let a = le(h.subarray(0, 32));
    a &= (1n << 254n) - 8n; a |= 1n << 254n;
    return [a, h.subarray(32)];
  }
  function publicKey(seed) { return compress(mul(expand(seed)[0], G)); }
  function sign(seed, msg) {
    const [a, prefix] = expand(seed);
    const A = compress(mul(a, G));
    const r = mod(le(sha512(concat(prefix, msg))), Q);
    const R = compress(mul(r, G));
    const h = mod(le(sha512(concat(R, A, msg))), Q);
    return concat(R, toLe(mod(r + h * a, Q), 32));
  }

  // ── UMM ────────────────────────────────────────────────────────────────────
  function passwordSeed(password, salt, name) {
    return scrypt(utf8(password.normalize('NFC')),
                  concat(utf8('UMM-PW\0'), salt, utf8(name)), 32768, 8, 1, 32);
  }
  function proofMessage(challenge, routerId, attachId, name) {
    const ids = new Uint8Array(8);
    [routerId >>> 24, routerId >>> 16, routerId >>> 8, routerId,
     attachId >>> 24, attachId >>> 16, attachId >>> 8, attachId].forEach((v, i) => ids[i] = v & 255);
    return concat(utf8('UMM-ATTACH\0'), challenge, ids, utf8(name));
  }
  function passwordProof(password, salt, challenge, routerId, attachId, name) {
    const seed = passwordSeed(password, salt, name);
    return sign(seed, proofMessage(challenge, routerId, attachId, name));
  }

  root.UMMCrypto = { utf8, hex, toB64, fromB64, sha256, sha512, hmac256, scrypt,
                     publicKey, sign, passwordSeed, proofMessage, passwordProof };
})(typeof window !== 'undefined' ? window : this);
