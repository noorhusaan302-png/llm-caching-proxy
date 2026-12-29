"""Upstream deadlines apply to both plain HTTP and TLS handshakes."""
import os, socket, subprocess, threading, time, unittest
from client import request

class DeadlineTests(unittest.TestCase):
    def exercise(self, tls):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            proxy_port = reserved.getsockname()[1]
        def stall():
            try:
                client, _ = listener.accept()
                with client:
                    time.sleep(2.5)
            finally:
                listener.close()
        thread = threading.Thread(target=stall, daemon=True)
        thread.start()
        env = {**os.environ, 'UPSTREAM': ('https://' if tls else 'http://') + f'127.0.0.1:{port}',
               'PROXY_PORT': str(proxy_port), 'IO_TIMEOUT_SECONDS': '1'}
        proc = subprocess.Popen([os.environ.get('PROXY_BIN', './proxy')], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(.3)
            start = time.monotonic()
            _, status, _, _ = request('/api/generate', {'model':'m','prompt':'deadline','stream':False}, port=proxy_port)
            self.assertIn('502', status)
            self.assertLess(time.monotonic() - start, 2.2)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            thread.join(timeout=4)
    def test_plain_upstream_timeout(self): self.exercise(False)
    def test_tls_handshake_timeout(self): self.exercise(True)
