"""Synthetic requests through the actual Waitress header translation layer."""
import os
from unittest.mock import patch
import unittest

from flask import Flask, jsonify, request
from waitress.proxy_headers import proxy_headers_middleware

import preferences


class Transport(unittest.TestCase):
    def probe(self, configured='', peer='192.0.2.3', forwarded=None, scheme='http'):
        app = Flask(__name__)

        @app.get('/')
        def inspect():
            before = request.is_secure
            report = preferences.transport_status()
            self.assertEqual(before, request.is_secure)
            return jsonify(report)

        app.testing = True
        app.wsgi_app = proxy_headers_middleware(app.wsgi_app, trusted_proxy=configured or None,
                                                trusted_proxy_headers={'x-forwarded-proto'})
        headers = {'X-Forwarded-For':'192.0.2.1', 'X-Forwarded-Host':'private.invalid'}
        if forwarded:
            headers['X-Forwarded-Proto'] = forwarded
        with patch.dict(os.environ, TRUSTED_PROXY=configured):
            result = app.test_client().get('/', base_url=scheme+'://app.invalid', headers=headers,
                                           environ_overrides={'REMOTE_ADDR':peer})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(set(result.json), {'https','proxy'})
        return result.json

    def test_direct_and_forged_headers(self):
        self.assertIsNone(preferences.transport_status())
        self.assertEqual(self.probe(forwarded='https'), dict(https=False,proxy='unset'))
        self.assertEqual(self.probe(scheme='https'), dict(https=True,proxy='unset'))
        self.assertEqual(self.probe('192.0.2.1',forwarded='https'), dict(https=False,proxy='different'))

    def test_trusted(self):
        self.assertEqual(self.probe('192.0.2.3',forwarded='https'),dict(https=True,proxy='matched'))
        self.assertEqual(self.probe('2001:db8::1','2001:db8::1','https'),dict(https=True,proxy='matched'))

    def test_misconfigured(self):
        for proto in (None,'http'):
            self.assertEqual(self.probe('192.0.2.3',forwarded=proto),dict(https=False,proxy='matched'))
        self.assertEqual(self.probe('not-an-address'),dict(https=False,proxy='invalid'))


if __name__ == '__main__':
    unittest.main()
