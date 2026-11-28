"""
examples/railway/train.py
=========================
Train Agent - the controller in one train (on a real layout, the decoder
that a DCC command station talks to).  It takes the train's commands and
reports the speed it was set to.  It hears only its own train's commands:
its subscription matches Int[index] against its train number, so the router
does the sorting and every train can share one mtype.

mtype = 5410  (Train)

Receives:
    101  TrainCommand   Int[index] train, Int speed (0 = stop, up to 100)
    103  TrainStatus    -                       - asks for the setting
Sends:
    102  TrainState     Int[index] train, Int speed

    python3 -m examples.railway.train --train 1
    Send: Train,101 Int[index] 1 Int 60

It keeps nothing but the last setting, so if it fails and is restarted the
train carries on: the layout (examples/railway/layout.py) keeps the speed
it last heard, as a real decoder keeps the locomotive moving.
"""

from __future__ import annotations

import dataclasses
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from umm.agent import UMMAgent
from umm.cli import standard_parser, parse_standard, apply_permanent
from umm.types._base import MatchOp
from umm.core.meta import INT_META_INDEX
from umm.core.registry import registry
from umm.core.tlv import decode_all
from umm.types.builtin import IntType
from umm.capability import make_capability, SubtypeSpec, TLVSpec, register_capability_handler

MT_TRAIN   = 5410
REC_CMD    = 101
SND_STATE  = 102
REC_STATUS = 103

_int = IntType()


def train_and_speed(msg):
    """(the Int[index], the first other Int) of a message; None where missing."""
    train = speed = None
    for t in decode_all(msg.tdata.value) if msg.tdata.value else []:
        h = registry.get_by_id(t.type_id)
        if h is None or h.TYPE_NAME != 'Int':
            continue
        if t.meta == INT_META_INDEX and train is None:
            train = int(h.unpack(t.value))
        elif speed is None:
            speed = int(h.unpack(t.value))
    return train, speed


CAPABILITY = make_capability(
    what='Train', mtype=MT_TRAIN,
    description='The controller in one train: sets its speed. Each controller '
                'hears only the commands for its own train (Int[index]).',
    subtypes=[
        SubtypeSpec(subtype=REC_CMD, name='TrainCommand', direction='in',
                    description='Set the train\'s speed: 0 stops it, 100 is full speed.',
                    input_tlvs=[TLVSpec(type_id=2, name='Int', required=True,
                                        description='Train number (meta index).'),
                                TLVSpec(type_id=2, name='Int', required=True,
                                        description='Speed, 0 to 100.')]),
        SubtypeSpec(subtype=SND_STATE, name='TrainState', direction='out',
                    description='The speed the train is set to: after each command and '
                                'for TrainStatus.',
                    output_tlvs=[TLVSpec(type_id=2, name='Int', required=True,
                                         description='Train number (meta index).'),
                                 TLVSpec(type_id=2, name='Int', required=True,
                                         description='Speed, 0 to 100.')]),
        SubtypeSpec(subtype=REC_STATUS, name='TrainStatus', direction='in',
                    description='Ask for the setting. The answer is TrainState.',
                    input_tlvs=[]),
    ],
    author='Phil Braham',
)


def main() -> None:
    p = standard_parser('UMM Train Agent: the controller in one train',
                        default_type=MT_TRAIN, default_name='Train')
    p.add_argument('--train', type=int, required=True, help='this train\'s number')
    args = parse_standard(p)
    agent = UMMAgent(host=args.host, port=args.port, process_name=args.name,
                     agent_mtype=args.type)
    apply_permanent(agent, args)
    state = {'speed': None}

    async def send_state() -> None:
        await agent.asend(mtype=args.type, subtype=SND_STATE, tlvs=[
            _int.make_tlv(args.train, meta=INT_META_INDEX), _int.make_tlv(state['speed'] or 0)])

    async def on_command(msg) -> None:
        train, speed = train_and_speed(msg)
        if train != args.train or speed is None:
            return
        speed = max(0, min(100, speed))
        state['speed'] = speed
        print(f"[TRAIN {args.train}] {'Stop' if speed == 0 else f'Speed {speed}'}", flush=True)
        await send_state()

    async def on_status(msg) -> None:
        if state['speed'] is not None:
            await send_state()

    def stop(*_):
        try:
            agent.disconnect()
        finally:
            sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    agent.connect()
    register_capability_handler(agent, dataclasses.replace(CAPABILITY, mtype=args.type))
    mine = [_int.make_subscription_tlv(args.train, MatchOp.EQ, meta=INT_META_INDEX)]
    agent.register(mtype=args.type, subtype=REC_CMD, callback=on_command, match_tlvs=mine)
    agent.register(mtype=args.type, subtype=REC_STATUS, callback=on_status)
    print(f"[TRAIN {args.train}] {args.name} (mtype {args.type}): ready", flush=True)
    try:
        agent.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
