// LLM Caching Proxy: a drop-in cache in front of Ollama (or any OpenAI-compatible server).
// Point your app at this proxy instead of Ollama. Repeated requests are answered from
// memory; everything else is passed through untouched.

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <stdint.h>
#include <unistd.h>
#include <pthread.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <netdb.h>
#include <signal.h>
#include <errno.h>
#include <sys/time.h>
#include <time.h>
#include <fcntl.h>
#include <poll.h>
#include <limits.h>
#include <stdatomic.h>
#include <stdarg.h>

#define PROXY_VERSION  "1.0.0-rc.1"

#define HEADER_MAX     16384             // max size of request headers
#define BODY_MAX       (8 * 1024 * 1024) // max request body (8 MB)
#define RESPONSE_MAX   (32 * 1024 * 1024)// max upstream response we will cache (32 MB)
#define BUCKETS        4096              // hash table size for O(1) cache lookups

// ---------------- config (set with environment variables) ----------------
static int  proxy_port = 8080;
static char upstream_host[256] = "127.0.0.1";
static char upstream_port[16]  = "11434";
static int  cache_capacity = 100;
static int io_timeout_seconds = 120;
static int cache_ttl = 300;
static size_t cache_byte_limit = 64 * 1024 * 1024;
static int trusted_local_cache;
/* Each configured 64-character secret identifies one cache namespace. */
static char tenant_keys[32][65];
static int tenant_count;
static const char *proxy_bind = "127.0.0.1";
enum { MAX_WORKERS = 128, MAX_QUEUE = 1024 };
static int worker_count = 32;
static int queue_capacity = 64;
static volatile sig_atomic_t stop_requested;
static int shutdown_timeout_seconds = 25;  // hard limit on graceful drain
static int reject_linger_ms = 2000;        // how long a rejected socket may finish sending
static int log_requests;

// Per-request facts, owned by the worker that is handling the connection.
static _Thread_local const char *log_route, *log_cache;
static _Thread_local int log_status, linger_needed;

static struct {
    pthread_mutex_t lock;
    pthread_cond_t ready;
    int sockets[MAX_QUEUE];
    int first, queued, peak_queued, active, closing;
} pool = {.lock = PTHREAD_MUTEX_INITIALIZER, .ready = PTHREAD_COND_INITIALIZER};

static _Atomic unsigned long long accepted, completed, overloaded, errors;
static _Atomic unsigned long long hits, misses, evictions, work_us;
static _Atomic unsigned long long reject_active, reject_peak, reject_evicted;

static void request_stop(int signal_number) {
    (void)signal_number;
    stop_requested = 1;
}

// One JSON object per line on stderr. Callers pass only fixed strings and numbers,
// never request bytes, so prompts and credentials cannot reach the log.
__attribute__((format(printf, 2, 3)))
static void log_event(const char *event, const char *format, ...) {
    char line[512];
    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    int used = snprintf(line, sizeof(line), "{\"ts\":%lld.%03ld,\"event\":\"%s\"",
                        (long long)now.tv_sec, now.tv_nsec / 1000000, event);
    va_list arguments;
    va_start(arguments, format);
    used += vsnprintf(line + used, sizeof(line) - (size_t)used - 2, format, arguments);
    va_end(arguments);
    if (used > (int)sizeof(line) - 3) used = (int)sizeof(line) - 3;
    line[used++] = '}';
    line[used++] = '\n';
    if (write(STDERR_FILENO, line, (size_t)used) < 0) return;
}

static void shutdown_expired(int signal_number) {
    (void)signal_number;
    static const char line[] = "{\"event\":\"shutdown_timeout\"}\n";
    if (write(STDERR_FILENO, line, sizeof(line) - 1) < 0) _exit(1);
    _exit(1);
}

typedef struct Flight {
    const char *key;
    struct Flight *next;
} Flight;

static void set_io_timeout(int fd) {
    struct timeval timeout = { .tv_sec = io_timeout_seconds, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
}

// ---------------- LRU cache: doubly linked list + hash index ----------------
// The list keeps recency order (head = newest). The hash table finds a key in O(1).
typedef struct CacheNode {
    char *key;              // "PATH\nBODY": same request = same key
    char *response;         // the full raw HTTP response from upstream
    size_t response_len, bytes;
    double expires;
    uint64_t hash;
    struct CacheNode *prev, *next;   // LRU list
    struct CacheNode *bucket_next;   // hash chain
} CacheNode;

typedef struct {
    int capacity, size;
    CacheNode *head, *tail;
    CacheNode *buckets[BUCKETS];
    pthread_mutex_t lock;
    size_t bytes;
    Flight *flights;
    pthread_cond_t changed;
} LRUCache;

static LRUCache cache;

static uint64_t fnv1a(const char *s) {
    uint64_t h = 1469598103934665603ULL;
    for (; *s; s++) { h ^= (unsigned char)*s; h *= 1099511628211ULL; }
    return h;
}

static void list_unlink(LRUCache *c, CacheNode *n) {
    if (n->prev) n->prev->next = n->next; else c->head = n->next;
    if (n->next) n->next->prev = n->prev; else c->tail = n->prev;
    n->prev = n->next = NULL;
}

static void list_push_front(LRUCache *c, CacheNode *n) {
    n->prev = NULL;
    n->next = c->head;
    if (c->head) c->head->prev = n;
    c->head = n;
    if (!c->tail) c->tail = n;
}

static CacheNode *bucket_find(LRUCache *c, const char *key, uint64_t h) {
    for (CacheNode *n = c->buckets[h % BUCKETS]; n; n = n->bucket_next)
        if (n->hash == h && strcmp(n->key, key) == 0) return n;
    return NULL;
}

static void bucket_remove(LRUCache *c, CacheNode *target) {
    CacheNode **pp = &c->buckets[target->hash % BUCKETS];
    while (*pp && *pp != target) pp = &(*pp)->bucket_next;
    if (*pp) *pp = target->bucket_next;
}

static void cache_remove(LRUCache *c, CacheNode *n) {
    list_unlink(c, n);
    bucket_remove(c, n);
    c->bytes -= n->bytes;
    c->size--;
    free(n->key);
    free(n->response);
    free(n);
}

static double monotonic_seconds(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (double)now.tv_sec + (double)now.tv_nsec / 1e9;
}

// Under one mutex, either copy a hit or become the sole producer for this key.
static char *cache_lookup(LRUCache *c, const char *key, size_t *length, Flight *flight) {
    uint64_t hash = fnv1a(key);
    struct timespec deadline;
    clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_sec += io_timeout_seconds;

    pthread_mutex_lock(&c->lock);
    for (;;) {
        CacheNode *node = bucket_find(c, key, hash);
        if (node && node->expires <= monotonic_seconds()) {
            cache_remove(c, node);
            node = NULL;
        }
        if (node) {
            char *copy = malloc(node->response_len);
            if (copy) {
                memcpy(copy, node->response, node->response_len);
                *length = node->response_len;
                hits++;
                list_unlink(c, node);
                list_push_front(c, node);
            }
            pthread_mutex_unlock(&c->lock);
            return copy;
        }
        Flight *active = c->flights;
        while (active && strcmp(active->key, key)) active = active->next;
        if (!active) {
            misses++;
            flight->key = key;
            flight->next = c->flights;
            c->flights = flight;
            break;
        }
        if (pthread_cond_timedwait(&c->changed, &c->lock, &deadline) != 0) break;
    }
    pthread_mutex_unlock(&c->lock);
    return NULL;
}

static void flight_end(LRUCache *c, Flight *flight) {
    if (!flight->key) return;
    pthread_mutex_lock(&c->lock);
    Flight **entry = &c->flights;
    while (*entry != flight) entry = &(*entry)->next;
    *entry = flight->next;
    pthread_cond_broadcast(&c->changed);
    pthread_mutex_unlock(&c->lock);
}

static void cache_put(LRUCache *c, const char *key, const char *resp, size_t len) {
    size_t bytes = sizeof(CacheNode) + strlen(key) + 1 + len;
    if (bytes > cache_byte_limit) return;
    uint64_t h = fnv1a(key);
    pthread_mutex_lock(&c->lock);
    CacheNode *n = bucket_find(c, key, h);
    if (n) {                          // already cached (two misses raced): just refresh it
        list_unlink(c, n);
        list_push_front(c, n);
        pthread_mutex_unlock(&c->lock);
        return;
    }
    n = calloc(1, sizeof(CacheNode));
    if (!n) { pthread_mutex_unlock(&c->lock); return; }
    n->key = strdup(key);
    n->response = malloc(len);
    if (!n->key || !n->response) { free(n->key); free(n->response); free(n); pthread_mutex_unlock(&c->lock); return; }
    memcpy(n->response, resp, len);
    n->response_len = len;
    n->bytes = bytes;
    n->expires = monotonic_seconds() + cache_ttl;
    n->hash = h;
    n->bucket_next = c->buckets[h % BUCKETS];
    c->buckets[h % BUCKETS] = n;
    list_push_front(c, n);
    c->size++;

    c->bytes += bytes;
    while (c->size > c->capacity || c->bytes > cache_byte_limit) {
        cache_remove(c, c->tail);
        evictions++;
    }
    pthread_mutex_unlock(&c->lock);
}

// ---------------- small helpers ----------------
static int write_all(int fd, const char *buf, size_t len) {
    while (len > 0) {
        ssize_t n = write(fd, buf, len);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        buf += n; len -= (size_t)n;
    }
    return 0;
}

static void send_error(int fd, const char *status, const char *msg) {
    errors++;
    log_status = atoi(status);
    linger_needed = 1;   // the peer may still be sending; see linger_close()
    char out[512];
    int body_len = snprintf(NULL, 0, "{\"error\": \"%s\"}", msg);
    snprintf(out, sizeof(out),
        "HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n{\"error\": \"%s\"}",
        status, body_len, msg);
    write_all(fd, out, strlen(out));
}

static void send_json(int fd, const char *status, const char *json) {
    char head[160];
    size_t size = strlen(json);
    int length = snprintf(head, sizeof(head),
        "HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %zu\r\nConnection: close\r\n\r\n",
        status, size);
    if (length > 0 && (size_t)length < sizeof(head) && write_all(fd, head, (size_t)length) == 0)
        write_all(fd, json, size);
}

static void send_metrics(int fd) {
    int active, queued, peak_queued, entries;
    size_t bytes;
    pthread_mutex_lock(&pool.lock);
    active = pool.active;
    queued = pool.queued;
    peak_queued = pool.peak_queued;
    pthread_mutex_unlock(&pool.lock);
    pthread_mutex_lock(&cache.lock);
    entries = cache.size;
    bytes = cache.bytes;
    pthread_mutex_unlock(&cache.lock);
    char json[1024];
    snprintf(json, sizeof(json),
        "{\"version\":\"" PROXY_VERSION "\",\"accepted\":%llu,\"completed\":%llu,\"overloaded\":%llu,\"proxy_errors\":%llu,"
        "\"cache_hits\":%llu,\"cache_miss_producers\":%llu,\"capacity_evictions\":%llu,\"worker_time_us\":%llu,"
        "\"active\":%d,\"queued\":%d,\"peak_queued\":%d,\"cache_entries\":%d,\"cache_bytes\":%zu,"
        "\"reject_active\":%llu,\"reject_peak\":%llu,\"reject_evicted\":%llu}",
        atomic_load(&accepted), atomic_load(&completed), atomic_load(&overloaded), atomic_load(&errors),
        atomic_load(&hits), atomic_load(&misses), atomic_load(&evictions), atomic_load(&work_us),
        active, queued, peak_queued, entries, bytes,
        atomic_load(&reject_active), atomic_load(&reject_peak), atomic_load(&reject_evicted));
    send_json(fd, "200 OK", json);
}

// Validate each physical field line before looking up or forwarding its values.
static int valid_headers(const char *message, const char *end) {
    const char *line = strstr(message, "\r\n");
    if (!line || line > end) return 0;
    for (const char *p = message; p < line; p++) {
        if ((unsigned char)*p < 32 || *p == 127) return 0;
    }
    while (line < end) {
        line += 2;
        const char *finish = strstr(line, "\r\n");
        const char *colon = strchr(line, ':');
        if (!finish || !colon || colon == line || colon >= finish) return 0;
        for (const char *p = line; p < colon; p++) {
            if (!((*p >= 'A' && *p <= 'Z') || (*p >= 'a' && *p <= 'z') ||
                  (*p >= '0' && *p <= '9') || strchr("!#$%&'*+-.^_`|~", *p))) return 0;
        }
        for (const char *p = colon + 1; p < finish; p++) {
            if (((unsigned char)*p < 32 && *p != '\t') || *p == 127) return 0;
        }
        line = finish;
    }
    return line == end;
}

// Case-insensitive header lookup. Copies the value into dest. Returns 1 if found.
static int get_header(const char *headers, const char *name, char *dest, size_t dest_size) {
    size_t name_len = strlen(name);
    const char *line = strstr(headers, "\r\n");
    while (line && line[2] != '\r') {
        line += 2;
        if (strncasecmp(line, name, name_len) == 0 && line[name_len] == ':') {
            const char *v = line + name_len + 1;
            while (*v == ' ' || *v == '\t') v++;
            size_t i = 0;
            while (v[i] && v[i] != '\r' && i < dest_size - 1) { dest[i] = v[i]; i++; }
            int truncated = v[i] != '\r' && v[i] != '\0';
            while (i && (dest[i - 1] == ' ' || dest[i - 1] == '\t')) i--;
            dest[i] = '\0';
            return truncated ? 2 : 1;
        }
        line = strstr(line, "\r\n");
    }
    return 0;
}

static int header_count(const char *headers, const char *name) {
    size_t length = strlen(name);
    const char *line = strstr(headers, "\r\n");
    int count = 0;
    while (line && line[2] != '\r') {
        line += 2;
        if (strncasecmp(line, name, length) == 0 && line[length] == ':') count++;
        line = strstr(line, "\r\n");
    }
    return count;
}

// An unrecognized request header can carry identity or affect upstream behavior.
// Only cache the small set whose values the proxy either normalizes or ignores
// consistently. The existing forwarding path does not forward arbitrary fields.
static int has_unknown_request_header(const char *headers) {
    static const char *allowed[] = {"Host", "Content-Length", "Content-Type", "X-Proxy-Tenant-Key",
        "Connection", "User-Agent", "Accept", "Accept-Encoding"};
    const char *line = strstr(headers, "\r\n");
    while (line && line[2] != '\r') {
        line += 2;
        const char *end = strstr(line, "\r\n");
        const char *colon = memchr(line, ':', (size_t)(end - line));
        size_t len = (size_t)(colon - line);
        int known = 0;
        for (size_t i = 0; i < sizeof(allowed) / sizeof(allowed[0]); i++) {
            if (strlen(allowed[i]) == len && strncasecmp(line, allowed[i], len) == 0) {
                known = 1;
                break;
            }
        }
        if (!known) return 1;
        line = end;
    }
    return 0;
}

// Only generation requests are worth caching. Everything else (model lists, pulls...) passes through.
static int is_cacheable(const char *method, const char *path) {
    if (strcmp(method, "POST") != 0) return 0;
    return strcmp(path, "/api/generate") == 0 || strcmp(path, "/api/chat") == 0 ||
           strcmp(path, "/v1/chat/completions") == 0 || strcmp(path, "/v1/completions") == 0;
}

// A response with a declared length is cacheable only when the whole body arrived.
// Chunked framing is forwarded but not cached until it can be validated safely.
static int complete_response(char *record, size_t len) {
    if (len < 12 || strncmp(record, "HTTP/1.", 7) || strncmp(record + 9, "200", 3)) return 0;
    record[len] = '\0';
    char *end = strstr(record, "\r\n\r\n");
    if (!end) return 0;
    if (header_count(record, "Content-Length") > 1) return 0;
    char value[128];
    if (get_header(record, "Transfer-Encoding", value, sizeof(value))) return 0;
    if (get_header(record, "Set-Cookie", value, sizeof(value)) ||
        get_header(record, "Cache-Control", value, sizeof(value)) ||
        get_header(record, "Vary", value, sizeof(value))) return 0;
    if (get_header(record, "Content-Length", value, sizeof(value))) {
        char *tail;
        errno = 0;
        long n = strtol(value, &tail, 10);
        if (errno || tail == value || *tail || n < 0) return 0;
        return len - (size_t)(end + 4 - record) == (size_t)n;
    }
    return 0;
}

static int connect_with_timeout(int fd, const struct sockaddr *address, socklen_t length,
                                int milliseconds) {
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) return -1;
    int result = connect(fd, address, length);
    if (result < 0 && errno == EINPROGRESS) {
        struct pollfd pending = {.fd = fd, .events = POLLOUT};
        int error = 0;
        socklen_t error_size = sizeof(error);
        if (poll(&pending, 1, milliseconds) > 0 &&
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &error_size) == 0 && error == 0) result = 0;
    }
    if (fcntl(fd, F_SETFL, flags) < 0) return -1;
    return result;
}

static int connect_upstream(int milliseconds) {
    struct addrinfo hints = {0}, *res, *rp;
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(upstream_host, upstream_port, &hints, &res) != 0) return -1;
    int sock = -1;
    for (rp = res; rp; rp = rp->ai_next) {
        sock = socket(rp->ai_family, rp->ai_socktype, rp->ai_protocol);
        if (sock < 0) continue;
        set_io_timeout(sock);
        if (connect_with_timeout(sock, rp->ai_addr, rp->ai_addrlen, milliseconds) == 0) break;
        close(sock); sock = -1;
    }
    freeaddrinfo(res);
    return sock;
}

static ssize_t read_before(int fd, char *bytes, size_t count, double deadline) {
    for (;;) {
        double left = deadline - monotonic_seconds();
        if (left <= 0) { errno = ETIMEDOUT; return -1; }
        struct pollfd input = {.fd = fd, .events = POLLIN};
        int ready = poll(&input, 1, (int)(left * 1000.0) + 1);
        if (ready > 0) return read(fd, bytes, count);
        if (ready == 0) { errno = ETIMEDOUT; return -1; }
        if (errno != EINTR) return -1;
    }
}

static long response_length(const char *headers, int lengths) {
    if (!lengths) return -1;
    char field[32];
    if (get_header(headers, "Content-Length", field, sizeof(field)) != 1 ||
        !field[0] || strspn(field, "0123456789") != strlen(field)) return -2;
    errno = 0;
    long size = strtol(field, NULL, 10);
    return errno ? -2 : size;
}

// ---------------- request handling ----------------
static void handle_client(int client) {
    // 1. Read until the end of the headers.
    char head[HEADER_MAX + 1];
    size_t got = 0;
    double request_deadline = monotonic_seconds() + io_timeout_seconds;
    char *end_of_headers = NULL;
    while (got < HEADER_MAX) {
        ssize_t n = read_before(client, head + got, HEADER_MAX - got, request_deadline);
        if (n <= 0) break;
        got += (size_t)n;
        head[got] = '\0';
        if ((end_of_headers = strstr(head, "\r\n\r\n"))) break;
    }
    if (!end_of_headers) { send_error(client, "400 Bad Request", "Malformed request"); return; }
    if (!valid_headers(head, end_of_headers)) {
        send_error(client, "400 Bad Request", "Invalid header field"); return;
    }
    size_t header_len = (size_t)(end_of_headers - head) + 4;

    char method[16] = {0}, path[2048] = {0}, version[9] = {0};
    int line_end = 0;
    if (sscanf(head, "%15s %2047s %8s%n", method, path, version, &line_end) != 3 ||
        path[0] != '/' || (strcmp(version, "HTTP/1.1") && strcmp(version, "HTTP/1.0")) ||
        strncmp(head + line_end, "\r\n", 2)) {
        send_error(client, "400 Bad Request", "Malformed request line"); return;
    }

    static const char *routes[] = {"/api/generate", "/api/chat", "/v1/chat/completions", "/v1/completions"};
    int probe = !strcmp(path, "/healthz") || !strcmp(path, "/readyz") || !strcmp(path, "/metrics");
    log_route = probe ? NULL : "other";
    for (size_t i = 0; i < sizeof(routes) / sizeof(routes[0]); i++)
        if (!strcmp(path, routes[i])) log_route = routes[i];

    if (!strcmp(method, "CONNECT") || header_count(head, "Upgrade") || header_count(head, "Expect")) {
        send_error(client, "400 Bad Request", "Unsupported HTTP feature"); return;
    }

    if (header_count(head, "Host") > 1 ||
        (!strcmp(version, "HTTP/1.1") && header_count(head, "Host") != 1)) {
        send_error(client, "400 Bad Request", "Invalid Host header"); return;
    }

    // 2. Read the whole body using Content-Length (the old version did a single 8 KB read).
    char cl[32] = "0";
    if (header_count(head, "Content-Length") > 1) { send_error(client, "400 Bad Request", "Duplicate Content-Length"); return; }
    if (get_header(head, "Content-Length", cl, sizeof(cl)) == 2) {
        send_error(client, "400 Bad Request", "Content-Length is too long"); return;
    }
    if (!cl[0] || strspn(cl, "0123456789") != strlen(cl)) {
        send_error(client, "400 Bad Request", "Invalid Content-Length"); return;
    }
    char *cl_end;
    errno = 0;
    long body_len = strtol(cl, &cl_end, 10);
    if (errno || cl_end == cl || *cl_end != '\0') { send_error(client, "400 Bad Request", "Invalid Content-Length"); return; }
    char transfer_encoding[128];
    if (get_header(head, "Transfer-Encoding", transfer_encoding, sizeof(transfer_encoding))) {
        send_error(client, "400 Bad Request", "Transfer-Encoding is not supported"); return;
    }
    if (body_len < 0 || body_len > BODY_MAX) { send_error(client, "413 Payload Too Large", "Request body too large"); return; }

    if (got - header_len > (size_t)body_len) {
        send_error(client, "400 Bad Request", "Unexpected bytes after request"); return;
    }
    if (!strcmp(method, "GET") && body_len == 0) {
        if (!strcmp(path, "/healthz")) { send_json(client, "200 OK", "{\"status\":\"ok\"}"); return; }
        if (!strcmp(path, "/metrics")) { send_metrics(client); return; }
        if (!strcmp(path, "/readyz")) {
            // Ready means the model server accepts TCP connections, not that a model is loaded.
            int probe_socket = connect_upstream(2000);
            if (probe_socket < 0) send_json(client, "503 Service Unavailable", "{\"status\":\"upstream_unreachable\"}");
            else { close(probe_socket); send_json(client, "200 OK", "{\"status\":\"ready\"}"); }
            return;
        }
    }

    char *body = malloc((size_t)body_len + 1);
    if (!body) { send_error(client, "500 Internal Server Error", "Out of memory"); return; }
    size_t have = got - header_len;
    if (have > (size_t)body_len) have = (size_t)body_len;
    memcpy(body, head + header_len, have);
    while (have < (size_t)body_len) {
        ssize_t n = read_before(client, body + have, (size_t)body_len - have, request_deadline);
        if (n <= 0) break;
        have += (size_t)n;
    }
    body[have] = '\0';
    if (have < (size_t)body_len) { free(body); send_error(client, "400 Bad Request", "Incomplete body"); return; }

    // 3. Cache lookup. The key is the path plus the exact body, so the model, prompt,
    //    messages and options all have to match. Different model = different entry.
    char request_auth[1024], api_key[1024], cookie[1024], cache_control[128], cache_ctype[128];
    int has_key = get_header(head, "x-api-key", api_key, sizeof(api_key));
    int has_cookie = get_header(head, "Cookie", cookie, sizeof(cookie));
    int has_ctype = get_header(head, "Content-Type", cache_ctype, sizeof(cache_ctype));
    int has_auth = get_header(head, "Authorization", request_auth, sizeof(request_auth));
    if (has_key == 2 || has_cookie == 2 || has_ctype == 2 || has_auth == 2) {
        send_error(client, "431 Request Header Fields Too Large", "Forwarded header is too long");
        free(body);
        return;
    }
    char tenant_key[65] = {0};
    int tenant_header = get_header(head, "X-Proxy-Tenant-Key", tenant_key, sizeof(tenant_key));
    if (header_count(head, "X-Proxy-Tenant-Key") > 1 || tenant_header == 2) {
        send_error(client, "400 Bad Request", "Invalid tenant credential"); free(body); return;
    }
    int tenant = -1;
    if (tenant_header == 1 && strlen(tenant_key) == 64) {
        for (int i = 0; i < tenant_count; i++) {
            unsigned char diff = 0;
            for (int j = 0; j < 64; j++) diff |= (unsigned char)(tenant_key[j] ^ tenant_keys[i][j]);
            if (!diff) tenant = i;
        }
    }
    if (tenant_header && tenant < 0) {
        send_error(client, "401 Unauthorized", "Invalid tenant credential"); free(body); return;
    }
    int namespace_allowed = tenant_count ? tenant >= 0 : trusted_local_cache && !tenant_header;
    int cacheable = namespace_allowed && is_cacheable(method, path) && !has_unknown_request_header(head) && !has_auth
        && !has_key && !has_cookie && !get_header(head, "Cache-Control", cache_control, sizeof(cache_control))
        && (!has_ctype || strcasecmp(cache_ctype, "application/json") == 0)
        && !memchr(body, '\0', (size_t)body_len);
    char *key = NULL;
    if (cacheable) {
        size_t path_len = strlen(path);
        char prefix[32];
        int prefix_len = snprintf(prefix, sizeof(prefix), "tenant:%d\n", tenant);
        key = malloc((size_t)prefix_len + path_len + 1 + (size_t)body_len + 1);
        if (key) {
            memcpy(key, prefix, (size_t)prefix_len);
            memcpy(key + prefix_len, path, path_len);
            key[prefix_len + path_len] = '\n';
            memcpy(key + prefix_len + path_len + 1, body, (size_t)body_len + 1);
        } else {
            cacheable = 0;
        }
    }

    Flight flight = {0};
    if (cacheable) {
        size_t cached_len = 0;
        char *cached = cache_lookup(&cache, key, &cached_len, &flight);
        if (cached) {
            // Replay the exact upstream response, adding an X-Cache header after the status line.
            char *eol = memchr(cached, '\n', cached_len);
            size_t first_line = eol ? (size_t)(eol - cached) + 1 : 0;
            write_all(client, cached, first_line);
            write_all(client, "X-Cache: HIT\r\n", 14);
            write_all(client, cached + first_line, cached_len - first_line);
            log_status = 200;
            log_cache = "HIT";

            free(cached); free(key); free(body);
            return;
        }
    }

    if (cacheable && !flight.key) {
        send_error(client, "503 Service Unavailable", "Cache wait failed");
        free(key);
        free(body);
        return;
    }

    // 4. Miss (or not cacheable): forward to upstream. We rebuild the headers so the
    //    upstream closes the connection when done, which tells us the response is complete.
    int up = connect_upstream(io_timeout_seconds > INT_MAX / 1000 ? INT_MAX : io_timeout_seconds * 1000);
    if (up < 0) {
        log_event("upstream_error", ",\"reason\":\"connect\"");
        send_error(client, "502 Bad Gateway", "Failed to reach the LLM server. Is it running?");
        flight_end(&cache, &flight); free(key); free(body); return;
    }
    const char *ctype = has_ctype ? cache_ctype : "application/json";
    char req_head[4096];
    int rh = snprintf(req_head, sizeof(req_head),
        "%s %s HTTP/1.1\r\nHost: %s:%s\r\nContent-Type: %s\r\nContent-Length: %ld\r\n%s%s%s%s%s%s%s%s%sConnection: close\r\n\r\n",
        method, path, upstream_host, upstream_port, ctype, body_len,
        has_auth ? "Authorization: " : "", has_auth ? request_auth : "", has_auth ? "\r\n" : "",
        has_key ? "x-api-key: " : "", has_key ? api_key : "", has_key ? "\r\n" : "",
        has_cookie ? "Cookie: " : "", has_cookie ? cookie : "", has_cookie ? "\r\n" : "");
    if (rh < 0 || (size_t)rh >= sizeof(req_head)) { close(up); send_error(client, "400 Bad Request", "Request headers too large"); flight_end(&cache, &flight); free(key); free(body); return; }
    if (write_all(up, req_head, (size_t)rh) < 0 || write_all(up, body, (size_t)body_len) < 0) {
        log_event("upstream_error", ",\"reason\":\"write\"");
        close(up); send_error(client, "502 Bad Gateway", "Upstream write failed");
        flight_end(&cache, &flight); free(key); free(body); return;
    }

    // 5. Stream the response to the client as it arrives (so streaming still feels live)
    //    while also recording it, so it can be cached once it's complete.
    char *record = NULL;
    size_t rec_len = 0, rec_cap = 0;
    int recording = cacheable, header_injected = 0, client_gone = 0;
    char chunk[HEADER_MAX + 1];
    size_t received = 0;
    ssize_t n;
    char *header_end = NULL;
    double header_deadline = monotonic_seconds() + io_timeout_seconds;
    while (received < HEADER_MAX) {
        n = read_before(up, chunk + received, HEADER_MAX - received, header_deadline);
        if (n <= 0) break;
        received += (size_t)n;
        chunk[received] = '\0';
        header_end = strstr(chunk, "\r\n\r\n");
        if (header_end) break;
    }
    int status = 0;
    int status_end = 0;
    const int lengths = header_end ? header_count(chunk, "Content-Length") : 0;
    const int encodings = header_end ? header_count(chunk, "Transfer-Encoding") : 0;
    char encoding[32];
    long framed_length = header_end ? response_length(chunk, lengths) : -1;
    int supported_encoding = !encodings || (encodings == 1 && chunk[7] == '1'
        && !strcmp(version, "HTTP/1.1") && get_header(chunk, "Transfer-Encoding", encoding, sizeof(encoding)) == 1
        && !strcasecmp(encoding, "chunked"));
    if (!header_end || !valid_headers(chunk, header_end) || sscanf(chunk, "HTTP/1.%*1[01] %3d%n", &status, &status_end) != 1 ||
        status_end != 12 || chunk[8] != ' ' || (chunk[12] != ' ' && chunk[12] != '\r') ||
        status < 200 || status > 599 || header_count(chunk, "X-Cache") ||
        lengths > 1 || framed_length == -2 || !supported_encoding || (lengths && encodings)) {
        close(up);
        log_event("upstream_error", ",\"reason\":\"headers\"");
        send_error(client, "502 Bad Gateway", "Invalid or incomplete upstream headers");
        flight_end(&cache, &flight);
        free(key);
        free(body);
        return;
    }
    char policy[128];
    if (!lengths || get_header(chunk, "Set-Cookie", policy, sizeof(policy)) ||
        get_header(chunk, "Cache-Control", policy, sizeof(policy)) ||
        get_header(chunk, "Vary", policy, sizeof(policy))) {
        cacheable = 0;
        recording = 0;
    }
    size_t headers_size = (size_t)(header_end - chunk) + 4;
    long remaining = !strcmp(method, "HEAD") || status == 204 || status == 304 ? 0 : framed_length;
    size_t first_body = received - headers_size;
    if (remaining >= 0 && first_body > (size_t)remaining) {
        close(up);
        send_error(client, "502 Bad Gateway", "Upstream response exceeds its declared body");
        flight_end(&cache, &flight); free(key); free(body);
        return;
    }
    if (remaining >= 0) remaining -= (long)first_body;
    n = (ssize_t)received;
    log_status = status;
    log_cache = cacheable ? "MISS" : "BYPASS";
    for (;;) {
        if (recording) {
            size_t needed = rec_len + (size_t)n;
            if (needed > RESPONSE_MAX) { recording = 0; free(record); record = NULL; }
            else {
                if (needed > rec_cap) {
                    rec_cap = needed * 2;
                    if (rec_cap > RESPONSE_MAX) rec_cap = RESPONSE_MAX;
                    char *grown = realloc(record, rec_cap + 1);
                    if (!grown) { recording = 0; free(record); record = NULL; }
                    else record = grown;
                }
                if (recording) { memcpy(record + rec_len, chunk, (size_t)n); rec_len = needed; }
            }
        }
        size_t offset = 0;
        if (!header_injected) {
            offset = (size_t)((char *)memchr(chunk, '\n', (size_t)n) - chunk) + 1;
            const char *marker = cacheable ? "X-Cache: MISS\r\n" : "X-Cache: BYPASS\r\n";
            header_injected = 1;
            if (write_all(client, chunk, offset) < 0 || write_all(client, marker, strlen(marker)) < 0) {
                client_gone = 1; break;
            }
        }
        if (write_all(client, chunk + offset, (size_t)n - offset) < 0) { client_gone = 1; break; }
        if (remaining == 0) { n = 0; break; }
        size_t count = remaining > 0 && remaining < HEADER_MAX ? (size_t)remaining : HEADER_MAX;
        n = read(up, chunk, count);
        if (n <= 0) break;
        if (remaining > 0) remaining -= n;
    }
    close(up);
    if (!header_injected) {   // upstream accepted the connection but sent nothing back
        send_error(client, "502 Bad Gateway", "Empty response from the LLM server");
        free(record); flight_end(&cache, &flight); free(key); free(body); return;
    }

    if (!client_gone && (n < 0 || remaining > 0)) log_event("upstream_error", ",\"reason\":\"truncated\"");
    // 6. Only cache complete, successful responses (a half-sent stream must never be cached).
    if (!client_gone && n == 0 && remaining <= 0 && recording && record && complete_response(record, rec_len)) {
        cache_put(&cache, key, record, rec_len);
    }
    free(record); flight_end(&cache, &flight); free(key); free(body);
}

// After an error response the client may still be uploading. Closing with unread
// input makes TCP send a reset that can destroy the response, so half-close and
// discard input until the peer finishes, within a time and byte bound.
static void linger_close(int fd) {
    shutdown(fd, SHUT_WR);
    double deadline = monotonic_seconds() + 1.0;
    size_t drained = 0;
    char bytes[16384];
    while (drained < 2 * (size_t)BODY_MAX) {
        ssize_t n = read_before(fd, bytes, sizeof(bytes), deadline);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) break;
        drained += (size_t)n;
    }
    close(fd);
}

static void *client_thread(void *arg) {
    (void)arg;
    for (;;) {
        pthread_mutex_lock(&pool.lock);
        while (!pool.queued && !pool.closing) pthread_cond_wait(&pool.ready, &pool.lock);
        if (!pool.queued) {   // closing, and everything already admitted is finished
            pthread_mutex_unlock(&pool.lock);
            return NULL;
        }
        int client = pool.sockets[pool.first];
        pool.first = (pool.first + 1) % queue_capacity;
        pool.queued--;
        pool.active++;
        pthread_mutex_unlock(&pool.lock);
        double start = monotonic_seconds();
        log_route = NULL;
        log_cache = "NONE";
        log_status = linger_needed = 0;
        handle_client(client);
        double elapsed = monotonic_seconds() - start;
        if (log_requests && log_route)
            log_event("request", ",\"route\":\"%s\",\"status\":%d,\"cache\":\"%s\",\"duration_ms\":%.3f",
                      log_route, log_status, log_cache, elapsed * 1000.0);
        if (linger_needed) linger_close(client); else close(client);
        work_us += (unsigned long long)(elapsed * 1000000.0);
        completed++;
        pthread_mutex_lock(&pool.lock);
        pool.active--;
        pthread_mutex_unlock(&pool.lock);
    }
}

// Rejections are drained by the accept loop using a fixed number of sockets.
// Every connection has a deadline and byte cap so slow clients cannot consume
// unbounded descriptors or prevent new accepts. A reset is still possible for a
// client that keeps sending after its socket is closed: at the deadline, at the
// byte cap, or when it is the oldest one and the pool needs its slot.
enum { MAX_REJECTS = 512, REJECT_MAX_BYTES = 65536 };
static const char reject_response[] = "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
typedef struct { int fd, eof; size_t sent, drained; double deadline; } Rejection;
static Rejection rejects[MAX_REJECTS];

static void reject_close(Rejection *r) {
    // Empty the receive buffer first: close() with unread input sends a reset.
    char bytes[4096];
    while (r->drained < REJECT_MAX_BYTES) {
        ssize_t n = recv(r->fd, bytes, sizeof(bytes), MSG_DONTWAIT);
        if (n <= 0) break;
        r->drained += (size_t)n;
    }
    close(r->fd);
    r->fd = -1;
    reject_active--;
}

static void reject_send(Rejection *r) {
    size_t total = sizeof(reject_response) - 1;
    ssize_t n = send(r->fd, reject_response + r->sent, total - r->sent, MSG_DONTWAIT);
    if (n > 0) {
        r->sent += (size_t)n;
        if (r->sent == total) shutdown(r->fd, SHUT_WR);
    } else if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
        r->eof = 1;
        r->sent = total;   // peer is gone; nothing left to deliver
    }
}

static void reject_enqueue(int client) {
    Rejection *slot = NULL;
    for (int i = 0; i < MAX_REJECTS; i++) {
        if (rejects[i].fd < 0) { slot = &rejects[i]; break; }
        if (!slot || rejects[i].deadline < slot->deadline) slot = &rejects[i];
    }
    if (slot->fd >= 0) {   // full: the oldest has had the longest chance to finish
        reject_close(slot);
        reject_evicted++;
    }
    *slot = (Rejection){.fd = client, .deadline = monotonic_seconds() + reject_linger_ms / 1000.0};
    unsigned long long count = ++reject_active;
    if (count > atomic_load(&reject_peak)) atomic_store(&reject_peak, count);
    reject_send(slot);
}

static void reject_advance(Rejection *r, short events, double now) {
    int close_it = now >= r->deadline || (events & (POLLERR | POLLNVAL));
    size_t total = sizeof(reject_response) - 1;
    if (!close_it && r->sent < total && (events & POLLOUT)) reject_send(r);
    if (!close_it && !r->eof && (events & (POLLIN | POLLHUP))) {
        char bytes[4096];
        ssize_t n = recv(r->fd, bytes, sizeof(bytes), MSG_DONTWAIT);
        if (n > 0) { r->drained += (size_t)n; if (r->drained >= REJECT_MAX_BYTES) close_it = 1; }
        else if (n == 0) r->eof = 1;
        else if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) close_it = 1;
    }
    if (close_it || (r->eof && r->sent == total)) reject_close(r);
}

// Wait up to timeout_ms for the listener or a rejected socket. Only live
// descriptors are passed to poll(), which fails if the count exceeds RLIMIT_NOFILE.
static int service_sockets(int server_fd, int timeout_ms, int *incoming) {
    struct pollfd polls[MAX_REJECTS + 1];
    Rejection *slots[MAX_REJECTS + 1];
    nfds_t count = 0;
    if (server_fd >= 0) polls[count++] = (struct pollfd){.fd = server_fd, .events = POLLIN};
    nfds_t first = count;
    for (int i = 0; i < MAX_REJECTS; i++) {
        if (rejects[i].fd < 0) continue;
        slots[count] = &rejects[i];
        polls[count++] = (struct pollfd){.fd = rejects[i].fd,
            .events = (rejects[i].eof ? 0 : POLLIN) | (rejects[i].sent < sizeof(reject_response) - 1 ? POLLOUT : 0)};
    }
    int ready = poll(polls, count, timeout_ms);
    if (ready < 0) return errno == EINTR ? 0 : -1;
    double now = monotonic_seconds();
    for (nfds_t i = first; i < count; i++) reject_advance(slots[i], polls[i].revents, now);
    *incoming = first && (polls[0].revents & POLLIN);
    return 0;
}

static int bounded_setting(const char *name, int fallback, int maximum) {
    const char *value = getenv(name);
    if (!value) return fallback;
    char *end;
    errno = 0;
    long number = strtol(value, &end, 10);
    if (!errno && end != value && !*end && number > 0 && number <= maximum) return (int)number;
    fprintf(stderr, "invalid setting: %s\n", name);
    exit(2);
}

static void load_config(void) {
    const char *v;
    worker_count = bounded_setting("PROXY_WORKERS", worker_count, MAX_WORKERS);
    queue_capacity = bounded_setting("PROXY_QUEUE", queue_capacity, MAX_QUEUE);
    proxy_port = bounded_setting("PROXY_PORT", proxy_port, 65535);
    if ((v = getenv("CACHE_CAPACITY")) && atoi(v) > 0) cache_capacity = atoi(v);
    io_timeout_seconds = bounded_setting("IO_TIMEOUT_SECONDS", io_timeout_seconds, 3600);
    // UPSTREAM can be "host:port", e.g. "127.0.0.1:11434" or "host.docker.internal:11434"
    if ((v = getenv("CACHE_TTL_SECONDS")) && atoi(v) > 0) cache_ttl = atoi(v);
    if ((v = getenv("CACHE_MAX_BYTES")) && *v) {
        char *end;
        errno = 0;
        unsigned long long bytes = strtoull(v, &end, 10);
        if (!errno && !*end && v[0] >= '0' && v[0] <= '9' && bytes <= SIZE_MAX) cache_byte_limit = (size_t)bytes;
    }
    shutdown_timeout_seconds = bounded_setting("SHUTDOWN_TIMEOUT_SECONDS", shutdown_timeout_seconds, 3600);
    reject_linger_ms = bounded_setting("REJECT_LINGER_MS", reject_linger_ms, 10000);
    log_requests = (v = getenv("LOG_REQUESTS")) && !strcmp(v, "1");
    trusted_local_cache = (v = getenv("CACHE_TRUSTED_LOCAL")) && !strcmp(v, "1");
    if ((v = getenv("PROXY_TENANT_KEYS")) && *v) {
        const char *start = v;
        while (*start) {
            const char *end = strchr(start, ',');
            size_t len = end ? (size_t)(end - start) : strlen(start);
            if (tenant_count == 32 || len != 64 || strspn(start, "0123456789abcdefABCDEF") < 64) {
                fprintf(stderr, "invalid tenant key configuration\n"); exit(2);
            }
            memcpy(tenant_keys[tenant_count], start, 64);
            for (int i = 0; i < tenant_count; i++) {
                if (!memcmp(tenant_keys[i], tenant_keys[tenant_count], 64)) {
                    fprintf(stderr, "duplicate tenant key configuration\n"); exit(2);
                }
            }
            tenant_count++;
            if (!end) break;
            start = end + 1;
            if (!*start) { fprintf(stderr, "invalid tenant key configuration\n"); exit(2); }
        }
    }
    if ((v = getenv("PROXY_BIND"))) proxy_bind = v;
    if ((v = getenv("UPSTREAM"))) {
        const char *colon = strrchr(v, ':');
        if (colon) {
            size_t hl = (size_t)(colon - v);
            if (hl >= sizeof(upstream_host)) hl = sizeof(upstream_host) - 1;
            memcpy(upstream_host, v, hl); upstream_host[hl] = '\0';
            snprintf(upstream_port, sizeof(upstream_port), "%s", colon + 1);
        } else {
            snprintf(upstream_host, sizeof(upstream_host), "%s", v);
        }
    }
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);           // don't crash if a client disconnects early
    setvbuf(stdout, NULL, _IOLBF, 0);   // log lines show up immediately (useful in Docker)
    load_config();
    memset(&cache, 0, sizeof(cache));
    cache.capacity = cache_capacity;
    pthread_mutex_init(&cache.lock, NULL);
    pthread_cond_init(&cache.changed, NULL);

    int server_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (server_fd < 0) { perror("socket"); return 1; }
    int opt = 1;
    setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    if (inet_pton(AF_INET, proxy_bind, &addr.sin_addr) != 1) {
        fprintf(stderr, "Invalid PROXY_BIND IPv4 address\n");
        close(server_fd);
        return 1;
    }
    addr.sin_port = htons((uint16_t)proxy_port);
    if (bind(server_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) { perror("bind"); return 1; }
    if (listen(server_fd, 128) < 0) { perror("listen"); return 1; }

    printf("LLM caching proxy on :%d -> upstream %s:%s (cache capacity %d)\n",
           proxy_port, upstream_host, upstream_port, cache_capacity);

    sigset_t stop_signals;
    sigemptyset(&stop_signals);
    sigaddset(&stop_signals, SIGINT);
    sigaddset(&stop_signals, SIGTERM);
    struct sigaction stop_action = {.sa_handler = request_stop};
    sigemptyset(&stop_action.sa_mask);
    sigaction(SIGINT, &stop_action, NULL);
    sigaction(SIGTERM, &stop_action, NULL);
    pthread_sigmask(SIG_BLOCK, &stop_signals, NULL);
    pthread_t workers[MAX_WORKERS];
    int started = 0;
    while (started < worker_count && !pthread_create(&workers[started], NULL, client_thread, NULL))
        started++;
    pthread_sigmask(SIG_UNBLOCK, &stop_signals, NULL);
    if (started != worker_count) stop_requested = 1;

    for (int i = 0; i < MAX_REJECTS; i++) rejects[i].fd = -1;
    struct sigaction expire_action = {.sa_handler = shutdown_expired};
    sigemptyset(&expire_action.sa_mask);
    sigaction(SIGALRM, &expire_action, NULL);
    log_event("startup", ",\"version\":\"%s\",\"port\":%d,\"workers\":%d,\"queue\":%d,\"tenants\":%d",
              PROXY_VERSION, proxy_port, worker_count, queue_capacity, tenant_count);

    int exit_code = started != worker_count;
    double last_overload_log = 0, last_accept_log = 0;
    while (!stop_requested) {
        int incoming = 0;
        if (service_sockets(server_fd, atomic_load(&reject_active) ? 10 : 200, &incoming) < 0) {
            log_event("poll_error", ",\"errno\":%d", errno);
            exit_code = 1;
            break;
        }
        if (stop_requested || !incoming) continue;
        int client = accept(server_fd, NULL, NULL);
        if (client < 0) {
            int cause = errno;
            if (cause == EINTR || cause == EAGAIN || cause == ECONNABORTED || cause == EPROTO) continue;
            if (cause != EMFILE && cause != ENFILE && cause != ENOBUFS && cause != ENOMEM) {
                log_event("accept_error", ",\"errno\":%d,\"fatal\":true", cause);
                exit_code = 1;
                break;
            }
            // Resource exhaustion is temporary: log, back off and keep serving.
            if (monotonic_seconds() - last_accept_log >= 1.0) {
                last_accept_log = monotonic_seconds();
                log_event("accept_error", ",\"errno\":%d,\"fatal\":false", cause);
            }
            struct timespec pause = {.tv_nsec = 20 * 1000000};
            nanosleep(&pause, NULL);
            continue;
        }
        accepted++;
        set_io_timeout(client);
        pthread_mutex_lock(&pool.lock);
        if (pool.queued == queue_capacity) {
            pthread_mutex_unlock(&pool.lock);
            overloaded++;
            if (monotonic_seconds() - last_overload_log >= 1.0) {
                last_overload_log = monotonic_seconds();
                log_event("overload", ",\"rejected_total\":%llu", atomic_load(&overloaded));
            }
            reject_enqueue(client);
            continue;
        }
        pool.sockets[(pool.first + pool.queued) % queue_capacity] = client;
        pool.queued++;
        if (pool.queued > pool.peak_queued) pool.peak_queued = pool.queued;
        pthread_cond_signal(&pool.ready);
        pthread_mutex_unlock(&pool.lock);
    }

    // Graceful drain: stop listening, finish admitted requests and pending
    // rejections, and exit nonzero if that exceeds the deadline.
    log_event("shutdown_begin", ",\"timeout_seconds\":%d", shutdown_timeout_seconds);
    alarm((unsigned)shutdown_timeout_seconds);
    close(server_fd);
    pthread_mutex_lock(&pool.lock);
    pool.closing = 1;
    pthread_cond_broadcast(&pool.ready);
    pthread_mutex_unlock(&pool.lock);
    while (atomic_load(&reject_active)) {
        int ignored = 0;
        if (service_sockets(-1, 10, &ignored) < 0) break;
    }
    for (int i = 0; i < started; i++) pthread_join(workers[i], NULL);
    alarm(0);
    while (cache.tail) cache_remove(&cache, cache.tail);
    log_event("shutdown_complete", ",\"completed\":%llu", atomic_load(&completed));
    return exit_code;
}
