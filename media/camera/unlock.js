/* Encrypted recordings, in a browser: making the key they are locked with, and
   unlocking them.  media/camera/locked.py says how they are encrypted.  The
   password, the recovery key and what they unlock stay in the page. */
const UMMLock = (() => {
  const enc = new TextEncoder(), RSA = {name: 'RSA-OAEP', hash: 'SHA-256'}, ROUNDS = 600000;
  const LETTERS = '0123456789ABCDEFGHJKMNPQRSTVWXYZ';          // no I, L, O or U: they are misread
  const cry = () => {
    if (!window.crypto || !crypto.subtle) throw new Error('Encrypted recordings can be opened only in a browser on the computer UMM runs on.');
    return crypto.subtle;
  };
  const b64 = a => { let s = ''; for (const x of new Uint8Array(a)) s += String.fromCharCode(x); return btoa(s); };
  const un64 = t => Uint8Array.from(atob(t), c => c.charCodeAt(0));
  const hex = a => Array.from(new Uint8Array(a), x => x.toString(16).padStart(2, '0')).join('');
  const random = n => crypto.getRandomValues(new Uint8Array(n));

  /* what is typed: a password as it is, a recovery key however it is written */
  const tidy = (way, text) => way === 'password' ? text.normalize('NFC')
    : text.toUpperCase().replace(/O/g, '0').replace(/[IL]/g, '1').replace(/[^0-9A-Z]/g, '');

  async function from(way, text, salt, rounds) {
    const base = await cry().importKey('raw', enc.encode(tidy(way, text)), 'PBKDF2', false, ['deriveBits']);
    const bits = await cry().deriveBits({name: 'PBKDF2', hash: 'SHA-256', salt, iterations: rounds}, base, 256);
    return cry().importKey('raw', bits, 'AES-GCM', false, ['encrypt', 'decrypt']);
  }

  /* 120 bits: six fours */
  function recovery() {
    let s = ''; for (const x of random(24)) s += LETTERS[x & 31];
    return s.match(/.{4}/g).join('-');
  }

  /* {key: for keys/recordings.json, recovery: to be written down} */
  async function make(password) {
    const pair = await cry().generateKey({name: 'RSA-OAEP', modulusLength: 3072, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256'}, true, ['encrypt', 'decrypt']);
    const pkcs8 = await cry().exportKey('pkcs8', pair.privateKey), jwk = await cry().exportKey('jwk', pair.publicKey);
    const n = un64(jwk.n.replace(/-/g, '+').replace(/_/g, '/')), words = recovery(), ways = [];
    for (const [way, text] of [['password', password], ['recovery', words]]) {
      const salt = random(16), iv = random(12), k = await from(way, text, salt, ROUNDS);
      ways.push({for: way, salt: b64(salt), rounds: ROUNDS, iv: b64(iv), key: b64(await cry().encrypt({name: 'AES-GCM', iv}, k, pkcs8))});
    }
    return {key: {id: hex(await cry().digest('SHA-256', n)).slice(0, 16), n: b64(n), made: Math.floor(Date.now() / 1000), ways}, recovery: words};
  }

  /* the private key, for a password or a recovery key; null if it is neither.
     It cannot be taken out of the browser again. */
  async function unlock(doc, text) {
    for (const w of doc.ways) {
      if (w.for === 'recovery' && tidy('recovery', text).length !== 24) continue;
      const k = await from(w.for, text, un64(w.salt), w.rounds);
      let pkcs8; try { pkcs8 = await cry().decrypt({name: 'AES-GCM', iv: un64(w.iv)}, k, un64(w.key)); } catch (e) { continue; }
      return cry().importKey('pkcs8', pkcs8, RSA, false, ['decrypt']);
    }
    return null;
  }

  const isLocked = b => b.length > 8 && String.fromCharCode(b[4], b[5], b[6], b[7]) === 'ummE';

  /* the locked pieces in some bytes, past any other boxes; the last may be cut short */
  function pieces(bytes) {
    const out = [], v = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    for (let i = 0; i + 8 <= bytes.length;) {
      const size = v.getUint32(i); if (size < 8 || i + size > bytes.length) break;
      const box = bytes.subarray(i, i + size); i += size;
      if (isLocked(box)) out.push(read(box));
    }
    return out;
  }
  function read(box) {
    const v = new DataView(box.buffer, box.byteOffset, box.byteLength), damaged = () => { throw new Error('This recording is damaged.'); };
    if (box.length < 8 + 76 || box[8] !== 1) { if (box[8] > 1) throw new Error('This recording needs a later version of UMM.'); damaged(); }
    const p = {box, what: String.fromCharCode(box[9]), camera: v.getUint32(10), number: v.getUint32(14) * 4294967296 + v.getUint32(18),
      position: v.getUint32(22), id: hex(box.subarray(26, 34))};
    let i = 34; const n = v.getUint16(i); i += 2; p.own = box.subarray(i, i + n); i += n;
    p.counter = box.subarray(i, i + 16); i += 16;
    if (i + 4 + 32 > box.length) damaged();
    const m = v.getUint32(i); i += 4; if (i + m + 32 > box.length) damaged();
    if (m) p.key = JSON.parse(new TextDecoder().decode(box.subarray(i, i + m)));
    p.data = box.subarray(i + m, box.length - 32);
    return p;
  }

  /* what opens one recording's pieces: open(piece) is the video in it */
  async function opener(priv, first) {
    const same = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);
    let own; try { own = await cry().decrypt(RSA, priv, first.own); } catch (e) { throw new Error('This recording is damaged.'); }
    const mac = await cry().importKey('raw', own, {name: 'HMAC', hash: 'SHA-256'}, false, ['sign']);
    const part = async w => cry().sign('HMAC', mac, enc.encode(w));
    const aes = await cry().importKey('raw', await part('encrypt'), 'AES-CTR', false, ['decrypt']);
    const check = await cry().importKey('raw', await part('check'), {name: 'HMAC', hash: 'SHA-256'}, false, ['verify']);
    return async p => {
      if (p.camera !== first.camera || p.number !== first.number || !same(p.own, first.own)
        || !await cry().verify('HMAC', check, p.box.subarray(p.box.length - 32), p.box.subarray(8, p.box.length - 32)))
        throw new Error('This recording has been changed or damaged since it was made.');
      return new Uint8Array(await cry().decrypt({name: 'AES-CTR', counter: p.counter, length: 64}, aes, p.data));
    };
  }

  return {make, unlock, isLocked, pieces, opener};
})();
