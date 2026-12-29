"""Self-contained loopback latency benchmark with a simulated upstream."""
import argparse, json, os, socket, statistics, subprocess, tempfile, time, uuid
from client import ask
from mock_ollama import MockOllama

parser = argparse.ArgumentParser()
parser.add_argument('--samples', type=int, default=30)
parser.add_argument('--delay', type=float, default=0.05)
args = parser.parse_args()
if args.samples < 1 or args.delay < 0:
    parser.error('samples must be positive and delay nonnegative')
def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
upstream_port, proxy_port = port(), port()
mock = MockOllama(delay=args.delay, port=upstream_port)
with tempfile.TemporaryDirectory() as temp:
    binary = os.path.join(temp, 'proxy')
    subprocess.run(['cc', '-O2', '-pthread', '-o', binary, 'main.c'], check=True)
    proc = subprocess.Popen([binary], env={**os.environ, "CACHE_TRUSTED_LOCAL": "1", 'PROXY_PORT': str(proxy_port), 'UPSTREAM': f'127.0.0.1:{upstream_port}'}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                with socket.create_connection(('127.0.0.1', proxy_port), timeout=.1): break
            except OSError: time.sleep(.05)
        misses, hits = [], []
        run = uuid.uuid4().hex
        for i in range(args.samples):
            prompt = f'benchmark {run} {i}'
            for expected, results in [('MISS', misses), ('HIT', hits)]:
                ms, status, cache, _ = ask(prompt, port=proxy_port)
                if '200' not in status or cache != expected:
                    raise RuntimeError(f'expected {expected}, got {status} {cache}')
                results.append(ms)
        def summary(values):
            ordered = sorted(values)
            return {'median_ms': statistics.median(values), 'p95_ms': ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)], 'min_ms': min(values), 'max_ms': max(values)}
        prompt = f'throughput {run}'
        ask(prompt, port=proxy_port)
        count = 200
        start = time.perf_counter()
        measured = [ask(prompt, port=proxy_port) for _ in range(count)]
        elapsed = time.perf_counter() - start
        if any('200' not in row[1] for row in measured):
            raise RuntimeError('throughput request failed')
        hit_count = sum(row[2] == 'HIT' for row in measured)
        print(json.dumps({'samples': args.samples, 'simulated_upstream_delay_seconds': args.delay, 'miss': summary(misses), 'hit': summary(hits), 'throughput_requests': count, 'throughput_requests_per_second': count / elapsed, 'throughput_hit_rate': hit_count / count, 'throughput_concurrency': 1}, indent=2))
    finally:
        proc.terminate(); proc.wait(timeout=5); mock.stop()
