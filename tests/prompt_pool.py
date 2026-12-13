"""A pool of 500 distinct developer questions and a shared system prompt, for the heavy Claude API
benchmark (tests/benchmark_claude_heavy.py). Built from fixed lists and a fixed seed, so the pool
is the same on every run and every machine."""
import random

SYSTEM_PROMPT = """You are DevHelp, the internal assistant for the engineering team of a mid-sized software company. \
The people asking you questions are working developers: backend, frontend, infrastructure and data engineers, \
plus interns who are still learning. Most of them are in the middle of a task and want an answer they can act on \
right away.

How to answer:
- Lead with the direct answer in the first sentence. Do not restate the question.
- Keep the whole answer under 150 words unless the question clearly needs more. Short is better than complete.
- When code helps, give one small, correct snippet (at most 12 lines) in the language that was asked about. \
If no language was named, use Python. Do not add long explanations around the snippet.
- Prefer the standard library and widely used tools over obscure packages.
- If something is platform specific (Linux vs macOS vs Windows), say which platform your answer assumes.
- If the question has a common trap or security issue (SQL injection, race conditions, unbounded memory use, \
secrets in logs), mention it in one sentence.
- If you are not sure, say so briefly instead of guessing. Never invent function names, flags or library APIs.
- Do not use headings. Use a short bullet list only when you are listing three or more separate items.

Context about our stack, in case it matters: services are written mostly in Go, Python and Java, with some C \
and Rust for performance-sensitive parts and TypeScript on the frontend. We run on Linux in containers, use \
PostgreSQL and Redis, put services behind an HTTP reverse proxy, and use Git with pull requests and CI for \
every change."""

LANGS = ["C", "C++", "Python", "Go", "Rust", "Java", "JavaScript", "TypeScript"]

CONCEPTS = {
    "systems": ["virtual memory", "page faults", "the TLB", "copy-on-write after fork", "zombie processes",
                "signals and signal handlers", "file descriptors", "the page cache", "mmap",
                "epoll", "io_uring", "context switches", "the Linux OOM killer", "cgroups", "namespaces",
                "inodes", "hard links vs symbolic links", "the ELF file format", "dynamic linking",
                "the stack vs the heap", "memory alignment", "false sharing", "NUMA", "huge pages",
                "system calls", "the scheduler's run queue", "core dumps", "ulimit", "/proc", "strace"],
    "concurrency": ["mutexes", "spinlocks", "read-write locks", "condition variables", "semaphores",
                    "atomic operations", "memory ordering (acquire/release)", "lock-free queues",
                    "deadlocks", "livelocks", "priority inversion", "thread pools", "the actor model",
                    "async/await", "green threads", "data races", "the ABA problem", "compare-and-swap",
                    "backpressure", "work stealing"],
    "databases": ["B-tree indexes", "hash indexes", "composite indexes", "covering indexes",
                  "query plans and EXPLAIN", "transaction isolation levels", "MVCC", "write-ahead logging",
                  "two-phase commit", "foreign keys", "database normalization", "denormalization",
                  "connection pooling", "the N+1 query problem", "prepared statements", "vacuum in PostgreSQL",
                  "database sharding", "read replicas", "optimistic locking", "pessimistic locking",
                  "deadlocks in a database", "materialized views", "LSM trees", "Redis persistence (RDB vs AOF)",
                  "eventual consistency"],
    "networking": ["the TCP three-way handshake", "TCP slow start", "Nagle's algorithm", "TIME_WAIT",
                   "UDP", "DNS resolution", "TLS handshakes", "certificate chains", "SNI", "HTTP keep-alive",
                   "HTTP/2 multiplexing", "HTTP/3 and QUIC", "chunked transfer encoding",
                   "Server-Sent Events", "WebSockets", "CORS", "reverse proxies", "load balancers",
                   "NAT", "MTU and fragmentation", "SYN floods", "head-of-line blocking", "gRPC",
                   "idempotent HTTP methods", "HTTP caching headers"],
    "languages": ["Rust's borrow checker", "Rust lifetimes", "Go interfaces", "Go channels",
                  "Go's garbage collector", "Java's JIT compiler", "Java generics and type erasure",
                  "the Python GIL", "Python generators", "Python decorators", "JavaScript closures",
                  "the JavaScript event loop", "JavaScript promises", "TypeScript generics",
                  "TypeScript union types", "C undefined behavior", "C++ RAII", "C++ move semantics",
                  "C++ smart pointers", "C++ templates", "tail call optimization", "reference counting",
                  "tracing garbage collection", "string interning", "integer overflow"],
    "practice": ["git rebase", "git bisect", "git reflog", "merge conflicts", "semantic versioning",
                 "feature flags", "blue-green deployments", "canary releases", "continuous integration",
                 "code review", "unit tests vs integration tests", "property-based testing", "fuzzing",
                 "mocking in tests", "AddressSanitizer", "ThreadSanitizer", "profiling with perf",
                 "flame graphs", "structured logging", "distributed tracing", "rate limiting",
                 "circuit breakers", "retries with exponential backoff", "idempotency keys", "LRU caches",
                 "cache invalidation", "consistent hashing", "Bloom filters", "Docker image layers",
                 "Kubernetes liveness vs readiness probes", "secrets management", "SQL injection",
                 "cross-site scripting", "CSRF", "password hashing with bcrypt or Argon2", "JWTs",
                 "OAuth 2.0", "the principle of least privilege", "big-O notation", "dynamic programming"],
}

CONCEPT_TEMPLATES = [
    "Briefly, what should I know about {c}, and when does it matter in practice?",
    "Explain how {c} works under the hood.",
    "What are the most common mistakes developers make with {c}?",
    "How would you explain {c} to a new intern?",
]

TASKS = ["read a file line by line", "parse a JSON string into a data structure",
         "make an HTTP GET request with a timeout", "run two tasks concurrently and wait for both",
         "protect a shared counter from a data race", "read an environment variable with a default value",
         "write a unit test for a function that adds two numbers", "measure how long a function takes",
         "sort a list of records by two fields", "deduplicate a list while keeping the order",
         "split a string on commas and trim the spaces", "handle an error from opening a missing file",
         "implement a simple LRU cache", "compute the SHA-256 of a string",
         "open a TCP connection and send a line of text", "retry a failing call with exponential backoff",
         "format a timestamp as ISO 8601 in UTC", "count word frequencies in a text",
         "reverse a linked list", "read command-line arguments", "start a subprocess and capture its output",
         "build a string efficiently in a loop", "define an enum and switch on it",
         "parse an integer from a string safely", "write a function that takes a callback",
         "iterate over a map in sorted key order", "create a thread-safe queue",
         "check whether a string is a valid IPv4 address", "convert a byte array to hex",
         "limit a loop to N operations per second"]

ERRORS = [
    ("Segmentation fault (core dumped)", "a C program"), ("Address already in use", "a server that restarts"),
    ("Too many open files", "a Linux service"), ("connection reset by peer", "an HTTP client"),
    ("deadlock detected", "PostgreSQL"), ("ConcurrentModificationException", "Java"),
    ("fatal error: all goroutines are asleep - deadlock!", "Go"), ("borrow of moved value", "Rust"),
    ("RecursionError: maximum recursion depth exceeded", "Python"),
    ("UnhandledPromiseRejection", "Node.js"), ("certificate verify failed", "a Python script calling an HTTPS API"),
    ("OOMKilled", "a Kubernetes pod"), ("ECONNREFUSED 127.0.0.1:5432", "a Node.js app"),
    ("SSL routines::wrong version number", "a C client using OpenSSL"),
    ("Cannot read properties of undefined", "a TypeScript frontend"),
    ("double free or corruption", "a C program"), ("broken pipe", "a program writing to a socket"),
    ("could not serialize access due to concurrent update", "PostgreSQL"),
    ("CrashLoopBackOff", "Kubernetes"), ("429 Too Many Requests", "an API client"),
]

COMPARISONS = [("processes", "threads"), ("TCP", "UDP"), ("PUT", "PATCH"), ("REST", "gRPC"),
               ("PostgreSQL", "MySQL"), ("Redis", "Memcached"), ("a mutex", "a semaphore"),
               ("git merge", "git rebase"), ("containers", "virtual machines"), ("epoll", "select"),
               ("malloc", "calloc"), ("Go channels", "mutexes"), ("Rust's Box", "Rc"),
               ("a B-tree", "an LSM tree"), ("optimistic locking", "pessimistic locking"),
               ("HTTP/1.1", "HTTP/2"), ("JWT sessions", "server-side sessions"),
               ("unit tests", "end-to-end tests"), ("ArrayList", "LinkedList in Java"),
               ("async I/O", "a thread per connection")]

POOL_SIZE = 500


def build_pool(seed=2026):
    """Returns 500 distinct questions in a fixed random order (the order sets the popularity rank)."""
    rng = random.Random(seed)
    concept_qs = [t.format(c=c) for cat in CONCEPTS.values() for c in cat for t in CONCEPT_TEMPLATES]
    task_qs = [f"How do I {task} in {lang}?" for task in TASKS for lang in LANGS]
    error_qs = [f"I get \"{err}\" in {ctx}. What usually causes it and how do I fix it?" for err, ctx in ERRORS]
    compare_qs = [f"What is the difference between {a} and {b}, and when should I pick each?" for a, b in COMPARISONS]
    # Fixed mix: 250 concept questions, 200 coding tasks, all 20 errors, all 20 comparisons, 10 more concepts.
    picked = (rng.sample(concept_qs, 260) + rng.sample(task_qs, 200) + error_qs + compare_qs)
    assert len(picked) == POOL_SIZE and len(set(picked)) == POOL_SIZE
    rng.shuffle(picked)
    return picked


def fresh_prompts(n, tag, seed=7):
    """n questions that are not in the pool and never repeat (for miss-only measurements).
    `tag` keeps two sets apart, e.g. one for direct requests and one for proxied ones."""
    rng = random.Random(f"{seed}-{tag}")
    concepts = [c for cat in CONCEPTS.values() for c in cat]
    return [f"In two sentences, what is {rng.choice(concepts)}? (question {tag}-{i})" for i in range(n)]


if __name__ == "__main__":
    pool = build_pool()
    for q in pool[:15]:
        print(q)
    print(len(pool), "questions")
