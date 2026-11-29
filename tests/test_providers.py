"""Provider transport must preserve failure and missing-data distinctions."""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from opengsdl import providers
from mcp_server import nb_client


class Handler(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.requests.append(self.path)
        if self.path.startswith('/api/asset/description'):
            self.send_response(404)
            self.end_headers()
        elif self.path == '/redirect':
            self.send_response(302)
            self.send_header('Location', '/must-not-follow')
            self.end_headers()
        else:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b'private backend diagnostic')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'received': body}).encode())


class ProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def setUp(self):
        url = 'http://127.0.0.1:' + str(self.http.server_port)
        # Preserve Windows certificate/system settings while isolating product
        # configuration. Loopback fixtures must not traverse the host's proxy.
        isolated = {key: value for key, value in os.environ.items()
                    if not key.startswith(('OPENGSDL_', 'NEUROMAP_'))}
        isolated.update(OPENGSDL_SEMANTIC_URL=url,
                        NO_PROXY='127.0.0.1,localhost',
                        no_proxy='127.0.0.1,localhost')
        env = patch.dict(os.environ, isolated, clear=True)
        env.start()
        self.addCleanup(env.stop)
        registry = patch.dict(providers._providers, {}, clear=True)
        registry.start()
        self.addCleanup(registry.stop)
        Handler.requests.clear()

    def test_404_is_unlabelled_but_503_is_backend_failure(self):
        self.assertIsNone(nb_client.asset_description('/Game/Unknown'))
        with self.assertRaises(providers.ProviderError) as error:
            providers.request('semantic', 'GET', '/unavailable')
        self.assertEqual(error.exception.http_status, 503)
        self.assertNotIn('private backend diagnostic', str(error.exception))

    def test_redirect_does_not_forward_credentials(self):
        with self.assertRaises(providers.ProviderError) as error:
            providers.request('semantic', 'GET', '/redirect')
        self.assertEqual(error.exception.http_status, 302)
        self.assertEqual(Handler.requests, ['/redirect'])

    def test_write_payload_reaches_explicit_backend(self):
        result = providers.request('semantic', 'POST', '/example', body={'title': '宝箱'})
        self.assertEqual(result, {'received': {'title': '宝箱'}})

    def test_missing_backend_is_not_an_empty_result(self):
        with self.assertRaisesRegex(providers.ProviderNotConfigured, 'provider_not_configured: shots'):
            providers.request('shots', 'DELETE', '/api/shots/piles?id=example')
        providers.install('shots', providers.UnconfiguredProvider('shots'))
        self.assertFalse(providers.available('shots'))
        with self.assertRaises(providers.ProviderNotConfigured):
            providers.request('shots', 'DELETE', '/api/shots/piles?id=example')

    def test_custom_provider_must_return_an_object(self):
        class Invalid:
            def request(self, *args, **kwargs): return []
        providers.install('semantic', Invalid())
        with self.assertRaisesRegex(providers.ProviderError, 'JSON object'):
            providers.request('semantic', 'GET', '/example')


if __name__ == '__main__':
    unittest.main()
