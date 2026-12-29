"""Count resets seen by rejected clients that finish uploading after a delay.

Usage: python3 tests/late_client_probe.py ./proxy [clients-per-delay]
"""
import json, os, socket, subprocess, sys, time
from mock_ollama import MockOllama

def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]

def main():
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    mock, port = MockOllama(delay=0.05, port=0), free_port()
    proxy = subprocess.Popen([os.path.abspath(sys.argv[1])], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, "PROXY_PORT": str(port), "UPSTREAM": f"127.0.0.1:{mock.server.server_port}",
             "PROXY_WORKERS": "1", "PROXY_QUEUE": "1", "IO_TIMEOUT_SECONDS": "60"})
    try:
        time.sleep(0.5)
        pins = []
        for _ in range(2):   # one for the worker, one for the queue slot
            pins.append(socket.create_connection(("127.0.0.1", port))); time.sleep(0.1)
        results = {}
        for delay in (0.0, 0.1, 0.5, 1.0, 1.5, 3.0):
            conns = []
            for _ in range(count):
                conn = socket.create_connection(("127.0.0.1", port), timeout=5)
                conn.sendall(b"POST /api/generate HTTP/1.1\r\nHost: localhost\r\nContent-Length: 10\r\n\r\n")
                conns.append([conn, conn.recv(1024).startswith(b"HTTP/1.1 503"), False])
            time.sleep(delay)
            for row in conns:
                try:
                    row[0].sendall(b"01234"); time.sleep(0.005); row[0].sendall(b"56789")
                    while row[0].recv(1024): pass
                except OSError:
                    row[2] = True
                row[0].close()
            results[str(delay)] = {"clients": count, "read_503": sum(r[1] for r in conns), "resets": sum(r[2] for r in conns)}
        print(json.dumps({"binary": os.path.basename(sys.argv[1]), "by_upload_delay_seconds": results}))
    finally:
        for pin in pins: pin.close()
        proxy.kill(); proxy.wait(); mock.stop()

if __name__ == "__main__":
    main()
