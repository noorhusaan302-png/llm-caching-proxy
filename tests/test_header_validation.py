"""Reject ambiguous request headers before forwarding."""
import os, socket, subprocess, time, unittest

class HeaderValidationTests(unittest.TestCase):
    def test_duplicate_host_and_invalid_name_are_rejected(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1',0)); port=s.getsockname()[1]
        p=subprocess.Popen([os.path.abspath(os.environ.get('PROXY_BIN','./proxy'))],env={**os.environ,'PROXY_PORT':str(port)},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            time.sleep(.3)
            for header in (b'Host: one\r\nHost: two\r\n', b'Host: local\r\nInvalid Name: x\r\n'):
                with socket.create_connection(('127.0.0.1',port),timeout=3) as s:
                    s.sendall(b'GET /api/tags HTTP/1.1\r\n'+header+b'\r\n')
                    self.assertIn(b'400 Bad Request',s.recv(1024))
        finally:
            p.terminate();p.wait(timeout=5)
