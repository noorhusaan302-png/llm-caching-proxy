"""Credential and tenant cache boundaries, including concurrent requests."""
import concurrent.futures, os, socket, subprocess, time, unittest
from client import request
from mock_ollama import MockOllama

class TenantIsolationTests(unittest.TestCase):
    def setUp(self):
        self.upstream = MockOllama(delay=.05, port=0)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0)); self.port = s.getsockname()[1]
        env = {**os.environ, 'PROXY_PORT':str(self.port), 'UPSTREAM':f'127.0.0.1:{self.upstream.server.server_port}', 'PROXY_TENANT_KEYS':','.join(('a'*64,'b'*64))}
        self.process = subprocess.Popen([os.path.abspath(os.environ.get('PROXY_BIN','./proxy'))], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(.3)
    def tearDown(self):
        self.process.terminate(); self.process.wait(timeout=5); self.upstream.stop()
    def call(self, tenant, credential, prompt='same'):
        headers = {'X-Proxy-Tenant-Key':tenant, 'Authorization':credential}
        return request('/api/generate', {'model':'m','prompt':prompt,'stream':False}, port=self.port, headers=headers)
    def test_tenants_and_full_credentials_have_distinct_cache_entries(self):
        a,b='a'*64,'b'*64
        for tenant,cred in ((a,'Bearer first'),(b,'Bearer first'),(a,'Bearer second')):
            self.assertEqual(self.call(tenant,cred)[2]['x-cache'],'MISS')
            self.assertEqual(self.call(tenant,cred)[2]['x-cache'],'HIT')
        self.assertEqual(self.upstream.calls, 3)
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            rows=list(pool.map(lambda i:self.call(a if i%2 else b,'Bearer first'),range(12)))
        self.assertTrue(all(row[2]['x-cache']=='HIT' for row in rows))
        self.assertEqual(self.upstream.calls,3)
    def test_unknown_and_overlong_credentials_are_rejected(self):
        self.assertIn('401', self.call('c'*64,'Bearer first')[1])
        self.assertIn('400', self.call('a'*64,'x'*1200)[1])
