"""counter.py - an agent of your own: it adds up the numbers it is sent.

The example of the Worked Examples manual, section 6.2.  Start it with
[agent.counter] in umm.local.conf, module = examples.counter.counter
(or copy this file into the project folder and use module = counter).
"""
from umm.agent import UMMAgent
from umm.capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler
from umm.cli import standard_parser, parse_standard
from umm.core.tlv import decode_all
from umm.types.builtin import IntType

INT = IntType()
MTYPE = 9400

CAPABILITY = make_capability(
    what='Counter', mtype=MTYPE,
    description='Adds up the numbers it is sent, and says the total after each change.',
    subtypes=[
        SubtypeSpec(subtype=101, name='Add', description='Add a number to the total.', direction='in',
                    input_tlvs=[TLVSpec(type_id=2, name='Int', description='How much to add.',
                                        default='1')]),
        SubtypeSpec(subtype=102, name='Reset', description='Start again from 0.', direction='in'),
        SubtypeSpec(subtype=103, name='Total', description='The total, after each change.',
                    direction='out',
                    output_tlvs=[TLVSpec(type_id=2, name='Int', description='The total.')]),
    ])


def main() -> None:
    args = parse_standard(standard_parser('Counter: adds up the numbers it is sent',
                                          default_type=MTYPE, default_name='Counter'))
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    agent.connect()
    register_capability_handler(agent, CAPABILITY)
    total = 0

    def say():
        agent.send(args.type, 103, [INT.make_tlv(total)])

    def on_add(msg):
        nonlocal total
        ints = [INT.unpack(t.value) for t in decode_all(msg.tdata.value) if t.type_id == 2]
        total += ints[0] if ints else 1
        say()

    def on_reset(msg):
        nonlocal total
        total = 0
        say()

    agent.register(mtype=args.type, subtype=101, callback=on_add)
    agent.register(mtype=args.type, subtype=102, callback=on_reset)
    print(f"Counter ready on mtype {args.type}", flush=True)
    agent.run()


if __name__ == '__main__':
    main()
