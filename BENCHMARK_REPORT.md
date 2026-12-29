# Proxy local benchmark and verification

Run from the repository root:

```sh
cc -O2 -pthread -o /tmp/noor-llm-test-proxy main.c
PROXY_BIN=/tmp/noor-llm-test-proxy python3 tests/test_proxy.py
python3 tests/benchmark_local.py --samples 30 --delay 0.05
```

On 2026-12-27, the integration suite passed 15 tests. One local benchmark run
using a mock upstream with 50 ms artificial delay produced these values:

| Requests | Median | p95 |
| --- | ---: | ---: |
| Cache miss | 55.45 ms | 56.94 ms |
| Cache hit | 0.59 ms | 0.89 ms |

Each sample uses a unique prompt and then repeats it; the benchmark checks the
HTTP status and cache header. The mock delay dominates misses. These numbers are
not real model latency, throughput, production performance, or a controlled
cross-machine comparison. Docker Compose and the image were not tested because
Docker is not installed in this environment. The integration tests use fixed
ports 8080 and 11434 and require those ports to be free.

## Repeatability and throughput (2026-12-27)

Two further runs of the command above returned:

| Run | Miss median / p95 | Hit median / p95 | Warm-hit throughput | Hit rate |
| --- | --- | --- | --- | --- |
| 1 | 54.95 / 57.09 ms | 0.36 / 1.49 ms | 3,601 requests/s | 200/200 (100%) |
| 2 | 55.18 / 58.40 ms | 0.38 / 1.97 ms | 4,123 requests/s | 200/200 (100%) |

Throughput is a sequential, single-client loop over 200 requests to one warmed
key; it is not a concurrent load test. The 100% hit rate is designed into this
workload and is not a production hit-rate estimate. The 50 ms mock delay is
simulated; these are not measurements of a real LLM. The Docker executable was
not available, so neither Compose validation nor an image build could be run.

A local YAML parse (`ruby -e 'require "yaml"; YAML.load_file("compose.yaml")'`)
succeeded and the document contains a `proxy` service. This does not validate
Compose semantics or prove that the image builds or runs.

## Concurrent mixed workloads (2026-12-27)

`tests/benchmark_mixed.py` runs four concurrent clients. Each workload primes
one key, then sends warm hits followed by distinct misses. It checks status,
expected X-Cache, and exact cached response equality with the priming response.
Rates exclude priming; the 0%, 50%, and 100% hit ratios are constructed,
not observed user traffic. The fixed ordering and small samples limit conclusions.

Mock upstream, 50 ms artificial delay, 40 measured requests per workload:

| Intended / actual hit ratio | Requests/s | Hit median / p95 ms | Miss median / p95 ms |
| --- | ---: | --- | --- |
| 0% / 0% | 71.84 | — | 54.68 / 57.09 |
| 50% / 50% | 141.27 | 0.65 / 1.30 | 55.52 / 56.95 |
| 100% / 100% | 4411.58 | 0.67 / 1.43 | — |

Local Ollama `qwen2.5-coder:1.5b` (Q4_K_M), 8 measured requests per workload,
`num_predict=8`, temperature 0, 4 clients, warm model:

| Intended / actual hit ratio | Requests/s | Hit median / p95 ms | Miss median / p95 ms |
| --- | ---: | --- | --- |
| 0% / 0% | 10.38 | — | 316.34 / 593.05 |
| 50% / 50% | 46.63 | 0.50 / 0.56 | 106.77 / 170.50 |
| 100% / 100% | 4844.94 | 0.52 / 0.57 | — |

These are local exploratory measurements on short prompts and outputs, not
production or general LLM performance. In particular the real-model p95s use
only 4–8 observations per class. In the 50% case hits are submitted first,
so the mix is not randomized or representative. A cache hit must match the
primed JSON; this does not verify the correctness of generated content.

Reproduce mock and real runs (the model must already be installed; no model
was downloaded for this measurement):

```sh
python3 tests/benchmark_mixed.py --count 40 --workers 4
OLLAMA_HOST=127.0.0.1:11435 ollama serve
# In another terminal:
python3 tests/benchmark_mixed.py --real --upstream-port 11435 --count 8 --workers 4
```

Stop the Ollama server afterward. Three targeted mock integration tests passed:
`test_miss_then_hit_returns_identical_ollama_json`, `test_errors_are_not_cached`,
and `test_upstream_down_returns_502`. They verify the named behavior with a
mock, not every possible network failure. The previously recorded full suite
passed 15 tests. Docker remained unavailable; YAML parsing alone does not
validate an image build, container execution, or runtime networking.

## After implementation changes (2026-12-27)

Local Qwen 2.5 Coder 1.5B, Q4_K_M; eight requests per workload, two repeats, warm model. Values show run 1 / run 2; p95 has only 4–8 observations. Padding is ASCII characters, not tokens. Zero observed errors. Raw records: `benchmark_after.jsonl`. Memory was not measured.

| Workers | Padding | Constructed / observed hits | req/s | Hit median, p95 ms | Miss median, p95 ms |
| ---: | ---: | --- | --- | --- | --- |
| 1 | 0 | 0% / 0%, 0% | 22.27 / 18.44 | — / — | 44.02, 48.03 / 46.89, 90.81 |
| 1 | 0 | 50% / 50%, 50% | 42.93 / 42.54 | 0.29, 0.36 / 0.29, 0.42 | 45.84, 47.62 / 46.42, 48.43 |
| 1 | 0 | 100% / 100%, 100% | 3073.57 / 2083.99 | 0.25, 0.39 / 0.36, 0.50 | — / — |
| 1 | 1024 | 0% / 0%, 0% | 5.76 / 5.72 | — / — | 171.10, 180.62 / 174.88, 177.15 |
| 1 | 1024 | 50% / 50%, 50% | 11.25 / 11.25 | 0.28, 0.37 / 0.33, 0.48 | 177.98, 179.23 / 176.14, 180.65 |
| 1 | 1024 | 100% / 100%, 100% | 2284.22 / 1979.08 | 0.31, 0.45 / 0.37, 0.67 | — / — |
| 4 | 0 | 0% / 0%, 0% | 18.09 / 21.71 | — / — | 186.68, 243.64 / 180.05, 183.53 |
| 4 | 0 | 50% / 50%, 50% | 36.98 / 41.92 | 2.12, 2.65 / 0.57, 1.01 | 149.07, 211.19 / 116.43, 184.12 |
| 4 | 0 | 100% / 100%, 100% | 5571.68 / 3623.73 | 0.41, 0.56 / 0.58, 0.92 | — / — |
| 4 | 1024 | 0% / 0%, 0% | 5.56 / 5.49 | — / — | 695.96, 733.89 / 724.53, 745.18 |
| 4 | 1024 | 50% / 50%, 50% | 10.93 / 11.28 | 0.68, 1.08 / 0.69, 0.80 | 446.43, 720.79 / 441.99, 708.14 |
| 4 | 1024 | 100% / 100%, 100% | 4578.08 / 1786.35 | 0.62, 0.72 / 1.73, 2.07 | — / — |

With a locally installed model, start `OLLAMA_HOST=127.0.0.1:11435 ollama serve`; run `python3 tests/benchmark_mixed.py --real --upstream-port 11435 --count 8 --workers N --prompt-length P` twice for N=1,4 and P=0,1024, then stop the server. Hits precede misses; this is not representative production traffic. The earlier 316/593 ms miss and 0.52/0.57 ms hit baseline used four workers, eight requests and no padding; tiny samples and changing machine load limit comparison. Measurements preceded the final socket-timeout and logging changes.

After the final proxy changes, `/usr/bin/time -l python3 tests/benchmark_mixed.py
--count 40 --workers 4` completed successfully with the simulated 50 ms
upstream. The 0%, 50%, and 100% hit workloads achieved 71.43, 141.60, and
5982.91 requests/s respectively; observed hit ratios matched the constructed
ratios and no request errors were observed. Median/p95 were 56.07/57.46 ms
for misses at 0%, and 0.54/0.94 ms for hits at 100%. macOS `time` reported
53,133,312 bytes maximum resident set size for the benchmark command; this is
not an isolated measurement of proxy memory, since the benchmark also builds
and runs the proxy and hosts the mock server.

## TTL, memory budget and coalescing rerun

The real-model matrix used the installed Qwen 2.5 Coder 1.5B model, eight requests per workload, two repeats, the prior output cap, and the same constructed ratios and prompt padding. Mock rows use 40 requests with a 50 ms artificial upstream delay. RSS is a post-workload proxy sample in KiB. It excludes the Ollama process. Throughput and latency exclude priming.

### Real local model

| Workers | Pad chars | Actual hit rate | req/s | Hit median / p95 ms | Miss median / p95 ms | Proxy RSS KiB | Errors |
| ---: | ---: | ---: | ---: | --- | --- | ---: | ---: |
| 1 | 0 | 0% | 18.61 | — | 51.46 / 66.46 | 1792 | 0 |
| 1 | 0 | 50% | 38.14 | 0.35 / 0.47 | 50.88 / 56.08 | 1888 | 0 |
| 1 | 0 | 100% | 896.40 | 0.75 / 2.06 | — | 1904 | 0 |
| 1 | 0 | 0% | 19.28 | — | 52.06 / 54.83 | 1792 | 0 |
| 1 | 0 | 50% | 40.83 | 0.38 / 0.45 | 48.36 / 50.98 | 1872 | 0 |
| 1 | 0 | 100% | 1356.90 | 0.38 / 0.77 | — | 1888 | 0 |
| 1 | 1024 | 0% | 4.56 | — | 205.83 / 358.72 | 1296 | 0 |
| 1 | 1024 | 50% | 10.58 | 0.74 / 2.48 | 188.95 / 192.66 | 1360 | 0 |
| 1 | 1024 | 100% | 562.07 | 1.03 / 3.88 | — | 1376 | 0 |
| 1 | 1024 | 0% | 5.40 | — | 183.12 / 201.16 | 1584 | 0 |
| 1 | 1024 | 50% | 11.01 | 2.57 / 5.58 | 176.77 / 189.38 | 1616 | 0 |
| 1 | 1024 | 100% | 1751.87 | 0.41 / 0.58 | — | 1632 | 0 |
| 4 | 0 | 0% | 19.46 | — | 201.29 / 213.70 | 1808 | 0 |
| 4 | 0 | 50% | 43.25 | 0.66 / 0.98 | 115.48 / 183.57 | 1856 | 0 |
| 4 | 0 | 100% | 420.66 | 3.58 / 4.19 | — | 1872 | 0 |
| 4 | 0 | 0% | 19.06 | — | 187.71 / 222.47 | 1792 | 0 |
| 4 | 0 | 50% | 39.10 | 2.81 / 3.65 | 133.26 / 196.31 | 1888 | 0 |
| 4 | 0 | 100% | 1711.40 | 1.27 / 2.25 | — | 1904 | 0 |
| 4 | 1024 | 0% | 5.40 | — | 683.21 / 796.33 | 1552 | 0 |
| 4 | 1024 | 50% | 10.75 | 1.19 / 2.37 | 461.17 / 741.96 | 1600 | 0 |
| 4 | 1024 | 100% | 556.67 | 4.47 / 7.88 | — | 1648 | 0 |
| 4 | 1024 | 0% | 5.23 | — | 750.81 / 771.84 | 1344 | 0 |
| 4 | 1024 | 50% | 10.30 | 0.53 / 0.87 | 487.39 / 775.24 | 1376 | 0 |
| 4 | 1024 | 100% | 2767.69 | 0.74 / 1.17 | — | 1392 | 0 |

### Simulated upstream

| Workers | Pad chars | Actual hit rate | req/s | Hit median / p95 ms | Miss median / p95 ms | Proxy RSS KiB | Errors |
| ---: | ---: | ---: | ---: | --- | --- | ---: | ---: |
| 4 | 0 | 0% | 68.16 | — | 56.06 / 73.29 | 1936 | 0 |
| 4 | 0 | 50% | 119.06 | 1.47 / 2.79 | 59.27 / 86.90 | 1952 | 0 |
| 4 | 0 | 100% | 6006.98 | 0.49 / 0.94 | — | 1952 | 0 |

Use the prior matrix command with one and four workers, zero and 1,024 padding characters and two repeats. Raw outputs are in `benchmark_v3.jsonl` and `benchmark_v3_mock.jsonl`. Sample counts are small, runs shared the machine with the repository evaluation, and the workload uses distinct miss keys. Coalescing is verified by the upstream call-count integration test. These measurements do not establish a throughput gain or production p95.

### Final binary rerun

The same matrix was repeated after tightening framing and forwarded-header checks. Use these final-binary raw records for current comparisons. All 192 real-model and 120 mock measured requests completed with the intended cache statuses. Each workload samples RSS after timing and excludes Ollama memory.

#### Final real Qwen

| Workers | Pad chars | Hit rate | req/s | Hit median / p95 ms | Miss median / p95 ms | RSS KiB | Errors |
| ---: | ---: | ---: | ---: | --- | --- | ---: | ---: |
| 1 | 0 | 0% | 22.30 | — | 44.34 / 46.01 | 1248 | 0 |
| 1 | 0 | 50% | 44.62 | 0.21 / 0.23 | 44.71 / 45.43 | 1344 | 0 |
| 1 | 0 | 100% | 5020.66 | 0.15 / 0.24 | — | 1344 | 0 |
| 1 | 0 | 0% | 22.51 | — | 44.08 / 46.12 | 1792 | 0 |
| 1 | 0 | 50% | 44.91 | 0.26 / 0.27 | 44.24 / 44.78 | 1840 | 0 |
| 1 | 0 | 100% | 4161.16 | 0.19 / 0.25 | — | 1840 | 0 |
| 1 | 1024 | 0% | 6.01 | — | 165.80 / 168.86 | 1824 | 0 |
| 1 | 1024 | 50% | 11.82 | 0.18 / 0.27 | 168.96 / 170.61 | 1856 | 0 |
| 1 | 1024 | 100% | 4256.83 | 0.18 / 0.26 | — | 1872 | 0 |
| 1 | 1024 | 0% | 5.61 | — | 178.18 / 182.00 | 1840 | 0 |
| 1 | 1024 | 50% | 11.16 | 0.22 / 0.29 | 178.14 / 182.61 | 1872 | 0 |
| 1 | 1024 | 100% | 847.09 | 0.34 / 5.36 | — | 1424 | 0 |
| 4 | 0 | 0% | 23.54 | — | 160.28 / 175.50 | 1760 | 0 |
| 4 | 0 | 50% | 47.88 | 0.64 / 0.88 | 106.38 / 165.68 | 1872 | 0 |
| 4 | 0 | 100% | 5302.99 | 0.50 / 0.64 | — | 1888 | 0 |
| 4 | 0 | 0% | 24.47 | — | 156.18 / 166.10 | 1792 | 0 |
| 4 | 0 | 50% | 48.65 | 0.64 / 0.78 | 103.65 / 163.17 | 1856 | 0 |
| 4 | 0 | 100% | 4567.84 | 0.49 / 0.81 | — | 1888 | 0 |
| 4 | 1024 | 0% | 5.97 | — | 658.97 / 678.55 | 1872 | 0 |
| 4 | 1024 | 50% | 12.12 | 0.64 / 0.72 | 411.32 / 658.54 | 1424 | 0 |
| 4 | 1024 | 100% | 4433.67 | 0.63 / 0.82 | — | 1456 | 0 |
| 4 | 1024 | 0% | 6.07 | — | 651.74 / 664.40 | 1840 | 0 |
| 4 | 1024 | 50% | 11.80 | 0.63 / 0.74 | 426.13 / 676.47 | 1872 | 0 |
| 4 | 1024 | 100% | 4799.16 | 0.52 / 0.72 | — | 1904 | 0 |

#### Final mock

| Workers | Pad chars | Hit rate | req/s | Hit median / p95 ms | Miss median / p95 ms | RSS KiB | Errors |
| ---: | ---: | ---: | ---: | --- | --- | ---: | ---: |
| 4 | 0 | 0% | 72.42 | — | 55.75 / 56.50 | 1968 | 0 |
| 4 | 0 | 50% | 143.31 | 0.39 / 0.55 | 56.18 / 56.43 | 1984 | 0 |
| 4 | 0 | 100% | 7964.69 | 0.43 / 0.60 | — | 2000 | 0 |

Raw data are in `benchmark_v3_final.jsonl` and `benchmark_v3_mock_final.jsonl`. At four workers and zero prompt padding, warm-hit median was 0.49–0.50 ms this iteration and 0.41–0.58 ms in the previous matched matrix. All-miss median was 156–160 ms versus 180–187 ms. Run order and concurrent machine load were uncontrolled, so the difference is observational. The coalescing test uses simultaneous identical cold requests. The benchmark matrix uses unique cold requests and does not isolate coalescing speed.

The last benchmark matrix preceded the switch from formatted key assembly
to bounded copies preserving the same key bytes. The post-change test suite
passed under UndefinedBehaviorSanitizer. RSS is a point sample, and neither
that sample nor the cache byte budget establishes peak process memory use.

## Sustained worker-pool experiments

Apple M4, 16 GiB RAM, macOS 27.0.1. The client reused a fixed-size thread
pool with one request per connection, prewarmed a key outside the timed
interval, and generated distinct miss keys. Desired mix is randomized
deterministically per worker. Each measurement lasted about ten seconds.
CPU and RSS are proxy process samples and exclude Ollama and client costs.
The proxy binary from the previous iteration is the baseline. Machine load
and model state were not controlled between repeats. The current C binary
has bounded workers; the earlier binary from this iteration had the first
worker-pool implementation but lacked the later rejection drain.

A warmup with space-separated padding produced a reply outside the cache
policy and the paired run was aborted. The reported runs use repeated ASCII
padding matching the earlier harness. This comparison cannot be generalized
to arbitrary prompt token counts or output framing.

Run from the proxy project root after building your binary. Use the same
flags on the saved baseline binary with `--baseline`.

```sh
cc -Wall -Wextra -Werror -O2 -pthread -o proxy main.c
python3 tests/benchmark_sustained.py --binary ./proxy --clients 4 --seconds 10 --hit-ratio 0.5
python3 tests/benchmark_sustained.py --binary ./proxy --clients 32 --workers 4 --queue 4 --seconds 10 --hit-ratio 0.5 --padding 1024
# With an already installed Qwen model in local Ollama on port 11435:
python3 tests/benchmark_sustained.py --binary ./proxy --real --upstream-port 11435 --clients 4 --seconds 10 --hit-ratio 0.5 --padding 1024
```

### Local Qwen 2.5 Coder 1.5B

| Binary | Clients | Pad | Target / observed hit % | OK / total | 503 / transport | OK/s | Hit p50 / p95 / p99 ms | Miss p50 / p95 / p99 ms | CPU s / RSS KiB |
| --- | ---: | ---: | --- | --- | --- | ---: | --- | --- | --- |
| noor-proxy-v3 | 4 | 1024 | 50% / 46.3% | 67 / 67 | 0 / 0 | 6.07 | 0.45 / 2.43 / 3.21 | 1222.75 / 1377.27 / 1391.16 | 0.02 / 2032 |
| noor-proxy-prod | 4 | 1024 | 50% / 45.9% | 74 / 74 | 0 / 0 | 6.65 | 0.41 / 3.59 / 4.16 | 1101.56 / 1146.69 / 1151.95 | 0.02 / 2448 |
| noor-proxy-v3 | 4 | 1024 | 50% / 45.1% | 71 / 71 | 0 / 0 | 6.51 | 0.45 / 5.00 / 5.30 | 1129.71 / 1181.92 / 1182.51 | 0.02 / 2096 |
| noor-proxy-prod | 4 | 1024 | 50% / 44.7% | 76 / 76 | 0 / 0 | 6.99 | 0.39 / 3.55 / 7.47 | 1025.98 / 1118.01 / 1127.76 | 0.02 / 2320 |
| noor-proxy-prod | 1 | 0 | 0% / 0.0% | 83 / 83 | 0 / 0 | 8.23 | — | 118.37 / 145.66 / 258.56 | 0.02 / 2416 |
| noor-proxy-prod | 8 | 0 | 100% / 100.0% | 95156 / 95156 | 0 / 0 | 9514.38 | 0.69 / 1.46 / 2.94 | — | 5.32 / 2304 |
| noor-proxy-prod-final | 4 | 1024 | 50% / 43.0% | 79 / 79 | 0 / 0 | 7.25 | 0.31 / 1.23 / 1.28 | 953.99 / 1094.94 / 1116.45 | 0.02 / 2544 |
| noor-proxy-prod-current | 4 | 1024 | 50% / 42.5% | 80 / 80 | 0 / 0 | 7.44 | 0.28 / 1.49 / 1.95 | 922.82 / 990.80 / 1007.94 | 0.01 / 2608 |

### Mock upstream with 50 ms delay

| Binary | Clients | Pad | Target / observed hit % | OK / total | 503 / transport | OK/s | Hit p50 / p95 / p99 ms | Miss p50 / p95 / p99 ms | CPU s / RSS KiB |
| --- | ---: | ---: | --- | --- | --- | ---: | --- | --- | --- |
| noor-proxy-v3 | 4 | 0 | 50% / 49.2% | 1419 / 1419 | 0 / 0 | 141.16 | 0.55 / 1.15 / 1.78 | 55.25 / 57.20 / 58.21 | 0.43 / 2224 |
| noor-proxy-prod-final | 4 | 0 | 50% / 49.2% | 1415 / 1415 | 0 / 0 | 140.75 | 0.58 / 1.30 / 1.67 | 55.24 / 57.62 / 58.24 | 0.38 / 2560 |
| noor-proxy-prod-final | 32 | 1024 | 50% / 49.8% | 1437 / 131429 | 5301 / 124691 | 142.19 | 33.05 / 57.44 / 77.11 | 81.75 / 112.65 / 129.72 | 2.51 / 2544 |
| noor-proxy-prod-current | 32 | 1024 | 50% / 48.5% | 1428 / 119732 | 118273 / 31 | 141.36 | 31.79 / 57.06 / 59.21 | 86.27 / 111.55 / 114.41 | 2.13 / 2528 |

Raw JSONL includes unexpected HTTP status and cache/body checks. In the
repeated four-client Qwen comparison, the previous binary delivered
6.07–6.51 successful requests/s and the initial pool binary 6.65–6.99.
The difference is observational. Under mock saturation with four workers
and four queue slots, the initial pool binary produced 5,301 delivered 503s
and 124,691 transport errors. With the bounded rejection drain the workload
produced 118,273 delivered 503s, 31 transport errors and 1,428 successful
responses, with no detected cache/body mismatch. The queue high-water counter
was four and queue depth returned to zero. Closed-loop retry rates differ
between runs. The proxy still depends on client retry limits and upstream
capacity controls. These short local runs do not establish long-term stability.

## Docker release-gate follow-up

A native current-code repeat against the installed local Qwen model used four
clients, 1,024 ASCII padding characters, a constructed 50% hit workload and
10.70 seconds. It completed 81/81 requests at 7.57 requests/s with no observed
cache/body mismatch. Actual hit ratio was 42.0%; hit p50/p95/p99 was
0.25/1.61/1.66 ms and miss p50/p95/p99 was 905.58/915.55/940.40 ms.
This short sample is not a container benchmark.

A separate native mock saturation repeat used 32 clients, four workers and a
four-slot queue. It observed 1,530 successes, 128,689 readable 503 responses
and 40 transport errors in 10.07 seconds. Peak queue was four, returning to
zero. Raw output is in `benchmark_docker_iteration.jsonl`. Compare prior
runs cautiously because client retry rates and machine load are not controlled.

## Corrected 30-minute mock soak

The corrected harness completed 1,800.05 seconds with four clients, eight
workers, a 16-slot queue, a 50 ms mock upstream and a 50% target hit ratio.
All 255,419 requests returned success, with zero transport errors, incorrect
warm response bodies, unexpected unique-key hits, unrecognized cache
statuses or proxy errors. Five warm-key requests were served as misses.
The cache TTL was 300 seconds. This is consistent with expiry, but the harness
did not timestamp those individual events and cannot prove their causes.
Throughput was 141.90 requests/s. Hit p50/p95/p99 were 0.60/1.32/1.95 ms.
Miss p50/p95/p99 were 55.78/57.98/60.51 ms. Sampled peak proxy RSS was
2,544 KiB and sampled peak cache bytes were 53,100. The final queue was empty.
These are sampled measurements on a local mock, not a proof of memory stability
under all loads. Raw data are in `soak_verified.jsonl`.


The completed 1,800-second mock soak is in `soak_isolation_final.jsonl`: 255,163 successes, zero warm-body mismatches and zero proxy or transport errors. Only warm bodies were compared; unique miss bodies were not verified. Eight warm misses have no individual timing evidence. The benchmark now records the first 100 warm-miss elapsed times for future runs; that does not establish their cause by itself.


A 30-second local mock run with eight clients checked every successful response against its exact prompt: 8,607 successes, zero incorrect bodies, zero transport errors and zero proxy errors; sampled peak RSS 2,560 KiB. Raw result: `benchmark_full_body_mock.jsonl`. This is not a real-model or 30-minute full-body test.


A 30-minute full-body mock soak completed 255,334 successful requests with zero incorrect response bodies, transport errors, or internal proxy errors. Five warm misses occurred at 300.122, 600.189, 900.293, 1200.364, and 1500.424 seconds, consistent with the 300-second TTL. Sampled peak RSS was 2,416 KiB. Raw results: `soak_full_body_30min.jsonl`. This used the binary built before the later tenant-isolation changes and is not a real-model test.

The 30-minute full-body mock soak against the tenant-capable binary completed
247,795 successful requests, with zero incorrect response bodies, transport
errors or proxy errors. Five warm misses occurred at 300.055, 600.138,
900.206, 1200.261 and 1500.323 seconds, consistent with the 300-second TTL.
This workload enabled legacy single-domain cache mode, not tenant credential
mode. Raw data: `soak_tenant_latest.jsonl`.

A separate 10-second direct-proxy saturation with 32 clients, four workers and
four queue slots returned 1,396 successes, 130,160 readable 503s and nine
transport errors; all nine were macOS `ConnectionResetError` errno 54. It
verified no incorrect mock response bodies among successes. The final queue
was empty. These counts identify the error class but not the socket-level cause
of each reset; direct-proxy overload behavior remains a limitation. Raw data:
`benchmark_saturation_latest.jsonl`.

## Four-tenant full-response mock soak

Run from the repository root:

```sh
cc -Wall -Wextra -Werror -O2 -pthread -o /tmp/noor-multitenant-soak main.c
python3 tests/benchmark_sustained.py --binary /tmp/noor-multitenant-soak --clients 4 --tenants 4 --seconds 1800 --hit-ratio 0.5 --workers 8 --queue 16
```

`--tenants` uses one client per randomly generated tenant key, a shared warm prompt, and a mock upstream with a distinct sequence-numbered response per miss. Every successful response is checked; warm hits must match that tenant's most recent warm miss, and a response previously assigned to another tenant is rejected. Unique prompts include the worker ID. Results are local mock measurements, not real-model performance or a complete proof of isolation under all concurrency patterns.

The 1,800.05-second run completed 247,653 successful requests with zero incorrect bodies, zero unexpected unique-prompt hits, zero connection errors and zero reported proxy errors. The 20 warm misses occurred around the five 300-second TTL boundaries. Actual hit rate was 49.97%, throughput 137.58 successful requests/second, hit p50/p95 0.715/1.743 ms, miss p50/p95 56.58/61.63 ms, sampled peak proxy RSS 2,608 KiB and CPU time 92.51 seconds. Raw results: `benchmark_multitenant_30min.jsonl`. A five-second smoke run first completed 651 correct responses. The full regression suite passed 39 tests.

## 1.0.0-rc.1 verification

Host: Apple Silicon Mac, macOS, 10 CPUs, 16 GB, on battery. `main.c` SHA-256
`d136b7cf…4beea0`; benchmarked binary SHA-256 `e9229722…054ba`, reproduced
byte for byte from that source with the same output file name.

### 60-minute four-tenant soak, local Qwen

```sh
mkdir -p /tmp/rc && cc -Wall -Wextra -Werror -O2 -pthread -o /tmp/rc/soak-rc main.c
caffeinate -is python3 tests/benchmark_sustained.py --binary /tmp/rc/soak-rc --real \
  --upstream-port 11434 --clients 4 --tenants 4 --seconds 3600 --hit-ratio 0.5 \
  --workers 8 --queue 16
```

Model `qwen2.5-coder:1.5b` (Ollama digest `d7372fd82851`), 8 predicted tokens,
temperature 0. Raw output: `soak_qwen_multitenant_60min.jsonl`.

| Measure | Result |
| --- | --- |
| Duration | 3,600.4 s |
| Requests, all HTTP 200 | 60,183 |
| Transport errors, other HTTP errors, proxy errors | 0 |
| Incorrect or cross-tenant bodies | 0 |
| Unexpected hits on unique prompts | 0 |
| Cache hit ratio | 49.98% (50% requested) |
| Throughput | 16.7 requests/s, bounded by model misses |
| Hit latency p50 / p95 / p99 | 0.29 / 0.50 / 0.72 ms |
| Miss latency p50 / p95 / p99 | 466 / 546 / 611 ms |
| Proxy RSS, per-minute samples | 1,888 to 2,080 KiB, no upward trend |
| Sampled peak RSS / CPU time | 2,112 KiB / 10.8 s |
| Warm-key misses | 44: four tenants at each of 11 TTL expiries, 300 s apart |

Every response had to be a complete generation. A warm hit had to equal that
tenant's last generated body, byte for byte, and a body seen for one tenant
was rejected for any other. Ollama stamps each generation with a creation time
and durations, so bodies from different tenants differ even for one prompt.
This does not check that the model's text is correct. Load was light for the
proxy: one client per tenant, peak queue 1, no rejections.

### Overload, before and after

"Before" is the source at the start of this verification, which already had a
250 ms rejection drain. Three alternating runs per cell, 10 s each:

```sh
python3 tests/benchmark_sustained.py --binary BIN --clients N --workers 4 --queue 4 --seconds 10 --hit-ratio 0.5
```

Across 16, 32 and 48 clients, both binaries returned 1,339 to 1,445 successes
and 123,130 to 145,071 readable 503s per run, with **zero resets** and no
incorrect bodies. Hit p95 was 56 to 84 ms and sampled peak RSS 2,176 to
2,272 KiB. This workload therefore does not distinguish the two versions.
Raw output: `benchmark_overload_rc.jsonl`.

`tests/late_client_probe.py` does. Twenty rejected clients per delay read the
503, wait, then finish their upload:

| Upload delay | Resets before | Resets after |
| --- | --- | --- |
| 0 s, 0.1 s | 0/20 | 0/20 |
| 0.5 s, 1.0 s, 1.5 s | 20/20 | 0/20 |
| 3.0 s | 20/20 | 20/20 |

Raw output: `benchmark_late_client.jsonl`. The remaining case is beyond the
2 s `REJECT_LINGER_MS` window.

### Rejection pool exhaustion

800 incomplete connections against one busy worker and a one-slot queue: all
800 read a 503, the pool peaked at 512 with 288 (first run) and 279 (final run)
oldest entries evicted, returned to 0, and `/healthz` returned 200. Sampled
peak RSS 1,824 KiB, which can miss an instantaneous peak. Raw output:
`benchmark_rejection_exhaustion_rc.txt`.

## Local TLS workload follow-up

A 60-second, four-client TLS test against the local Compose stack and mock upstream used two tenant keys, checked each cache-hit body against its tenant's initial response, and paced each client by 200 ms. It completed 1,096 correct hits in 60.31 seconds, with zero errors, wrong bodies, or rate-limit responses; end-to-end p50/p95 were 16.02/20.75 ms. Run `PYTHONPATH=tests python3 tests/tls_sustained.py`; output contains local container metadata and should be handled accordingly. Sanitized result: `benchmark_tls_paced.json`. This test did not collect container memory or exercise Qwen.

An earlier unpaced 60-second attempt recorded 446 successful responses, 10,088 rate-limit responses and 113,608 client exceptions, but did not retain exception types. Its subsequent outage request also reset during the TLS handshake. A separate unpaced 10-second diagnostic recorded 3,806 `ConnectionResetError` exceptions while both containers remained running and the proxy health check reported healthy. A five-second unpaced diagnostic reported no exceptions and 4,044 rate-limit responses. At that point the cause was not established.

After correcting the TLS benchmark to fail on any failed preliminary check, its repeat completed 1,117 correct hits in 60.33 seconds with no wrong bodies, errors, or rate-limit responses; p50/p95 were 10.98/19.24 ms. Results: `benchmark_tls_paced_final.json`. This remains a paced local mock test.

### Docker Desktop forwarding follow-up

On macOS ARM64, packet capture inside the Nginx network namespace found no matching ClientHello for 3,301 sampled host-side handshake failures; Docker-internal positive controls worked and the capture reported no packet drops. Docker Desktop logged rejected guest dials, while the VM's 10,536-port ephemeral range accumulated thousands of `TIME_WAIT` connections to the listener. Closing ingress-generated 503s from the Nginx side reduced this pressure: a subsequent 60-second unpaced four-client local mock trial completed 43,338 responses (1,860 HTTP 200 and 41,478 expected 503) without client errors. These experiments do not establish native Linux behavior or production capacity. A different reuse trial had 12 timeouts that did not recur in three immediate repeats; their cause remains unknown. Reproduce the local ingress workloads with `python3 tests/benchmark_tls_ingress.py --targets mock proxy tls`.

### Connection-reuse timeout investigation

After waiting for host Java workloads to exit, 20 ten-second baseline trials returned 7,199 HTTP 200s and 253,539 expected overload 503s with no client errors. Five otherwise identical trials with four CPU-burning processes returned 1,800 HTTP 200s and 22,553 expected 503s with no client errors. One Java-contaminated attempt was excluded and retried. Median per-trial p95 was 4.07 ms in the baseline and 13.97 ms under load; these are medians of trial p95s, not pooled request percentiles. Median sampled host process CPU, normalized by logical CPU count, was 67.21% and 88.52%, respectively. An existing AST container remained running and its CPU was recorded; these are not an isolated-machine result. The previous 12 timeouts were not reproduced, so their cause is unknown; possible causes include transient Docker Desktop forwarding, host scheduling or CPU contention. Proxy request logging was disabled to match the workload, so sampled proxy metrics are timestamped but individual successful requests cannot be correlated to proxy logs. Native Linux x86-64 and hosted CI remain unverified. Per-run samples and timestamps are in `tls-reuse-results-quiet-20261228/`; reproduce with `python3 tests/benchmark_tls_reuse.py --wait-for-java --output <empty-directory>`.
