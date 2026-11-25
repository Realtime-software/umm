//! Sealed fields and match tokens (security stage 4, Security Guide, Chapter 17).
//!
//! Fields encrypted with a named key, so only holders of the key can read
//! them while the message stays visible on the bus: XChaCha20-Poly1305
//! (RFC 8439 with the 24-byte nonce of draft-irtf-cfrg-xchacha), bound to the
//! message's mtype, subtype and key name.  The same format as
//! umm/core/seal.py; standard library only (SHA-256, HMAC, ChaCha20 and a
//! 26-bit-limb Poly1305 written out here), checked against RFC 8439 and the
//! Python implementation.  Nonces come from /dev/urandom.
//!
//! ```no_run
//! let mut ring = umm::seal::Keyring::new();
//! ring.load("door", "keys/seal")?;                     // keys/seal/door.key
//! let sealed = ring.seal("door", 5001, 101, &[umm::Field::int(3)])?;
//! # Ok::<(), std::io::Error>(())
//! ```

use std::collections::HashMap;
use std::io::{self, Read};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::{decode_fields, encode_fields, Field, RAW};

pub const SEALED: u32 = 21;
pub const UTIME: u32 = 9;
pub const META_TOKEN: u32 = 0x5543_0010;
pub const WINDOW: f64 = 300.0;

fn bad(text: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, text.into())
}

// ── SHA-256 and HMAC ───────────────────────────────────────────────────────────

const K256: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

pub fn sha256(msg: &[u8]) -> [u8; 32] {
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut m = msg.to_vec();
    let bits = (msg.len() as u64) * 8;
    m.push(0x80);
    while m.len() % 64 != 56 {
        m.push(0);
    }
    m.extend_from_slice(&bits.to_be_bytes());
    for block in m.chunks(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes(block[4 * i..4 * i + 4].try_into().unwrap());
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let t1 = hh.wrapping_add(s1).wrapping_add((e & f) ^ (!e & g))
                .wrapping_add(K256[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let t2 = s0.wrapping_add((a & b) ^ (a & c) ^ (b & c));
            hh = g; g = f; f = e; e = d.wrapping_add(t1); d = c; c = b; b = a; a = t1.wrapping_add(t2);
        }
        for (x, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *x = x.wrapping_add(v);
        }
    }
    let mut out = [0u8; 32];
    for i in 0..8 {
        out[4 * i..4 * i + 4].copy_from_slice(&h[i].to_be_bytes());
    }
    out
}

pub fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k = [0u8; 64];
    if key.len() > 64 {
        k[..32].copy_from_slice(&sha256(key));
    } else {
        k[..key.len()].copy_from_slice(key);
    }
    let ipad: Vec<u8> = k.iter().map(|b| b ^ 0x36).chain(msg.iter().copied()).collect();
    let inner = sha256(&ipad);
    let opad: Vec<u8> = k.iter().map(|b| b ^ 0x5c).chain(inner.iter().copied()).collect();
    sha256(&opad)
}

// ── ChaCha20, HChaCha20, Poly1305 ─────────────────────────────────────────────

const SIGMA: [u32; 4] = [0x6170_7865, 0x3320_646e, 0x7962_2d32, 0x6b20_6574];

fn quarter(s: &mut [u32; 16], a: usize, b: usize, c: usize, d: usize) {
    s[a] = s[a].wrapping_add(s[b]); s[d] = (s[d] ^ s[a]).rotate_left(16);
    s[c] = s[c].wrapping_add(s[d]); s[b] = (s[b] ^ s[c]).rotate_left(12);
    s[a] = s[a].wrapping_add(s[b]); s[d] = (s[d] ^ s[a]).rotate_left(8);
    s[c] = s[c].wrapping_add(s[d]); s[b] = (s[b] ^ s[c]).rotate_left(7);
}

fn rounds(s: &mut [u32; 16]) {
    for _ in 0..10 {
        quarter(s, 0, 4, 8, 12); quarter(s, 1, 5, 9, 13); quarter(s, 2, 6, 10, 14); quarter(s, 3, 7, 11, 15);
        quarter(s, 0, 5, 10, 15); quarter(s, 1, 6, 11, 12); quarter(s, 2, 7, 8, 13); quarter(s, 3, 4, 9, 14);
    }
}

fn le32(b: &[u8]) -> u32 { u32::from_le_bytes(b[..4].try_into().unwrap()) }

fn state(key: &[u8; 32], words: [u32; 4]) -> [u32; 16] {
    let mut s = [0u32; 16];
    s[..4].copy_from_slice(&SIGMA);
    for i in 0..8 {
        s[4 + i] = le32(&key[4 * i..]);
    }
    s[12..].copy_from_slice(&words);
    s
}

/// One 64-byte ChaCha20 block (RFC 8439 §2.3).
pub fn chacha20_block(key: &[u8; 32], counter: u32, nonce: &[u8; 12]) -> [u8; 64] {
    let init = state(key, [counter, le32(&nonce[0..]), le32(&nonce[4..]), le32(&nonce[8..])]);
    let mut s = init;
    rounds(&mut s);
    let mut out = [0u8; 64];
    for i in 0..16 {
        out[4 * i..4 * i + 4].copy_from_slice(&s[i].wrapping_add(init[i]).to_le_bytes());
    }
    out
}

/// The XChaCha20 subkey (draft-irtf-cfrg-xchacha §2.2).
pub fn hchacha20(key: &[u8; 32], nonce16: &[u8]) -> [u8; 32] {
    let mut s = state(key, [le32(&nonce16[0..]), le32(&nonce16[4..]), le32(&nonce16[8..]),
                            le32(&nonce16[12..])]);
    rounds(&mut s);
    let mut out = [0u8; 32];
    for (i, w) in s[0..4].iter().chain(s[12..16].iter()).enumerate() {
        out[4 * i..4 * i + 4].copy_from_slice(&w.to_le_bytes());
    }
    out
}

fn chacha20_xor(key: &[u8; 32], counter: u32, nonce: &[u8; 12], data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(data.len());
    for (i, chunk) in data.chunks(64).enumerate() {
        let ks = chacha20_block(key, counter.wrapping_add(i as u32), nonce);
        out.extend(chunk.iter().zip(ks.iter()).map(|(a, b)| a ^ b));
    }
    out
}

/// The 16-byte Poly1305 tag of msg (RFC 8439 §2.5), in 26-bit limbs.
pub fn poly1305(key: &[u8; 32], msg: &[u8]) -> [u8; 16] {
    const M: u32 = 0x3ff_ffff;
    let r0 = le32(&key[0..]) & 0x3ff_ffff;
    let r1 = (le32(&key[3..]) >> 2) & 0x3ff_ff03;
    let r2 = (le32(&key[6..]) >> 4) & 0x3ff_c0ff;
    let r3 = (le32(&key[9..]) >> 6) & 0x3f0_3fff;
    let r4 = (le32(&key[12..]) >> 8) & 0x00f_ffff;
    let (s1, s2, s3, s4) = (r1 * 5, r2 * 5, r3 * 5, r4 * 5);
    let (mut h0, mut h1, mut h2, mut h3, mut h4) = (0u32, 0u32, 0u32, 0u32, 0u32);
    for chunk in msg.chunks(16) {
        let mut b = [0u8; 17];
        b[..chunk.len()].copy_from_slice(chunk);
        b[chunk.len()] = 1;
        let hibit = if chunk.len() == 16 { 1u32 << 24 } else { 0 };
        h0 += le32(&b[0..]) & M;
        h1 += (le32(&b[3..]) >> 2) & M;
        h2 += (le32(&b[6..]) >> 4) & M;
        h3 += (le32(&b[9..]) >> 6) & M;
        h4 += (le32(&b[12..]) >> 8) | hibit;
        let m = |a: u32, b: u32| a as u64 * b as u64;
        let d0 = m(h0, r0) + m(h1, s4) + m(h2, s3) + m(h3, s2) + m(h4, s1);
        let mut d1 = m(h0, r1) + m(h1, r0) + m(h2, s4) + m(h3, s3) + m(h4, s2);
        let mut d2 = m(h0, r2) + m(h1, r1) + m(h2, r0) + m(h3, s4) + m(h4, s3);
        let mut d3 = m(h0, r3) + m(h1, r2) + m(h2, r1) + m(h3, r0) + m(h4, s4);
        let mut d4 = m(h0, r4) + m(h1, r3) + m(h2, r2) + m(h3, r1) + m(h4, r0);
        let mut c = d0 >> 26; h0 = d0 as u32 & M;
        d1 += c; c = d1 >> 26; h1 = d1 as u32 & M;
        d2 += c; c = d2 >> 26; h2 = d2 as u32 & M;
        d3 += c; c = d3 >> 26; h3 = d3 as u32 & M;
        d4 += c; c = d4 >> 26; h4 = d4 as u32 & M;
        h0 += c as u32 * 5; let c2 = h0 >> 26; h0 &= M; h1 += c2;
    }
    let mut c = h1 >> 26; h1 &= M;
    h2 += c; c = h2 >> 26; h2 &= M;
    h3 += c; c = h3 >> 26; h3 &= M;
    h4 += c; c = h4 >> 26; h4 &= M;
    h0 += c * 5; c = h0 >> 26; h0 &= M;
    h1 += c;
    let mut g0 = h0.wrapping_add(5); c = g0 >> 26; g0 &= M;
    let mut g1 = h1.wrapping_add(c); c = g1 >> 26; g1 &= M;
    let mut g2 = h2.wrapping_add(c); c = g2 >> 26; g2 &= M;
    let mut g3 = h3.wrapping_add(c); c = g3 >> 26; g3 &= M;
    let mut g4 = h4.wrapping_add(c).wrapping_sub(1 << 26);
    let mut mask = (g4 >> 31).wrapping_sub(1);
    g0 &= mask; g1 &= mask; g2 &= mask; g3 &= mask; g4 &= mask;
    mask = !mask;
    h0 = (h0 & mask) | g0; h1 = (h1 & mask) | g1; h2 = (h2 & mask) | g2;
    h3 = (h3 & mask) | g3; h4 = (h4 & mask) | g4;
    let w0 = h0 | (h1 << 26);
    let w1 = (h1 >> 6) | (h2 << 20);
    let w2 = (h2 >> 12) | (h3 << 14);
    let w3 = (h3 >> 18) | (h4 << 8);
    let mut f = w0 as u64 + le32(&key[16..]) as u64;
    let o0 = f as u32;
    f = w1 as u64 + le32(&key[20..]) as u64 + (f >> 32);
    let o1 = f as u32;
    f = w2 as u64 + le32(&key[24..]) as u64 + (f >> 32);
    let o2 = f as u32;
    f = w3 as u64 + le32(&key[28..]) as u64 + (f >> 32);
    let o3 = f as u32;
    let mut out = [0u8; 16];
    for (i, w) in [o0, o1, o2, o3].iter().enumerate() {
        out[4 * i..4 * i + 4].copy_from_slice(&w.to_le_bytes());
    }
    out
}

fn pad16(v: &mut Vec<u8>) {
    while v.len() % 16 != 0 {
        v.push(0);
    }
}

fn aead_tag(otk: &[u8; 32], aad: &[u8], ct: &[u8]) -> [u8; 16] {
    let mut mac = aad.to_vec();
    pad16(&mut mac);
    mac.extend_from_slice(ct);
    pad16(&mut mac);
    mac.extend_from_slice(&(aad.len() as u64).to_le_bytes());
    mac.extend_from_slice(&(ct.len() as u64).to_le_bytes());
    poly1305(otk, &mac)
}

fn subkey(key: &[u8; 32], nonce: &[u8; 24]) -> ([u8; 32], [u8; 12]) {
    let mut n = [0u8; 12];
    n[4..].copy_from_slice(&nonce[16..]);
    (hchacha20(key, &nonce[..16]), n)
}

/// XChaCha20-Poly1305: ciphertext followed by the 16-byte tag.
pub fn encrypt(key: &[u8; 32], nonce: &[u8; 24], plain: &[u8], aad: &[u8]) -> Vec<u8> {
    let (k, n) = subkey(key, nonce);
    let otk: [u8; 32] = chacha20_block(&k, 0, &n)[..32].try_into().unwrap();
    let mut ct = chacha20_xor(&k, 1, &n, plain);
    let tag = aead_tag(&otk, aad, &ct);
    ct.extend_from_slice(&tag);
    ct
}

/// The plaintext, or an error if the tag does not match.
pub fn decrypt(key: &[u8; 32], nonce: &[u8; 24], sealed: &[u8], aad: &[u8]) -> io::Result<Vec<u8>> {
    if sealed.len() < 16 {
        return Err(bad("too short to be sealed"));
    }
    let (k, n) = subkey(key, nonce);
    let otk: [u8; 32] = chacha20_block(&k, 0, &n)[..32].try_into().unwrap();
    let (ct, tag) = sealed.split_at(sealed.len() - 16);
    let want = aead_tag(&otk, aad, ct);
    if want.iter().zip(tag).fold(0u8, |d, (a, b)| d | (a ^ b)) != 0 {
        return Err(bad("does not open: altered, the wrong key, or taken from another message"));
    }
    Ok(chacha20_xor(&k, 1, &n, ct))
}

// ── keys and seals ────────────────────────────────────────────────────────────

/// A sealing key file written by `runumm key new NAME`: `xchacha20:` + base64.
pub fn read_key(path: &str) -> io::Result<[u8; 32]> {
    let text = std::fs::read_to_string(path)?;
    let b64 = text.trim().strip_prefix("xchacha20:").ok_or_else(|| bad(format!("{path}: not a sealing key")))?;
    crate::base64_decode(b64).try_into().map_err(|_| bad(format!("{path}: a sealing key is 32 bytes")))
}

fn random_nonce() -> io::Result<[u8; 24]> {
    let mut n = [0u8; 24];
    std::fs::File::open("/dev/urandom")?.read_exact(&mut n)?;
    Ok(n)
}

fn aad(mtype: i32, subtype: i32, name: &str) -> Vec<u8> {
    let mut a = b"UMM-SEAL\0".to_vec();
    a.extend_from_slice(&mtype.to_be_bytes());
    a.extend_from_slice(&subtype.to_be_bytes());
    a.extend_from_slice(name.as_bytes());
    a
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// The sealing keys an agent holds, by name.
#[derive(Default)]
pub struct Keyring {
    keys: HashMap<String, [u8; 32]>,
    seen: HashMap<Vec<u8>, f64>,
}

impl Keyring {
    pub fn new() -> Keyring { Keyring::default() }

    /// The keys named with `--key NAME` (keys/seal/NAME.key).
    pub fn from_options(opts: &crate::Options) -> io::Result<Keyring> {
        let mut ring = Keyring::new();
        for name in &opts.keys {
            ring.load(name, "keys/seal")?;
        }
        Ok(ring)
    }

    /// Load keys/seal/NAME.key (dir = "keys/seal").
    pub fn load(&mut self, name: &str, dir: &str) -> io::Result<()> {
        let key = read_key(&format!("{dir}/{name}.key"))?;
        self.keys.insert(name.to_string(), key);
        Ok(())
    }

    pub fn add(&mut self, name: &str, key: [u8; 32]) { self.keys.insert(name.to_string(), key); }
    pub fn contains(&self, name: &str) -> bool { self.keys.contains_key(name) }

    fn derive(&self, name: &str, purpose: &str) -> io::Result<[u8; 32]> {
        let key = self.keys.get(name).ok_or_else(|| bad(format!("no key '{name}'")))?;
        Ok(hmac_sha256(key, format!("UMM-SEAL-{purpose}").as_bytes()))
    }

    /// A Sealed field holding `fields`, for a message (mtype, subtype).
    pub fn seal(&self, name: &str, mtype: i32, subtype: i32, fields: &[Field]) -> io::Result<Field> {
        let t = now();
        let mut ut = (t as u32).to_be_bytes().to_vec();
        ut.extend_from_slice(&(((t.fract()) * 1000.0) as u16).to_be_bytes());
        ut.extend_from_slice(&[0, 0, 0, 0, 0, 0]);
        let mut inner = vec![Field::new(UTIME, ut)];
        inner.extend_from_slice(fields);
        let nonce = random_nonce()?;
        let ct = encrypt(&self.derive(name, "ENC")?, &nonce, &encode_fields(&inner), &aad(mtype, subtype, name));
        let outer = encode_fields(&[Field::string(name), Field::raw(&nonce), Field::raw(&ct)]);
        Ok(Field::new(SEALED, outer))
    }

    /// The fields inside a Sealed field.  `check_replay` refuses one sealed
    /// more than 5 minutes from now, or opened before (for agents that act
    /// on seals).
    pub fn open(&mut self, sealed: &Field, mtype: i32, subtype: i32, check_replay: bool)
        -> io::Result<Vec<Field>>
    {
        let parts = decode_fields(&sealed.value);
        if parts.len() < 3 || parts[1].value.len() != 24 {
            return Err(bad("not a well-formed Sealed field"));
        }
        let name = parts[0].as_str().unwrap_or("").to_string();
        let nonce: [u8; 24] = parts[1].value[..].try_into().unwrap();
        let plain = decrypt(&self.derive(&name, "ENC")?, &nonce, &parts[2].value, &aad(mtype, subtype, &name))?;
        let fields = decode_fields(&plain);
        if fields.first().map(|f| f.type_id) != Some(UTIME) || fields[0].value.len() < 6 {
            return Err(bad("no seal time inside"));
        }
        if check_replay {
            let v = &fields[0].value;
            let at = u32::from_be_bytes(v[0..4].try_into().unwrap()) as f64
                + u16::from_be_bytes(v[4..6].try_into().unwrap()) as f64 / 1000.0;
            let age = now() - at;
            if age.abs() > WINDOW {
                return Err(bad(format!("stale: sealed {age:.0} s ago")));
            }
            if self.seen.contains_key(&nonce[..]) {
                return Err(bad("replayed: this seal has been opened before"));
            }
            self.seen.insert(nonce.to_vec(), now());
        }
        Ok(fields[1..].to_vec())
    }

    /// The match token for a field's value: subscribe with it, or send it
    /// beside the sealed field.
    pub fn token(&self, name: &str, field: &Field, slot: u32) -> io::Result<Field> {
        let mut m = field.type_id.to_be_bytes().to_vec();
        m.extend_from_slice(&field.meta.to_be_bytes());
        m.extend_from_slice(&field.value);
        let t = hmac_sha256(&self.derive(name, "TOKEN")?, &m);
        Ok(Field::new(RAW, t[..16].to_vec()).meta(META_TOKEN + slot))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hex(b: &[u8]) -> String { b.iter().map(|x| format!("{x:02x}")).collect() }
    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
    }

    #[test]
    fn rfc8439_aead_example() {
        let key: [u8; 32] = (0x80u8..0xa0).collect::<Vec<_>>().try_into().unwrap();
        let nonce: [u8; 12] = unhex("070000004041424344454647").try_into().unwrap();
        let aad = unhex("50515253c0c1c2c3c4c5c6c7");
        let pt = b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it.";
        let otk: [u8; 32] = chacha20_block(&key, 0, &nonce)[..32].try_into().unwrap();
        let ct = chacha20_xor(&key, 1, &nonce, pt);
        assert_eq!(hex(&ct[..16]), "d31a8d34648e60db7b86afbc53ef7ec2");
        assert_eq!(hex(&aead_tag(&otk, &aad, &ct)), "1ae10b594f09e26a7e902ecbd0600691");
    }

    #[test]
    fn hchacha20_vector() {
        let key: [u8; 32] = (0u8..32).collect::<Vec<_>>().try_into().unwrap();
        assert_eq!(hex(&hchacha20(&key, &unhex("000000090000004a0000000031415927"))),
                   "82413b4227b27bfed30e42508a877d73a0f9e4d58a74a853c12ec41326d3ecdc");
    }

    #[test]
    fn sha256_and_hmac() {
        assert_eq!(hex(&sha256(b"abc")), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        // RFC 4231 test case 2
        assert_eq!(hex(&hmac_sha256(b"Jefe", b"what do ya want for nothing?")),
                   "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
    }

    #[test]
    fn token_matches_python() {
        let mut ring = Keyring::new();
        ring.add("door", (0x80u8..0xa0).collect::<Vec<_>>().try_into().unwrap());
        let t = ring.token("door", &Field::int(3), 0).unwrap();
        assert_eq!(hex(&t.value), "91bcb2fe23915d9df2d6214604e026fe");
        assert_eq!(t.meta, META_TOKEN);
    }

    #[test]
    fn seal_open_refuse() {
        let mut ring = Keyring::new();
        ring.add("door", [7u8; 32]);
        let s = ring.seal("door", 5001, 101, &[Field::int(3)]).unwrap();
        assert_eq!(ring.open(&s, 5001, 101, true).unwrap()[0].as_int(), Some(3));
        assert!(ring.open(&s, 5001, 101, true).is_err());          // replayed
        assert!(ring.open(&s, 5001, 102, false).is_err());         // another message
    }
}
