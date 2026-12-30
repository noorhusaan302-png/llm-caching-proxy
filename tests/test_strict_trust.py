"""Explicit trust settings retain opt-in restrictions."""
import os, socket, subprocess, time, unittest
from client import request
from mock_ollama import MockOllama

class StrictTrustTests(unittest.TestCase):
    def run_case(self, setting, credential, expected):
        upstream = MockOllama(delay=.01, port=0)
        with socket.socket() as s:
            s.bind(('127.0.0.1',0)); port=s.getsockname()[1]
        env={**os.environ,'PROXY_PORT':str(port),'UPSTREAM':f'127.0.0.1:{upstream.server.server_port}','CACHE_TRUSTED_LOCAL':setting}
        p=subprocess.Popen([os.path.abspath(os.environ.get('PROXY_BIN','./proxy'))], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(.3)
            headers={'Authorization':credential} if credential else None
            rows=[request('/api/generate',{'model':'m','prompt':'same','stream':False},port=port,headers=headers)[2]['x-cache'] for _ in range(2)]
            self.assertEqual(rows, expected)
        finally:
            p.terminate();p.wait(timeout=5);upstream.stop()
    def test_untrusted_default_bypasses(self): self.run_case('0',None,['BYPASS','BYPASS'])
    def test_trusted_local_anonymous_cache(self): self.run_case('1',None,['MISS','HIT'])
    def test_trusted_local_credentials_bypass(self): self.run_case('1','Bearer token',['BYPASS','BYPASS'])
