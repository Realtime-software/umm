# umm.rb — a UMM agent in plain Ruby.
#
# No C library, no gems: just a TCP socket and Array#pack. Everything here
# follows the wire format in Volume 2 (Chapter 2, Appendix B, Appendix E), so
# it doubles as a worked example of writing a UMM agent in any language.
#
#   require_relative 'umm'
#
#   agent = UMM::Agent.new(host: 'localhost', port: 5300, name: 'RubyAgent')
#   agent.connect
#   agent.subscribe(5001, 101) do |msg|
#     tank, on = msg.fields.map(&:to_ruby)
#     agent.publish(5001, 102, [UMM.int(tank), UMM.bool(on)])
#   end
#   agent.run
#
# Works with Ruby 2.6 (the version macOS ships) and later.

require 'socket'
require 'digest'
require 'base64'
require 'openssl'

module UMM
  # ── TLV type ids (Volume 2, Table 3.1) ─────────────────────────────────────
  TERM   = 0
  RAW    = 1
  INT    = 2
  UINT   = 3
  SHORT  = 4
  USHORT = 5
  FLOAT  = 6
  BOOL   = 7
  CHAR   = 8
  MSG    = 11    # also the container that wraps a message's payload
  ATTID  = 12
  LOGID  = 15
  JSON_T = 18
  SUBSPEC = 19
  BITS   = 20    # 32 flags, unsigned
  LONG   = 22    # signed 64-bit integer

  # ── Match words (Volume 2, Table 3.2) ──────────────────────────────────────
  EQ = 0; NE = 1; GT = 2; LT = 3; GE = 4; LE = 5
  # Bits: the gate is applied to the bits the mask picks out
  AND = 14; OR = 15; NAND = 16; NOR = 17
  IGNORE = 0xFFFFFFFF

  # ── Channels (Volume 2, Table 4.1) ─────────────────────────────────────────
  CH_ALL = 0
  CH_APP = 1
  CH_PROTECTED = 9 # only identities the router lists may use it: see Agent#protected?
  CH_SERVICE = 8   # same meanings as CH_APP; a request asked here is answered here
  CH_VIDEO = 10    # video, and the like: as CH_APP, but CH_ALL does not receive it

  # ── Router control: mtype 1, subtypes from Volume 2, Table 7.2 / App. F.2 ──
  MT_UMM            = 1
  ST_INIT           = 0
  ST_ATTACH         = 1
  ST_ATTACH_CONFIRM = 2
  ST_UNREGISTER = 5
  ST_PROTECTED_ACCESS = 60
  ST_DETACH         = 3
  ST_REGISTER       = 4
  ST_SYS_ERROR      = 100
  ST_SYS_DENIED     = 103

  # Identities (security, Security Guide, Chapter 12): meta words on Raw fields
  META_CHALLENGE = 0x55430001   # in INIT, from an authenticating link
  META_PROOF     = 0x55430002   # in ATTACH: the signed proof

  HEADER_SIZE  = 56          # fixed message header
  TLV_HEADER   = 16          # type, match, meta, length
  MAX_PAYLOAD  = 1024 * 1024 # Volume 2, §5.5

  # One typed field (a TLV). `value` is the raw bytes as they travel.
  Field = Struct.new(:type, :value, :meta, :match) do
    def encode
      v = value.b
      [type, match || 0, meta || 0, v.bytesize].pack('N4') + v + "\0" * UMM.pad(v.bytesize)
    end

    # The value as a Ruby object, for the common types.
    def to_ruby
      case type
      when INT    then value.unpack1('l>')
      when UINT, BITS then value.unpack1('N')
      when SHORT  then value.unpack1('s>')
      when USHORT then value.unpack1('n')
      when LONG   then value.unpack1('q>')
      when FLOAT  then value.unpack1('G')
      when BOOL   then value.each_byte.any? { |b| b != 0 }   # 4 bytes; older C agents sent 1
      when CHAR, JSON_T then value.sub(/\0+\z/, '').force_encoding('UTF-8')
      else value
      end
    end
  end

  # A received message: the header fields an agent usually needs, and the payload.
  Message = Struct.new(:mtype, :subtype, :channel, :flags, :reg_id, :msg_id,
                       :origin, :fields)

  # Values are padded to a 4-byte boundary on the wire.
  def self.pad(n)
    (4 - n % 4) % 4
  end

  # ── Field builders ──────────────────────────────────────────────────────────
  # meta: the semantic qualifier (0 = none); match: an operator, used only in
  # subscription criteria.
  def self.int(v, meta: 0, match: 0)    Field.new(INT,   [v].pack('l>'), meta, match) end
  def self.uint(v, meta: 0, match: 0)   Field.new(UINT,  [v].pack('N'),  meta, match) end
  def self.bits(v, meta: 0, match: 0)   Field.new(BITS,  [v].pack('N'),  meta, match) end   # in criteria, v is the mask
  def self.long(v, meta: 0, match: 0)   Field.new(LONG,  [v].pack('q>'), meta, match) end   # past an Int's 32 bits
  def self.float(v, meta: 0, match: 0)  Field.new(FLOAT, [v].pack('G'),  meta, match) end
  def self.bool(v, meta: 0, match: 0)   Field.new(BOOL,  [v ? 1 : 0].pack('N'), meta, match) end   # as the Python library sends it
  def self.string(v, meta: 0, match: 0) Field.new(CHAR,  v.to_s.b + "\0", meta, match) end

  # Encode a list of fields back to back (a payload, or subscription criteria).
  def self.encode_fields(fields)
    fields.map(&:encode).join.b
  end

  # Decode back-to-back fields, stopping at a terminator or the end.
  def self.decode_fields(bytes)
    fields = []
    off = 0
    while off + TLV_HEADER <= bytes.bytesize
      type, match, meta, len = bytes.byteslice(off, TLV_HEADER).unpack('N4')
      break if type == TERM
      off += TLV_HEADER
      fields << Field.new(type, bytes.byteslice(off, len), meta, match)
      off += len + pad(len)
    end
    fields
  end

  class Error < StandardError; end

  # Ed25519 signatures (RFC 8032 §5.1) in plain Ruby, as umm/core/ed25519.py,
  # for proving an identity when attaching through umm_link --auth.  One
  # signature per attach; Ruby's Integers do the arithmetic.
  module Ed25519
    P = 2**255 - 19
    Q = 2**252 + 27742317777372353535851937790883648493
    def self.inv(x) x.pow(P - 2, P) end
    D = (-121665 * inv(121666)) % P
    SQRT_M1 = 2.pow((P - 1) / 4, P)

    def self.add(a, b)
      aa = (a[1] - a[0]) * (b[1] - b[0]) % P
      bb = (a[1] + a[0]) * (b[1] + b[0]) % P
      c = 2 * a[3] * b[3] * D % P
      d = 2 * a[2] * b[2] % P
      e, f, g, h = bb - aa, d - c, d + c, bb + aa
      [e * f % P, g * h % P, f * g % P, e * h % P]
    end

    def self.mul(s, pt)
      q = [0, 1, 1, 0]
      while s > 0
        q = add(q, pt) if s.odd?
        pt = add(pt, pt)
        s >>= 1
      end
      q
    end

    def self.recover_x(y, sign)
      x2 = (y * y - 1) * inv(D * y * y + 1) % P
      return 0 if x2.zero?
      x = x2.pow((P + 3) / 8, P)
      x = x * SQRT_M1 % P unless (x * x - x2) % P == 0
      x = P - x if (x & 1) != sign
      x
    end

    GY = 4 * inv(5) % P
    GX = recover_x(GY, 0)
    G = [GX, GY, 1, GX * GY % P]

    def self.le(bytes) bytes.unpack('C*').reverse.inject(0) { |n, b| (n << 8) | b } end
    def self.to_le(n, len) Array.new(len) { |i| (n >> (8 * i)) & 0xFF }.pack('C*') end
    def self.sha512_int(b) le(Digest::SHA512.digest(b)) end

    def self.compress(pt)
      zi = inv(pt[2])
      x, y = pt[0] * zi % P, pt[1] * zi % P
      to_le(y | ((x & 1) << 255), 32)
    end

    def self.expand(seed)
      raise ArgumentError, 'an Ed25519 key is 32 bytes' unless seed.bytesize == 32
      h = Digest::SHA512.digest(seed)
      a = le(h.byteslice(0, 32))
      a &= (1 << 254) - 8
      a |= (1 << 254)
      [a, h.byteslice(32, 32)]
    end

    def self.public_key(seed) compress(mul(expand(seed)[0], G)) end

    def self.sign(seed, msg)
      a, prefix = expand(seed)
      pub = compress(mul(a, G))
      r = sha512_int(prefix + msg) % Q
      rs = compress(mul(r, G))
      h = sha512_int(rs + pub + msg) % Q
      rs + to_le((r + h * a) % Q, 32)
    end
  end

  # ── Sealed fields (security stage 4, Security Guide, Chapter 17) ────────────────────────
  # XChaCha20-Poly1305 in plain Ruby (RFC 8439, draft-irtf-cfrg-xchacha), as
  # umm/core/xchacha.py: fields only holders of a named key can read.
  SEALED = 21
  UTIME  = 9
  META_TOKEN = 0x55430010

  module XChaCha
    M32 = 0xFFFFFFFF
    SIGMA = 'expand 32-byte k'.unpack('V4')

    def self.rotl(x, n) ((x << n) | (x >> (32 - n))) & M32 end

    def self.quarter(s, a, b, c, d)
      s[a] = (s[a] + s[b]) & M32; s[d] = rotl(s[d] ^ s[a], 16)
      s[c] = (s[c] + s[d]) & M32; s[b] = rotl(s[b] ^ s[c], 12)
      s[a] = (s[a] + s[b]) & M32; s[d] = rotl(s[d] ^ s[a], 8)
      s[c] = (s[c] + s[d]) & M32; s[b] = rotl(s[b] ^ s[c], 7)
    end

    def self.rounds(s)
      10.times do
        quarter(s, 0, 4, 8, 12); quarter(s, 1, 5, 9, 13); quarter(s, 2, 6, 10, 14); quarter(s, 3, 7, 11, 15)
        quarter(s, 0, 5, 10, 15); quarter(s, 1, 6, 11, 12); quarter(s, 2, 7, 8, 13); quarter(s, 3, 4, 9, 14)
      end
    end

    def self.block(key, counter, nonce12)
      init = SIGMA + key.unpack('V8') + [counter & M32] + nonce12.unpack('V3')
      s = init.dup
      rounds(s)
      s.each_with_index.map { |x, i| (x + init[i]) & M32 }.pack('V16')
    end

    def self.hchacha20(key, nonce16)
      s = SIGMA + key.unpack('V8') + nonce16.unpack('V4')
      rounds(s)
      (s[0, 4] + s[12, 4]).pack('V8')
    end

    def self.xor(key, counter, nonce12, data)
      out = ''.b
      (0...data.bytesize).step(64).each_with_index do |off, i|
        ks = block(key, counter + i, nonce12).bytes
        chunk = data.byteslice(off, 64).bytes
        out << chunk.each_with_index.map { |b, j| b ^ ks[j] }.pack('C*')
      end
      out
    end

    def self.poly1305(key, msg)
      r = key.byteslice(0, 16).unpack('C*').reverse.inject(0) { |n, b| (n << 8) | b } &
          0x0ffffffc0ffffffc0ffffffc0fffffff
      s = key.byteslice(16, 16).unpack('C*').reverse.inject(0) { |n, b| (n << 8) | b }
      p = (1 << 130) - 5
      acc = 0
      (0...msg.bytesize).step(16) do |i|
        chunk = msg.byteslice(i, 16) + "\x01".b
        acc = (acc + chunk.unpack('C*').reverse.inject(0) { |n, b| (n << 8) | b }) * r % p
      end
      t = (acc + s) & ((1 << 128) - 1)
      Array.new(16) { |i| (t >> (8 * i)) & 0xFF }.pack('C*')
    end

    def self.pad16(b) "\0".b * ((16 - b.bytesize % 16) % 16) end

    def self.tag(otk, aad, ct)
      poly1305(otk, aad + pad16(aad) + ct + pad16(ct) + [aad.bytesize, ct.bytesize].pack('Q<Q<'))
    end

    def self.encrypt(key, nonce24, plain, aad)
      k = hchacha20(key, nonce24.byteslice(0, 16)); n = "\0\0\0\0".b + nonce24.byteslice(16, 8)
      ct = xor(k, 1, n, plain.b)
      ct + tag(block(k, 0, n).byteslice(0, 32), aad.b, ct)
    end

    def self.decrypt(key, nonce24, sealed, aad)
      raise Error, 'too short to be sealed' if sealed.bytesize < 16
      k = hchacha20(key, nonce24.byteslice(0, 16)); n = "\0\0\0\0".b + nonce24.byteslice(16, 8)
      ct, t = sealed.byteslice(0, sealed.bytesize - 16), sealed.byteslice(-16, 16)
      want = tag(block(k, 0, n).byteslice(0, 32), aad.b, ct)
      raise Error, 'does not open: altered, the wrong key, or taken from another message' unless
        want.bytes.zip(t.bytes).inject(0) { |d, (a, b)| d | (a ^ b) }.zero?
      xor(k, 1, n, ct)
    end
  end

  # The sealing keys an agent holds (keys/seal/NAME.key, from runumm key new).
  class Keyring
    WINDOW = 300

    def initialize
      @keys = {}
      @seen = {}
    end

    def self.read_key(path)
      kind, b64 = File.read(path).strip.split(':', 2)
      raise Error, "#{path}: not a sealing key" unless kind == 'xchacha20' && b64
      key = Base64.decode64(b64).b
      raise Error, "#{path}: a sealing key is 32 bytes" unless key.bytesize == 32
      key
    end

    def load(name, dir: 'keys/seal') add(name, Keyring.read_key(File.join(dir, "#{name}.key"))) end
    def add(name, key) @keys[name] = key.b; self end
    def include?(name) @keys.key?(name) end

    def derive(name, purpose)
      key = @keys[name] or raise Error, "no key '#{name}'"
      OpenSSL::HMAC.digest('SHA256', key, "UMM-SEAL-#{purpose}")
    end

    def aad(mtype, subtype, name) "UMM-SEAL\0".b + [mtype, subtype].pack('l>l>') + name.b end

    # A Sealed field holding fields, for a message (mtype, subtype).
    def seal(name, mtype, subtype, fields, now: Time.now.to_f)
      plain = UMM.encode_fields([Field.new(UTIME, [now.to_i, ((now % 1) * 1000).to_i, 0, 0].pack('Nnnnx2'), 0, 0)] + fields)
      nonce = Random.urandom(24)
      ct = XChaCha.encrypt(derive(name, 'ENC'), nonce, plain, aad(mtype, subtype, name))
      Field.new(SEALED, UMM.encode_fields([UMM.string(name), Field.new(RAW, nonce, 0, 0),
                                           Field.new(RAW, ct, 0, 0)]), 0, 0)
    end

    # The fields inside a Sealed field.  check_replay refuses one older than
    # 5 minutes or opened before (for agents that act on seals).
    def open(sealed, mtype, subtype, check_replay: false)
      name_f, nonce_f, ct_f = UMM.decode_fields(sealed.value)
      raise Error, 'not a well-formed Sealed field' unless ct_f && nonce_f.value.bytesize == 24
      name = name_f.value.sub(/\0+\z/, '').force_encoding('UTF-8')
      plain = XChaCha.decrypt(derive(name, 'ENC'), nonce_f.value, ct_f.value, aad(mtype, subtype, name))
      fields = UMM.decode_fields(plain)
      raise Error, 'no seal time inside' unless fields.first && fields.first.type == UTIME
      if check_replay
        secs, ms = fields.first.value.unpack('Nn')
        age = Time.now.to_f - (secs + ms / 1000.0)
        raise Error, "stale: sealed #{age.round} s ago" if age.abs > WINDOW
        raise Error, 'replayed: this seal has been opened before' if @seen[nonce_f.value]
        @seen[nonce_f.value] = Time.now.to_f
      end
      fields.drop(1)
    end

    # A message's fields with every Sealed field this keyring holds the key
    # for opened in place.
    def open_all(fields, mtype, subtype, check_replay: false)
      fields.flat_map do |f|
        if f.type == SEALED && include?(UMM.decode_fields(f.value).first.value.sub(/\0+\z/, ''))
          open(f, mtype, subtype, check_replay: check_replay)
        else
          [f]
        end
      end
    end

    # The match token for a field's value (subscribe with it, or send it beside the seal).
    def token(name, field, slot: 0)
      tok = OpenSSL::HMAC.digest('SHA256', derive(name, 'TOKEN'),
                                 [field.type, field.meta || 0].pack('NN') + field.value.b).byteslice(0, 16)
      Field.new(RAW, tok, META_TOKEN + slot, 0)
    end
  end

  # A private key file written by `runumm identity new NAME` (keys/NAME.key).
  def self.read_key(path)
    kind, b64 = File.read(path).strip.split(':', 2)
    raise Error, "#{path}: not an ed25519 key" unless kind == 'ed25519' && b64
    key = Base64.decode64(b64).b
    raise Error, "#{path}: an ed25519 key is 32 bytes" unless key.bytesize == 32
    key
  end

  # What an agent signs to prove its identity (umm.core.identity.proof_message)
  def self.proof_message(challenge, router_id, attach_id, name)
    "UMM-ATTACH\0".b + challenge.b + [router_id, attach_id].pack('N2') + name.b
  end

  class Agent
    attr_reader :name, :attach_id, :keyring

    # identity: prove this identity when attaching through an authenticating
    # link (umm_link --auth, port 5310), with key (32 bytes) or key_file
    # (default keys/NAME.key).
    def initialize(host: 'localhost', port: 5300, name: 'RubyAgent', mtype: 0,
                   identity: nil, key: nil, key_file: nil, keys: [])
      @host, @port, @name, @mtype = host, port, name, mtype
      @keyring = Keyring.new                     # sealing keys (--key NAME)
      keys.each { |k| @keyring.load(k) }
      @identity = identity
      @key = key || (identity && UMM.read_key(key_file || "keys/#{identity}.key"))
      @subs = {}         # reg_id => block
      @next_reg = 1
      @next_msg = 1
      @attach_id = [0, 0]
      @write_lock = Mutex.new
      @protected_why = 'not attached to a router'
    end

    # May this agent send and subscribe on CH_PROTECTED? Only if the router is
    # UMM 1.5 or later and said so. If not, doing so raises Error and nothing
    # is sent: an older router would hand the message to anyone.
    def protected?() @protected_why.empty? end
    attr_reader :protected_why

    # Open the connection and attach (Volume 2, §1.1):
    # router sends INIT with our attach id -> we send ATTACH -> router confirms.
    def connect(timeout: 10)
      @sock = Socket.tcp(@host, @port, connect_timeout: timeout)
      @sock.setsockopt(Socket::IPPROTO_TCP, Socket::TCP_NODELAY, 1)

      init = read_until(timeout) { |m| m.mtype == MT_UMM && m.subtype == ST_INIT }
      att = init.fields.find { |f| f.type == ATTID }
      @attach_id = att.value.unpack('N2') if att
      challenge = init.fields.find { |f| f.type == RAW && f.meta == META_CHALLENGE }

      fields = [
        Field.new(ATTID, @attach_id.pack('N2'), 0, 0),
        Field.new(LOGID, "#{@name}\0#{@identity}\0\0".b, 0, 0),   # process, login (identity), password
      ]
      if challenge && @identity
        proof = Ed25519.sign(@key, UMM.proof_message(challenge.value, @attach_id[0],
                                                     @attach_id[1], @identity))
        fields << Field.new(RAW, proof, META_PROOF, 0)
      end
      fields << UMM.int(@mtype) if @mtype != 0
      send_msg(MT_UMM, ST_ATTACH, fields)

      reply = read_until(timeout) do |m|
        m.mtype == MT_UMM && [ST_ATTACH_CONFIRM, ST_SYS_DENIED].include?(m.subtype)
      end
      if reply.subtype == ST_SYS_DENIED     # an authenticating link says why
        raise Error, "the attach was refused: #{reply.fields.first&.value.to_s.delete("\0")}"
      end
      note_protected(reply)
      self
    end

    # Subscribe to (mtype, subtype) on a channel, with optional content
    # criteria (fields whose match word is an operator). The block is called
    # with each matching Message. Returns the registration id.
    def subscribe(mtype, subtype, channel: CH_APP, criteria: [], &block)
      reg_id = @next_reg
      @next_reg += 1
      @subs[reg_id] = block
      spec = [mtype, subtype].pack('l>2') + UMM.encode_fields(criteria)
      send_msg(MT_UMM, ST_REGISTER, [Field.new(SUBSPEC, spec, 0, 0)],
               channel: channel, reg_id: reg_id)
      reg_id
    end

    # Subscribe to a request on the app bus and the SERVICE channel with one
    # block; answer it with reply.  Returns both registration ids.
    def subscribe_request(mtype, subtype, criteria: [], &block)
      [CH_APP, CH_SERVICE].map { |ch| subscribe(mtype, subtype, channel: ch, criteria: criteria, &block) }
    end

    # Answer a request: on CH_SERVICE if it was asked there, else on channel.
    def reply(request, mtype, subtype, fields = [], channel: CH_APP)
      send_msg(mtype, subtype, fields, channel: request.channel == CH_SERVICE ? CH_SERVICE : channel)
    end

    # Publish a message. Nobody is named: the router delivers it to every
    # subscription it matches.
    def publish(mtype, subtype, fields = [], channel: CH_APP)
      send_msg(mtype, subtype, fields, channel: channel)
    end

    # Receive and dispatch messages until the connection closes or stop is called.
    def run
      @running = true
      while @running
        msg = read_msg
        break unless msg
        dispatch(msg)
      end
    rescue IOError, Errno::ECONNRESET, Errno::EPIPE
      nil
    ensure
      @running = false
    end

    def stop
      @running = false
    end

    # Leave the bus politely, then close the socket.
    def close
      return unless @sock && !@sock.closed?
      send_msg(MT_UMM, ST_DETACH, []) rescue nil
      @sock.close
    end

    private

    def dispatch(msg)
      if msg.mtype == MT_UMM && msg.reg_id == 0
        # A control message from the router itself (reg_id 0).
        if msg.subtype == ST_SYS_ERROR
          text = msg.fields.find { |f| f.type == CHAR }
          warn "[#{@name}] router: #{text ? text.to_ruby : 'error'}"
        elsif msg.subtype == ST_PROTECTED_ACCESS
          note_protected(msg)
        end
        return
      end
      cb = @subs[msg.reg_id]
      cb.call(msg) if cb
    end

    # The router's answer about CH_PROTECTED, in AttachConfirm or ProtectedAccess.
    def note_protected(msg)
      answer = msg.fields.select { |f| f.type == CHAR }.map { |f| f.value.delete("\0") }
                  .find { |t| t.start_with?('protected=') }
      @protected_why =
        if (@router_version <=> [1, 5]) < 0
          "this router is UMM #{@router_version.join('.')}, and the protected channel needs 1.5 or later"
        elsif answer.nil? then 'the router did not say whether this agent may use it'
        elsif answer == 'protected=yes' then ''
        else answer.partition(', ').last.then { |w| w.empty? ? 'the router refuses it' : w }
        end
    end

    # Header (Volume 2, Table 2.1) + one payload TLV. The payload's fields are
    # wrapped in a single Msg (type 11) TLV; an empty payload is a lone
    # terminator.
    def send_msg(mtype, subtype, fields, channel: CH_APP, reg_id: 0, flags: 0)
      if channel == CH_PROTECTED && !protected?
        raise Error, "channel #{CH_PROTECTED} is protected: #{@protected_why}"
      end
      now = Time.now
      payload = UMM.encode_fields(fields)
      raise Error, "payload of #{payload.bytesize} bytes exceeds 1 MiB" if payload.bytesize > MAX_PAYLOAD
      tdata = payload.empty? ? Field.new(TERM, '', 0, 0) : Field.new(MSG, payload, 0, 0)
      @write_lock.synchronize do
        header = [
          'U'.ord, 'C'.ord, 1, 5,                      # VersionId
          @attach_id[0], @attach_id[1],                # AttachId (router overwrites)
          @attach_id[0], @attach_id[1],                # Origin   (router overwrites)
          now.to_i, now.usec / 1000, 0, 0,             # UTime: secs, ms, tz, dst (+2 pad)
          flags, reg_id, @next_msg, mtype, subtype,
          channel,                                     # Channel (+3 reserved)
        ].pack('C4 N2 N2 N n s> s> x2 l>5 C x3')
        @next_msg += 1
        @sock.write(header + tdata.encode)
      end
    end

    def read_msg
      header = read_exact(HEADER_SIZE) or return nil
      ident, kind, major, minor = header.unpack('C4')
      @router_version ||= [major, minor]       # INIT, the first message, is the router's own
      raise Error, 'not a UMM router' unless ident == 'U'.ord && kind == 'C'.ord
      o_router, o_id, flags, reg_id, msg_id, mtype, subtype, channel =
        header.unpack('x12 N2 x12 l>5 C')
      thdr = read_exact(TLV_HEADER) or return nil
      type, _match, _meta, len = thdr.unpack('N4')
      raise Error, "router declared #{len} bytes (limit #{MAX_PAYLOAD})" if len > MAX_PAYLOAD
      body = read_exact(len + UMM.pad(len)) or return nil
      fields = type == MSG ? UMM.decode_fields(body.byteslice(0, len)) : []
      Message.new(mtype, subtype, channel, flags, reg_id, msg_id, [o_router, o_id], fields)
    end

    def read_until(timeout)
      deadline = Time.now + timeout
      loop do
        left = deadline - Time.now
        raise Error, "no reply from router at #{@host}:#{@port}" if left <= 0 || !IO.select([@sock], nil, nil, left)
        msg = read_msg or raise Error, 'router closed the connection'
        return msg if yield(msg)
        dispatch(msg)
      end
    end

    def read_exact(n)
      buf = ''.b
      while buf.bytesize < n
        chunk = @sock.read(n - buf.bytesize)
        return nil if chunk.nil? || chunk.empty?
        buf << chunk
      end
      buf
    end
  end

  # The standard agent options runumm passes (Volume 2, §8.13):
  #   --router HOST --port N --name NAME --type MTYPE [--debug]
  def self.options(default_name, default_type = 0)
    require 'optparse'
    opts = { host: 'localhost', port: 5300, name: default_name, mtype: default_type, debug: false,
             identity: nil, key_file: nil, keys: [] }
    OptionParser.new do |o|
      o.on('--router HOST')       { |v| opts[:host] = v }
      o.on('--port N', Integer)   { |v| opts[:port] = v }
      o.on('--name NAME')         { |v| opts[:name] = v }
      o.on('--type N', Integer)   { |v| opts[:mtype] = v }
      o.on('--debug')             { opts[:debug] = true }
      o.on('--identity NAME')     { |v| opts[:identity] = v }   # prove it (port 5310)
      o.on('--key-file FILE')     { |v| opts[:key_file] = v }
      o.on('--key NAME')          { |v| opts[:keys] << v }      # a sealing key, keys/seal/NAME.key
    end.parse!(ARGV)
    opts
  end
end
