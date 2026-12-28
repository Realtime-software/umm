"""umm.tools.certs: a Python without certificates is given some."""
import os
import ssl
import unittest
from unittest import mock

from umm.tools import certs


class CertsTest(unittest.TestCase):
    def go(self, cafile, env=()):
        paths = mock.Mock(cafile=cafile, capath=None)
        with mock.patch.dict(os.environ, dict(env)), \
                mock.patch.object(certs.ssl, 'get_default_verify_paths', return_value=paths):
            for k in ('SSL_CERT_FILE', 'SSL_CERT_DIR'):
                if k not in dict(env):
                    os.environ.pop(k, None)
            return certs.use_certificates(), os.environ.get('SSL_CERT_FILE')

    @unittest.skipIf(os.name == 'nt', 'Windows has its own')
    def test_only_when_there_are_none(self):
        self.assertEqual(self.go('/its/own.pem'), ('', None))
        self.assertEqual(self.go(None, {'SSL_CERT_FILE': '/mine.pem'}), ('', '/mine.pem'))
        used, env = self.go(None)
        self.assertEqual(used, env)
        self.assertGreater(len(ssl.create_default_context(cafile=used).get_ca_certs()), 20)


if __name__ == '__main__':
    unittest.main()
