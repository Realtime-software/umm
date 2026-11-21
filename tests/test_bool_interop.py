"""
Bool values agree between the Python and C implementations.

    python3 -m unittest tests.test_bool_interop -v

A Bool is sent as 4 bytes (big-endian 0 or 1). C agents used to send a
single byte, and the C side used to read only the first byte, so a Python
True (00 00 00 01) read as false in C and a C Bool could not be decoded in
Python. Every reader now treats any non-zero byte as true, so both forms
work, and every writer sends 4 bytes.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from umm.agent import UMMAgent                                    # noqa: E402
from umm.core.tlv import TLV, decode_all                          # noqa: E402
from umm.types.builtin import BoolType                            # noqa: E402
from test_slow_subscriber import _RouterThread, _wait_until       # noqa: E402
from test_size_limits import C_ROUTER                             # noqa: E402
from test_basic_checks import _CRouterProc                        # noqa: E402

BOOL = 7
TRUE4, FALSE4 = b'\x00\x00\x00\x01', b'\x00\x00\x00\x00'
TRUE1, FALSE1 = b'\x01', b'\x00'           # the form older C agents sent
MT, ST = 4242, 1


class PythonBoolTypeTest(unittest.TestCase):

    def test_reads_both_forms(self):
        b = BoolType()
        self.assertTrue(b.unpack(TRUE4))
        self.assertTrue(b.unpack(TRUE1))
        self.assertFalse(b.unpack(FALSE4))
        self.assertFalse(b.unpack(FALSE1))

    def test_writes_four_bytes(self):
        self.assertEqual(BoolType().pack(True), TRUE4)
        self.assertEqual(BoolType().pack(False), FALSE4)


class _RouterMatching:
    """A subscription on Bool = true gets only the true messages, whatever their form."""

    def make_router(self):
        raise NotImplementedError

    def setUp(self):
        import logging
        logging.getLogger('umm').setLevel(logging.CRITICAL)
        self.rt = self.make_router()
        self.rt.start()
        self.agents = []

    def tearDown(self):
        for a in self.agents:
            a.disconnect()
        self.rt.stop()

    def agent(self, name):
        a = UMMAgent(host='127.0.0.1', port=self.rt.port, process_name=name)
        a.connect()
        self.agents.append(a)
        return a

    def check(self, sub_value: bytes, op: int, expect: list):
        got = []
        sub = self.agent('BoolSub')
        sub.register(mtype=MT, subtype=ST, match_tlvs=[TLV(BOOL, sub_value, match=op)],
                     callback=lambda m: got.append(decode_all(m.tdata.value)[1].value))
        time.sleep(0.3)
        pub = self.agent('BoolPub')
        for tag, value in [(b'T4', TRUE4), (b'F4', FALSE4), (b'T1', TRUE1), (b'F1', FALSE1)]:
            pub.send(mtype=MT, subtype=ST, tlvs=[TLV(BOOL, value), TLV(1, tag)])
        _wait_until(lambda: len(got) >= len(expect), 5)
        time.sleep(0.3)                     # anything extra would arrive by now
        self.assertEqual(sorted(got), sorted(expect))

    def test_equal_true(self):
        self.check(TRUE4, 0, [b'T4', b'T1'])

    def test_equal_false(self):
        self.check(FALSE4, 0, [b'F4', b'F1'])

    def test_not_equal_true(self):
        self.check(TRUE4, 1, [b'F4', b'F1'])

    def test_one_byte_subscription(self):
        self.check(TRUE1, 0, [b'T4', b'T1'])


class PythonRouterBoolTest(_RouterMatching, unittest.TestCase):
    def make_router(self):
        return _RouterThread(plugin_port=0)


@unittest.skipUnless(os.path.isfile(C_ROUTER), "C router not built (make -C umm-c)")
class CRouterBoolTest(_RouterMatching, unittest.TestCase):
    def make_router(self):
        return _CRouterProc()


C_PROG = r'''
#include <stdio.h>
#include "umm_tlv.h"
int main(void) {
    uint8_t buf[64]; size_t off = 0;
    tlv_encode_bool(buf, sizeof buf, &off, true);
    tlv_encode_bool(buf, sizeof buf, &off, false);
    for (size_t i = 0; i < off; i++) printf("%02x", buf[i]);
    const uint8_t t4[4] = {0,0,0,1}, t1[1] = {1}, f4[4] = {0};
    printf(" %d%d%d\n", tlv_bool_value(t4, 4), tlv_bool_value(t1, 1), tlv_bool_value(f4, 4));
    return 0;
}
'''


@unittest.skipUnless(shutil.which('cc') and
                     os.path.isfile(os.path.join(ROOT, 'umm-c', 'build', 'libumm.a')),
                     "no C compiler, or umm-c not built")
class CLibraryBoolTest(unittest.TestCase):

    def test_encodes_four_bytes_and_reads_both_forms(self):
        with tempfile.TemporaryDirectory() as d:
            src, exe = os.path.join(d, 'b.c'), os.path.join(d, 'b')
            with open(src, 'w') as f:
                f.write(C_PROG)
            subprocess.run(['cc', '-std=c11', '-I', os.path.join(ROOT, 'umm-c', 'include'),
                            src, '-o', exe, '-L', os.path.join(ROOT, 'umm-c', 'build'),
                            '-lumm', '-lm'], check=True, capture_output=True)
            out = subprocess.run([exe], capture_output=True, text=True, check=True).stdout.split()
        # two TLVs: type 7, match 0, meta 0, length 4, value
        self.assertEqual(out[0], '00000007' '00000000' '00000000' '00000004' '00000001'
                                 '00000007' '00000000' '00000000' '00000004' '00000000')
        self.assertEqual(out[1], '110')


if __name__ == '__main__':
    unittest.main()
