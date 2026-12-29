"""Overload is rejected while worker and queue limits stay fixed."""
import os, socket, subprocess, time, unittest

class BoundedPoolTests(unittest.TestCase):
    def test_full_queue_returns_503_and_recovers(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0)); port=s.getsockname()[1]
        env={**os.environ,'PROXY_PORT':str(port),'PROXY_WORKERS':'1','PROXY_QUEUE':'1','IO_TIMEOUT_SECONDS':'2'}
        p=subprocess.Popen([os.path.abspath(os.environ.get('PROXY_BIN','./proxy'))],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        sockets=[]
        try:
            time.sleep(.3)
            for _ in range(2):
                s=socket.create_connection(('127.0.0.1',port),timeout=3);s.sendall(b'POST /api/generate HTTP/1.1\r\nHost: localhost\r\n');sockets.append(s);time.sleep(.15)
            third=socket.create_connection(('127.0.0.1',port),timeout=3)
            with third:
                third.sendall(b'GET /proxy/stats HTTP/1.1\r\nHost: localhost\r\n\r\n')
                self.assertTrue(third.recv(1024).startswith(b'HTTP/1.1 503 '))
            for s in sockets:s.close()
            sockets.clear();time.sleep(.5)
            with socket.create_connection(('127.0.0.1',port),timeout=3) as check:
                check.sendall(b'GET /proxy/stats HTTP/1.1\r\nHost: localhost\r\n\r\n')
                self.assertTrue(check.recv(1024).startswith(b'HTTP/1.1 200 '))
        finally:
            for s in sockets:s.close()
            p.terminate();p.wait(timeout=8)
