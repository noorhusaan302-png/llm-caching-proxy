"""Expiration and aggregate byte limits are enforced."""
import os, socket, subprocess, time, unittest
from client import request
from mock_ollama import MockOllama

class CacheLimitsTests(unittest.TestCase):
    def run_case(self, settings, expected, delay=0):
        upstream=MockOllama(delay=.01,port=0)
        with socket.socket() as s:
            s.bind(('127.0.0.1',0)); port=s.getsockname()[1]
        p=subprocess.Popen([os.path.abspath(os.environ.get('PROXY_BIN','./proxy'))], env={**os.environ,'PROXY_PORT':str(port),'UPSTREAM':f'127.0.0.1:{upstream.server.server_port}',**settings}, stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            time.sleep(.3)
            def call():return request('/api/generate',{'model':'m','prompt':'same','stream':False},port=port)[2]['x-cache']
            first=call();time.sleep(delay);second=call()
            self.assertEqual([first,second],expected)
        finally:
            p.terminate();p.wait(timeout=5);upstream.stop()
    def test_expiration(self):self.run_case({'CACHE_TTL_SECONDS':'1'},['MISS','MISS'],1.1)
    def test_entry_larger_than_byte_limit_is_not_cached(self):self.run_case({'CACHE_MAX_BYTES':'1'},['MISS','MISS'])
