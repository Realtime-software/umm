# umm.rb — a UMM agent in plain Ruby.
#
# No C library, no gems: just a TCP socket and Array#pack. Everything here
# follows the wire format in Volume 2 (Chapter 2, Appendix C, Appendix F), so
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

  # ── Match words (Volume 2, Table 3.2) ──────────────────────────────────────
  EQ = 0; NE = 1; GT = 2; LT = 3; GE = 4; LE = 5
  # Bits: the gate is applied to the bits the mask picks out
  AND = 14; OR = 15; NAND = 16; NOR = 17
  IGNORE = 0xFFFFFFFF

  # ── Channels (Volume 2, Table 4.1) ─────────────────────────────────────────
  CH_ALL = 0
  CH_APP = 1
  CH_SERVICE = 8   # same meanings as CH_APP; a request asked here is answered here

  # ── Router control: mtype 1, subtypes from Volume 2, Table 7.2 / App. F.2 ──
  MT_UMM            = 1
  ST_INIT           = 0
  ST_ATTACH         = 1
  ST_ATTACH_CONFIRM = 2
  ST_DETACH         = 3
  ST_REGISTER       = 4
  ST_SYS_ERROR      = 100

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

  class Agent
    attr_reader :name, :attach_id

    def initialize(host: 'localhost', port: 5300, name: 'RubyAgent', mtype: 0)
      @host, @port, @name, @mtype = host, port, name, mtype
      @subs = {}         # reg_id => block
      @next_reg = 1
      @next_msg = 1
      @attach_id = [0, 0]
      @write_lock = Mutex.new
    end

    # Open the connection and attach (Volume 2, §1.1):
    # router sends INIT with our attach id -> we send ATTACH -> router confirms.
    def connect(timeout: 10)
      @sock = Socket.tcp(@host, @port, connect_timeout: timeout)
      @sock.setsockopt(Socket::IPPROTO_TCP, Socket::TCP_NODELAY, 1)

      init = read_until(timeout) { |m| m.mtype == MT_UMM && m.subtype == ST_INIT }
      att = init.fields.find { |f| f.type == ATTID }
      @attach_id = att.value.unpack('N2') if att

      send_msg(MT_UMM, ST_ATTACH, [
        Field.new(ATTID, @attach_id.pack('N2'), 0, 0),
        Field.new(LOGID, "#{@name}\0\0\0".b, 0, 0),      # process, login, password
        (UMM.int(@mtype) if @mtype != 0),
      ].compact)

      read_until(timeout) { |m| m.mtype == MT_UMM && m.subtype == ST_ATTACH_CONFIRM }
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
        end
        return
      end
      cb = @subs[msg.reg_id]
      cb.call(msg) if cb
    end

    # Header (Volume 2, Table 2.1) + one payload TLV. The payload's fields are
    # wrapped in a single Msg (type 11) TLV; an empty payload is a lone
    # terminator.
    def send_msg(mtype, subtype, fields, channel: CH_APP, reg_id: 0, flags: 0)
      now = Time.now
      payload = UMM.encode_fields(fields)
      raise Error, "payload of #{payload.bytesize} bytes exceeds 1 MiB" if payload.bytesize > MAX_PAYLOAD
      tdata = payload.empty? ? Field.new(TERM, '', 0, 0) : Field.new(MSG, payload, 0, 0)
      @write_lock.synchronize do
        header = [
          'U'.ord, 'C'.ord, 1, 4,                      # VersionId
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
      ident, kind = header.unpack('C2')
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
    opts = { host: 'localhost', port: 5300, name: default_name, mtype: default_type, debug: false }
    OptionParser.new do |o|
      o.on('--router HOST')       { |v| opts[:host] = v }
      o.on('--port N', Integer)   { |v| opts[:port] = v }
      o.on('--name NAME')         { |v| opts[:name] = v }
      o.on('--type N', Integer)   { |v| opts[:mtype] = v }
      o.on('--debug')             { opts[:debug] = true }
    end.parse!(ARGV)
    opts
  end
end
