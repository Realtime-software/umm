#!/usr/bin/env ruby
# examples/tankLevel/pump.rb
#
# The tank demo's pump agent, written in Ruby. It is a drop-in replacement
# for pump.py: same mtype, same messages, so the tank FSM and the tank agent
# cannot tell which one is running.
#
#   mtype 5001 (Pump)
#   receives 101 PumpCommand  Int(tank, meta=index), Bool(on)
#   receives 103 PumpStatus   [Int(tank)]: answered with a PumpEcho for that
#                             tank, or for every tank when none is given
#   sends    102 PumpEcho     Int(tank, meta=index), Bool(running, meta=running)
#
# Run it instead of the Python pump with:   runumm start pump-ruby
# (see [agent.pump-ruby] in umm.conf), or by hand:
#   ruby examples/tankLevel/pump.rb --port 5300

require_relative '../../umm-ruby/umm'
$stdout.sync = true

MT_PUMP  = 5001
REC_CMD  = 101
SND_ECHO = 102
REC_STATUS = 103

INT_META_INDEX    = 4   # umm/core/meta.py
BOOL_META_RUNNING = 4

opts  = UMM.options('PumpAgent', MT_PUMP)
agent = UMM::Agent.new(host: opts[:host], port: opts[:port],
                       name: opts[:name], mtype: opts[:mtype],
                       identity: opts[:identity], key_file: opts[:key_file])
pumps = {}   # tank number => running?

echo = lambda do |tank, on|
  agent.publish(MT_PUMP, SND_ECHO, [UMM.int(tank, meta: INT_META_INDEX),
                                    UMM.bool(on, meta: BOOL_META_RUNNING)])
end

agent.connect
puts "[PUMP] #{opts[:name]} (Ruby #{RUBY_VERSION}) attached to #{opts[:host]}:#{opts[:port]}"

agent.subscribe(MT_PUMP, REC_CMD) do |msg|
  tank = msg.fields.find { |f| f.type == UMM::INT }
  on   = msg.fields.find { |f| f.type == UMM::BOOL }
  unless tank && on
    puts '[PUMP] Bad command message: missing tank number or Bool'
    next
  end
  tank, on = tank.to_ruby, on.to_ruby

  if pumps[tank] == on
    puts "[PUMP #{tank}] Ignoring duplicate command (already #{on ? 'ON' : 'OFF'})"
    next
  end
  pumps[tank] = on
  puts "[PUMP #{tank}] #{on ? 'START' : 'STOP'}: echoing state"
  echo.call(tank, on)
end

# A pump that has never had a command is off: it gets an echo only if it
# was asked about by number.
agent.subscribe(MT_PUMP, REC_STATUS) do |msg|
  tank  = msg.fields.find { |f| f.type == UMM::INT }
  tanks = tank ? [[tank.to_ruby, pumps.fetch(tank.to_ruby, false)]] : pumps.sort
  puts "[PUMP] Status request: reporting #{tanks.size} pump(s)"
  tanks.each { |t, on| echo.call(t, on) }
end

%w[INT TERM].each { |sig| trap(sig) { exit } }   # runs the ensure: detach, close
begin
  agent.run
ensure
  agent.close
end
