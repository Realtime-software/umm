//! Ed25519 signing (RFC 8032 §5.1) and SHA-512, in plain Rust.
//!
//! What an agent needs to prove an identity when attaching through an
//! authenticating link (`umm_link --auth`): one signature per attach.
//! Field arithmetic in sixteen 16-bit limbs, in the manner of TweetNaCl
//! (public domain); constants are worked out at first use rather than
//! written out.  Not constant-time; checked against RFC 8032's test vectors.

type Gf = [i64; 16];

// ── SHA-512 ────────────────────────────────────────────────────────────────────

const K: [u64; 80] = [
    0x428a2f98d728ae22, 0x7137449123ef65cd, 0xb5c0fbcfec4d3b2f, 0xe9b5dba58189dbbc,
    0x3956c25bf348b538, 0x59f111f1b605d019, 0x923f82a4af194f9b, 0xab1c5ed5da6d8118,
    0xd807aa98a3030242, 0x12835b0145706fbe, 0x243185be4ee4b28c, 0x550c7dc3d5ffb4e2,
    0x72be5d74f27b896f, 0x80deb1fe3b1696b1, 0x9bdc06a725c71235, 0xc19bf174cf692694,
    0xe49b69c19ef14ad2, 0xefbe4786384f25e3, 0x0fc19dc68b8cd5b5, 0x240ca1cc77ac9c65,
    0x2de92c6f592b0275, 0x4a7484aa6ea6e483, 0x5cb0a9dcbd41fbd4, 0x76f988da831153b5,
    0x983e5152ee66dfab, 0xa831c66d2db43210, 0xb00327c898fb213f, 0xbf597fc7beef0ee4,
    0xc6e00bf33da88fc2, 0xd5a79147930aa725, 0x06ca6351e003826f, 0x142929670a0e6e70,
    0x27b70a8546d22ffc, 0x2e1b21385c26c926, 0x4d2c6dfc5ac42aed, 0x53380d139d95b3df,
    0x650a73548baf63de, 0x766a0abb3c77b2a8, 0x81c2c92e47edaee6, 0x92722c851482353b,
    0xa2bfe8a14cf10364, 0xa81a664bbc423001, 0xc24b8b70d0f89791, 0xc76c51a30654be30,
    0xd192e819d6ef5218, 0xd69906245565a910, 0xf40e35855771202a, 0x106aa07032bbd1b8,
    0x19a4c116b8d2d0c8, 0x1e376c085141ab53, 0x2748774cdf8eeb99, 0x34b0bcb5e19b48a8,
    0x391c0cb3c5c95a63, 0x4ed8aa4ae3418acb, 0x5b9cca4f7763e373, 0x682e6ff3d6b2b8a3,
    0x748f82ee5defb2fc, 0x78a5636f43172f60, 0x84c87814a1f0ab72, 0x8cc702081a6439ec,
    0x90befffa23631e28, 0xa4506cebde82bde9, 0xbef9a3f7b2c67915, 0xc67178f2e372532b,
    0xca273eceea26619c, 0xd186b8c721c0c207, 0xeada7dd6cde0eb1e, 0xf57d4f7fee6ed178,
    0x06f067aa72176fba, 0x0a637dc5a2c898a6, 0x113f9804bef90dae, 0x1b710b35131c471b,
    0x28db77f523047d84, 0x32caab7b40c72493, 0x3c9ebe0a15c9bebc, 0x431d67c49c100d4c,
    0x4cc5d4becb3e42b6, 0x597f299cfc657e2a, 0x5fcb6fab3ad6faec, 0x6c44198c4a475817,
];

/// SHA-512 of `msg`.
pub fn sha512(msg: &[u8]) -> [u8; 64] {
    let mut h: [u64; 8] = [
        0x6a09e667f3bcc908, 0xbb67ae8584caa73b, 0x3c6ef372fe94f82b, 0xa54ff53a5f1d36f1,
        0x510e527fade682d1, 0x9b05688c2b3e6c1f, 0x1f83d9abfb41bd6b, 0x5be0cd19137e2179,
    ];
    let mut m = msg.to_vec();
    let bits = (msg.len() as u128) * 8;
    m.push(0x80);
    while m.len() % 128 != 112 {
        m.push(0);
    }
    m.extend_from_slice(&bits.to_be_bytes());
    for block in m.chunks(128) {
        let mut w = [0u64; 80];
        for i in 0..16 {
            w[i] = u64::from_be_bytes(block[8 * i..8 * i + 8].try_into().unwrap());
        }
        for i in 16..80 {
            let s0 = w[i - 15].rotate_right(1) ^ w[i - 15].rotate_right(8) ^ (w[i - 15] >> 7);
            let s1 = w[i - 2].rotate_right(19) ^ w[i - 2].rotate_right(61) ^ (w[i - 2] >> 6);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..80 {
            let s1 = e.rotate_right(14) ^ e.rotate_right(18) ^ e.rotate_right(41);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(28) ^ a.rotate_right(34) ^ a.rotate_right(39);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g; g = f; f = e; e = d.wrapping_add(t1);
            d = c; c = b; b = a; a = t1.wrapping_add(t2);
        }
        for (x, v) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *x = x.wrapping_add(v);
        }
    }
    let mut out = [0u8; 64];
    for i in 0..8 {
        out[8 * i..8 * i + 8].copy_from_slice(&h[i].to_be_bytes());
    }
    out
}

// ── the field GF(2^255 - 19) ───────────────────────────────────────────────────

fn gf(n: i64) -> Gf { let mut g = [0i64; 16]; g[0] = n; g }

fn car(o: &mut Gf) {
    for i in 0..16 {
        o[i] += 1 << 16;
        let c = o[i] >> 16;
        if i < 15 { o[i + 1] += c - 1 } else { o[0] += 38 * (c - 1) }
        o[i] -= c << 16;
    }
}

fn add(a: &Gf, b: &Gf) -> Gf { let mut o = [0; 16]; for i in 0..16 { o[i] = a[i] + b[i] } o }
fn sub(a: &Gf, b: &Gf) -> Gf { let mut o = [0; 16]; for i in 0..16 { o[i] = a[i] - b[i] } o }

fn mul(a: &Gf, b: &Gf) -> Gf {
    let mut t = [0i64; 31];
    for i in 0..16 {
        for j in 0..16 {
            t[i + j] += a[i] * b[j];
        }
    }
    for i in 0..15 {
        t[i] += 38 * t[i + 16];
    }
    let mut o = [0i64; 16];
    o.copy_from_slice(&t[..16]);
    car(&mut o);
    car(&mut o);
    o
}

/// base ^ e, e little-endian bytes (square and multiply)
fn pow(base: &Gf, e: &[u8; 32]) -> Gf {
    let mut r = gf(1);
    for i in (0..256).rev() {
        r = mul(&r, &r);
        if (e[i / 8] >> (i & 7)) & 1 == 1 {
            r = mul(&r, base);
        }
    }
    r
}

fn exponent(low: u8, high: u8) -> [u8; 32] {
    let mut e = [0xffu8; 32];
    e[0] = low;
    e[31] = high;
    e
}

fn inv(a: &Gf) -> Gf { pow(a, &exponent(0xeb, 0x7f)) }        // p - 2

fn pack(n: &Gf) -> [u8; 32] {
    let mut t = *n;
    car(&mut t);
    car(&mut t);
    car(&mut t);
    for _ in 0..2 {
        let mut m = [0i64; 16];
        m[0] = t[0] - 0xffed;
        for i in 1..15 {
            m[i] = t[i] - 0xffff - ((m[i - 1] >> 16) & 1);
            m[i - 1] &= 0xffff;
        }
        m[15] = t[15] - 0x7fff - ((m[14] >> 16) & 1);
        let b = (m[15] >> 16) & 1;
        m[14] &= 0xffff;
        if b == 0 {
            t = m;            // t >= p: use t - p
        }
    }
    let mut o = [0u8; 32];
    for i in 0..16 {
        o[2 * i] = (t[i] & 0xff) as u8;
        o[2 * i + 1] = (t[i] >> 8) as u8;
    }
    o
}

fn parity(a: &Gf) -> u8 { pack(a)[0] & 1 }
fn equal(a: &Gf, b: &Gf) -> bool { pack(a) == pack(b) }

// ── the curve ─────────────────────────────────────────────────────────────────

type Point = [Gf; 4];       // extended coordinates X, Y, Z, T

struct Curve { d2: Gf, base: Point }

fn curve() -> Curve {
    let d = mul(&sub(&gf(0), &gf(121665)), &inv(&gf(121666)));
    let d2 = add(&d, &d);
    // B: y = 4/5, x positive (even)
    let y = mul(&gf(4), &inv(&gf(5)));
    let y2 = mul(&y, &y);
    let num = sub(&y2, &gf(1));
    let den = add(&mul(&d, &y2), &gf(1));
    let x2 = mul(&num, &inv(&den));
    let mut x = pow(&x2, &exponent(0xfe, 0x0f));          // (p + 3) / 8
    if !equal(&mul(&x, &x), &x2) {
        let sqrt_m1 = pow(&gf(2), &exponent(0xfb, 0x1f));   // (p - 1) / 4
        x = mul(&x, &sqrt_m1);
    }
    if parity(&x) == 1 {
        x = sub(&gf(0), &x);
    }
    let base = [x, y, gf(1), mul(&x, &y)];
    Curve { d2, base }
}

fn point_add(c: &Curve, p: &Point, q: &Point) -> Point {
    let a = mul(&sub(&p[1], &p[0]), &sub(&q[1], &q[0]));
    let b = mul(&add(&p[0], &p[1]), &add(&q[0], &q[1]));
    let cc = mul(&mul(&p[3], &q[3]), &c.d2);
    let dd = mul(&p[2], &q[2]);
    let dd = add(&dd, &dd);
    let (e, f, g, h) = (sub(&b, &a), sub(&dd, &cc), add(&dd, &cc), add(&b, &a));
    [mul(&e, &f), mul(&h, &g), mul(&g, &f), mul(&e, &h)]
}

fn scalar_base(c: &Curve, s: &[u8; 32]) -> Point {
    let mut r: Point = [gf(0), gf(1), gf(1), gf(0)];
    let mut q = c.base;
    for i in 0..256 {
        if (s[i / 8] >> (i & 7)) & 1 == 1 {
            r = point_add(c, &r, &q);
        }
        q = point_add(c, &q, &q);
    }
    r
}

fn pack_point(p: &Point) -> [u8; 32] {
    let zi = inv(&p[2]);
    let x = mul(&p[0], &zi);
    let y = mul(&p[1], &zi);
    let mut r = pack(&y);
    r[31] ^= parity(&x) << 7;
    r
}

// ── scalars mod L = 2^252 + 27742317777372353535851937790883648493 ───────────

const L: [i64; 32] = [
    0xed, 0xd3, 0xf5, 0x5c, 0x1a, 0x63, 0x12, 0x58, 0xd6, 0x9c, 0xf7, 0xa2, 0xde, 0xf9, 0xde, 0x14,
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x10,
];

fn mod_l(x: &mut [i64; 64]) -> [u8; 32] {
    for i in (32..64).rev() {
        let mut carry = 0i64;
        let mut j = i - 32;
        while j < i - 12 {
            x[j] += carry - 16 * x[i] * L[j - (i - 32)];
            carry = (x[j] + 128) >> 8;
            x[j] -= carry << 8;
            j += 1;
        }
        x[j] += carry;
        x[i] = 0;
    }
    let mut carry = 0i64;
    for j in 0..32 {
        x[j] += carry - (x[31] >> 4) * L[j];
        carry = x[j] >> 8;
        x[j] &= 255;
    }
    for j in 0..32 {
        x[j] -= carry * L[j];
    }
    let mut r = [0u8; 32];
    for i in 0..32 {
        x[i + 1] += x[i] >> 8;
        r[i] = (x[i] & 255) as u8;
    }
    r
}

fn reduce(h: &[u8; 64]) -> [u8; 32] {
    let mut x = [0i64; 64];
    for i in 0..64 {
        x[i] = h[i] as i64;
    }
    mod_l(&mut x)
}

fn expand(seed: &[u8; 32]) -> ([u8; 32], [u8; 32]) {
    let h = sha512(seed);
    let mut a = [0u8; 32];
    a.copy_from_slice(&h[..32]);
    a[0] &= 248;
    a[31] &= 127;
    a[31] |= 64;
    let mut prefix = [0u8; 32];
    prefix.copy_from_slice(&h[32..]);
    (a, prefix)
}

// ── public API ────────────────────────────────────────────────────────────────

/// The 32-byte public key for a 32-byte private key (seed).
pub fn public_key(seed: &[u8; 32]) -> [u8; 32] {
    let c = curve();
    pack_point(&scalar_base(&c, &expand(seed).0))
}

/// A 64-byte Ed25519 signature of `msg`.
pub fn sign(seed: &[u8; 32], msg: &[u8]) -> [u8; 64] {
    let c = curve();
    let (a, prefix) = expand(seed);
    let pk = pack_point(&scalar_base(&c, &a));
    let r = reduce(&sha512(&[&prefix[..], msg].concat()));
    let rs = pack_point(&scalar_base(&c, &r));
    let h = reduce(&sha512(&[&rs[..], &pk[..], msg].concat()));
    let mut x = [0i64; 64];
    for i in 0..32 {
        x[i] = r[i] as i64;
    }
    for i in 0..32 {
        for j in 0..32 {
            x[i + j] += h[i] as i64 * a[j] as i64;
        }
    }
    let s = mod_l(&mut x);
    let mut sig = [0u8; 64];
    sig[..32].copy_from_slice(&rs);
    sig[32..].copy_from_slice(&s);
    sig
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hex(b: &[u8]) -> String { b.iter().map(|x| format!("{x:02x}")).collect() }
    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
    }

    #[test]
    fn rfc8032_vectors() {
        let cases = [
            ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
             "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
             "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
            ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
             "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
             "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
            ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
             "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
             "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
        ];
        for (sk, pk, msg, sig) in cases {
            let seed: [u8; 32] = unhex(sk).try_into().unwrap();
            assert_eq!(hex(&public_key(&seed)), pk);
            assert_eq!(hex(&sign(&seed, &unhex(msg))), sig);
        }
    }

    #[test]
    fn sha512_abc() {
        assert_eq!(hex(&sha512(b"abc")), "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f");
    }
}
