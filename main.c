// LLM Caching Proxy: a drop-in cache in front of Ollama, any OpenAI-compatible server, or the
// Claude API. Point your app at this proxy instead of the LLM server. Repeated requests are
// answered from memory; everything else is passed through untouched.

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
#include <netdb.h>
#include <arpa/inet.h>
#include <signal.h>
#include <errno.h>
#include <poll.h>
#include <fcntl.h>
#include <limits.h>
#include <stdatomic.h>
#include <sys/time.h>
#include <time.h>
#include <openssl/ssl.h>
#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/x509v3.h>

#define HEADER_MAX     16384             // max size of request headers
#define BODY_MAX       (8 * 1024 * 1024) // max request body (8 MB)
#define RESPONSE_MAX   (32 * 1024 * 1024)// max upstream response we will cache (32 MB)
#define BUCKETS        4096              // hash table size for O(1) cache lookups
#define FLIGHT_BUCKETS 256               // hash table size for the requests currently in flight
#define MAX_FOLLOWS    2                 // a request waits behind at most this many other requests
#define WAIT_SLICE_MS  250               // how often a waiting request checks its own client

// ---------------- config (set with environment variables) ----------------
enum { MAX_WORKERS = 128, MAX_QUEUE = 1024 };
static int worker_count = 32, queue_capacity = 64, reject_linger_ms = 2000, shutdown_timeout_seconds = 25;
static _Atomic unsigned long long accepted_count, completed_count, overloaded_count;
static volatile sig_atomic_t stop_requested;
static _Atomic unsigned long long reject_active, reject_peak, reject_evicted;
static struct {
    pthread_mutex_t lock; pthread_cond_t ready;
    int sockets[MAX_QUEUE]; int first, queued, active, peak_queued, closing;
} pool = {.lock = PTHREAD_MUTEX_INITIALIZER, .ready = PTHREAD_COND_INITIALIZER};
static void request_stop(int sig) { (void)sig; stop_requested = 1; }
static void shutdown_expired(int sig) { (void)sig; _exit(1); }
static _Thread_local int linger_needed;
static _Thread_local int log_status, log_probe;
static _Thread_local const char *log_cache;
static int log_requests;
static int io_timeout_seconds = 120;
static int cache_ttl_seconds = 300;
static size_t cache_byte_limit = 64 * 1024 * 1024;
static double deadline_now(void);
static char tenant_keys[32][65];
static int tenant_count;
static int strict_trust;
static int configured_trusted_local = -1;
static int  proxy_port = 8080;
static char bind_addr[64] = "127.0.0.1"; // this computer only, unless PROXY_BIND says otherwise
static char upstream_host[256] = "127.0.0.1";
static char upstream_port[16]  = "11434";
static int  cache_capacity = 100;
static int  upstream_tls = 0;            // 1 when UPSTREAM starts with https://
static SSL_CTX *tls_ctx = NULL;          // shared by all threads (OpenSSL allows this)
static int  coalesce = 1;                // COALESCE=0 turns merging of identical in-flight requests off
static long coalesce_timeout_ms = 120000;// longest a request waits behind one identical request

// ---------------- LRU cache: doubly linked list + hash index ----------------
// The list keeps recency order (head = newest). The hash table finds a key in O(1).
typedef struct CacheNode {
    char *key;              // path + credential hash + body: same request = same key
    char *response;         // the full raw HTTP response from upstream
    size_t response_len;
    size_t bytes;
    double expires;
    uint64_t hash;
    struct CacheNode *prev, *next;   // LRU list
    struct CacheNode *bucket_next;   // hash chain
} CacheNode;

typedef struct {
    int capacity, size;
    size_t bytes;
    CacheNode *head, *tail;
    CacheNode *buckets[BUCKETS];
    pthread_mutex_t lock;
    long hits, misses;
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
    list_unlink(c, n); bucket_remove(c, n); c->size--; c->bytes -= n->bytes;
    free(n->key); free(n->response); free(n);
}

// Returns a malloc'd copy of the cached response (caller frees), or NULL on a miss.
// A hit is counted here. A miss is counted by the caller (cache_count_miss) at the moment the
// request is really sent upstream, so "misses" is the number of cacheable upstream calls.
static char *cache_get(LRUCache *c, const char *key, size_t *len_out) {
    uint64_t h = fnv1a(key);
    pthread_mutex_lock(&c->lock);
    CacheNode *n = bucket_find(c, key, h);
    if (n && n->expires <= deadline_now()) { cache_remove(c, n); n = NULL; }
    char *copy = NULL;
    if (n) {
        list_unlink(c, n);            // move to front = most recently used
        list_push_front(c, n);
        copy = malloc(n->response_len);
        if (copy) { memcpy(copy, n->response, n->response_len); *len_out = n->response_len; c->hits++; }
    }
    pthread_mutex_unlock(&c->lock);
    return copy;
}

static void cache_count_miss(LRUCache *c) {
    pthread_mutex_lock(&c->lock);
    c->misses++;
    pthread_mutex_unlock(&c->lock);
}

static void cache_put(LRUCache *c, const char *key, const char *resp, size_t len) {
    size_t key_bytes = strlen(key) + 1;
    if (len > SIZE_MAX - sizeof(CacheNode) - key_bytes) return;
    size_t bytes = sizeof(CacheNode) + key_bytes + len;
    if (bytes > cache_byte_limit) return;
    uint64_t h = fnv1a(key);
    pthread_mutex_lock(&c->lock);
    CacheNode *n = bucket_find(c, key, h);
    if (n && n->expires <= deadline_now()) { cache_remove(c, n); n = NULL; }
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
    n->expires = deadline_now() + cache_ttl_seconds;
    n->hash = h;
    n->bucket_next = c->buckets[h % BUCKETS];
    c->buckets[h % BUCKETS] = n;
    list_push_front(c, n);
    c->size++;

    c->bytes += bytes;
    while (c->size > c->capacity || c->bytes > cache_byte_limit) cache_remove(c, c->tail);
    pthread_mutex_unlock(&c->lock);
}

// ---------------- small helpers ----------------
static int write_all(int fd, const char *buf, size_t len) {
    while (len > 0) {
        ssize_t n = write(fd, buf, len);
        if (n <= 0) return -1;
        buf += n; len -= (size_t)n;
    }
    return 0;
}

static void send_error(int fd, const char *status, const char *msg) {
    log_status = atoi(status);
    if (!strncmp(status, "413", 3)) linger_needed = 1;
    char out[512];
    int body_len = snprintf(NULL, 0, "{\"error\": \"%s\"}", msg);
    snprintf(out, sizeof(out),
        "HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n{\"error\": \"%s\"}",
        status, body_len, msg);
    write_all(fd, out, strlen(out));
}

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
            while (*v == ' ') v++;
            size_t i = 0;
            while (v[i] && v[i] != '\r' && i < dest_size - 1) { dest[i] = v[i]; i++; }
            int truncated = v[i] != '\r' && v[i] != '\0';
            dest[i] = '\0';
            return truncated ? 2 : 1;
        }
        line = strstr(line, "\r\n");
    }
    return 0;
}

static int header_count(const char *headers, const char *name) {
    const char *line = strstr(headers, "\r\n"); int count = 0; size_t n = strlen(name);
    while (line && line[2] != '\r') {
        line += 2;
        if (!strncasecmp(line, name, n) && line[n] == ':') count++;
        line = strstr(line, "\r\n");
    }
    return count;
}

// Does the request path equal `want`, ignoring a query string? (SDKs may add "?beta=true".)
static int path_is(const char *path, const char *want) {
    size_t n = strlen(want);
    return strncmp(path, want, n) == 0 && (path[n] == '\0' || path[n] == '?');
}

static int has_unknown_request_header(const char *headers) {
    static const char *allowed[] = {"Host", "Content-Length", "Content-Type", "X-Proxy-Tenant-Key",
        "Connection", "User-Agent", "Accept", "Accept-Encoding", "Authorization", "x-api-key",
        "anthropic-version", "anthropic-beta"};
    const char *line = strstr(headers, "\r\n");
    while (line && line[2] != '\r') {
        line += 2;
        const char *end = strstr(line, "\r\n");
        const char *colon = memchr(line, ':', (size_t)(end - line));
        size_t len = (size_t)(colon - line);
        // The Anthropic and OpenAI SDKs send X-Stainless-* (client language and version, retry count).
        // It describes the client, not the request, and is not forwarded upstream.
        int known = len > 12 && strncasecmp(line, "x-stainless-", 12) == 0;
        for (size_t i = 0; i < sizeof(allowed) / sizeof(allowed[0]) && !known; i++) {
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

// Log only fixed route names, never an arbitrary path or query.
static const char *safe_log_route(const char *path) {
    static const char *routes[] = {"/api/generate", "/api/chat", "/v1/chat/completions", "/v1/completions", "/v1/messages"};
    for (size_t i = 0; i < sizeof(routes) / sizeof(routes[0]); i++)
        if (path_is(path, routes[i])) return routes[i];
    return "other";
}

// Only generation requests are worth caching. Everything else (model lists, pulls...) passes through.
static int is_cacheable(const char *method, const char *path) {
    if (strcmp(method, "POST") != 0) return 0;
    return path_is(path, "/api/generate") || path_is(path, "/api/chat") ||
           path_is(path, "/v1/chat/completions") || path_is(path, "/v1/completions") ||
           path_is(path, "/v1/messages");                     // Claude API
}

// SHA-256 of the caller's credentials, as hex. It goes into the cache key so an answer paid for
// by one API key is never served to another, without the key itself being stored in the cache.
static void credential_hash(const char *api_key, const char *auth, char out[65]) {
    unsigned char md[EVP_MAX_MD_SIZE];
    unsigned int md_len = 0;
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    out[0] = '\0';
    if (!ctx) return;
    if (EVP_DigestInit_ex(ctx, EVP_sha256(), NULL) == 1 &&
        EVP_DigestUpdate(ctx, api_key, strlen(api_key) + 1) == 1 &&   // +1: keep the two fields apart
        EVP_DigestUpdate(ctx, auth, strlen(auth)) == 1 &&
        EVP_DigestFinal_ex(ctx, md, &md_len) == 1) {
        for (unsigned int i = 0; i < md_len && i < 32; i++) sprintf(out + 2 * i, "%02x", md[i]);
    }
    EVP_MD_CTX_free(ctx);
}

// Does the last non-empty NDJSON line say "done": true? (Ollama's end-of-stream marker.)
static int ndjson_done(const char *body, size_t len) {
    while (len > 0 && (body[len - 1] == '\n' || body[len - 1] == '\r' || body[len - 1] == ' ')) len--;
    if (len == 0) return 0;
    size_t start = len;
    while (start > 0 && body[start - 1] != '\n') start--;
    const char *line = body + start;
    size_t line_len = len - start;
    for (size_t i = 0; i + 6 <= line_len; i++) {
        if (memcmp(line + i, "\"done\"", 6) != 0) continue;
        size_t j = i + 6;
        while (j < line_len && (line[j] == ' ' || line[j] == ':')) j++;
        return j + 4 <= line_len && memcmp(line + j, "true", 4) == 0;
    }
    return 0;
}

static int contains(const char *hay, size_t len, const char *needle) {
    size_t n = strlen(needle);
    for (size_t i = 0; i + n <= len; i++) if (memcmp(hay + i, needle, n) == 0) return 1;
    return 0;
}

// Decodes a chunked body into `out` (caller frees). Returns 1 only if the final 0-size chunk was
// reached, i.e. the upstream really finished sending. Returns 0 for a cut-off or malformed body.
static int dechunk(const char *p, size_t len, char **out, size_t *out_len) {
    char *buf = malloc(len + 1);
    if (!buf) return 0;
    size_t pos = 0, w = 0;
    for (;;) {
        size_t line_end = pos;
        while (line_end + 1 < len && !(p[line_end] == '\r' && p[line_end + 1] == '\n')) line_end++;
        if (line_end + 1 >= len) break;                       // size line never finished
        char *endp;
        unsigned long size = strtoul(p + pos, &endp, 16);
        if (endp == p + pos) break;                           // not a hex size
        pos = line_end + 2;
        if (size == 0) { *out = buf; *out_len = w; return 1; } // final chunk: body is complete
        if (pos + size + 2 > len) break;                      // chunk data was cut off
        memcpy(buf + w, p + pos, size);
        w += size;
        pos += size + 2;                                      // skip data and its CRLF
    }
    free(buf);
    return 0;
}

// Only a response we can prove is finished may be cached. A 200 status line alone is not enough:
// the upstream can send headers and then drop the connection halfway through the body.
// `clean_close` says whether the upstream closed the connection normally; it only matters when
// the response has no framing of its own.
static int response_complete(const char *resp, size_t len, int clean_close) {
    const char *hdr_end = NULL;
    for (size_t i = 0; i + 4 <= len; i++)
        if (memcmp(resp + i, "\r\n\r\n", 4) == 0) { hdr_end = resp + i; break; }
    if (!hdr_end) return 0;
    size_t head_len = (size_t)(hdr_end - resp) + 4;
    char head[HEADER_MAX];
    if (head_len >= sizeof(head)) return 0;
    memcpy(head, resp, head_len);
    head[head_len] = '\0';
    const char *body = resp + head_len;
    size_t body_len = len - head_len;

    char ctype[128] = "", te[64] = "", cl[32] = "";
    get_header(head, "Content-Type", ctype, sizeof(ctype));
    int is_ndjson = strstr(ctype, "ndjson") != NULL;
    int is_sse = strstr(ctype, "event-stream") != NULL;

    char *decoded = NULL;
    size_t decoded_len = 0;
    int ok;
    if (get_header(head, "Transfer-Encoding", te, sizeof(te)) && strstr(te, "chunked")) {
        if (!dechunk(body, body_len, &decoded, &decoded_len)) return 0;  // final chunk missing
        body = decoded; body_len = decoded_len;
        ok = 1;
    } else if (get_header(head, "Content-Length", cl, sizeof(cl))) {
        char *endp;
        unsigned long want = strtoul(cl, &endp, 10);
        ok = endp != cl && body_len == want;                  // every promised byte arrived
    } else {
        // No framing, the body just ends when the connection closes. A cut-off stream is caught by
        // the marker checks below; for plain JSON, at least require the document to be closed.
        ok = clean_close && body_len > 0;
        if (ok && !is_ndjson && !is_sse && strstr(ctype, "json")) {
            size_t e = body_len;
            while (e > 0 && (body[e - 1] == '\n' || body[e - 1] == '\r' || body[e - 1] == ' ')) e--;
            ok = e > 0 && (body[e - 1] == '}' || body[e - 1] == ']');
        }
    }
    // A stream also has to reach its own end marker, not just a closed socket.
    if (ok && is_ndjson) ok = ndjson_done(body, body_len);
    // OpenAI-style streams end with "data: [DONE]", Claude streams with a message_stop event.
    if (ok && is_sse) ok = contains(body, body_len, "data: [DONE]") ||
                           contains(body, body_len, "\nevent: message_stop");
    free(decoded);
    return ok;
}

// Wait for I/O using an absolute monotonic deadline.
static double deadline_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return ts.tv_sec + ts.tv_nsec / 1000000000.0;
}
static int wait_io(int fd, short events, double deadline) {
    for (;;) {
        double left = deadline - deadline_now();
        if (left <= 0) { errno = ETIMEDOUT; return -1; }
        int ms = left > INT_MAX / 1000.0 ? INT_MAX : (int)(left * 1000.0) + 1;
        struct pollfd p = {.fd = fd, .events = events};
        int rc = poll(&p, 1, ms);
        if (rc > 0) return 0;
        if (rc == 0) { errno = ETIMEDOUT; return -1; }
        if (errno != EINTR) return -1;
    }
}
static ssize_t read_before(int fd, char *bytes, size_t count, double deadline) {
    for (;;) {
        if (wait_io(fd, POLLIN, deadline) < 0) return -1;
        ssize_t n = recv(fd, bytes, count, MSG_DONTWAIT);
        if (n >= 0) return n;
        if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) return -1;
    }
}
// ---------------- upstream connection (plain TCP, or TLS for https:// upstreams) ----------------
typedef struct { int fd; SSL *ssl; } Conn;

static int connect_tcp(void) {
    struct addrinfo hints = {0}, *res, *rp;
    hints.ai_family = AF_UNSPEC; hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(upstream_host, upstream_port, &hints, &res) != 0) return -1;
    int sock = -1;
    double deadline = deadline_now() + io_timeout_seconds;
    for (rp = res; rp; rp = rp->ai_next) {
        sock = socket(rp->ai_family, rp->ai_socktype, rp->ai_protocol);
        if (sock < 0) continue;
        int flags = fcntl(sock, F_GETFL, 0);
        if (flags < 0 || fcntl(sock, F_SETFL, flags | O_NONBLOCK) < 0) { close(sock); sock = -1; continue; }
        int rc = connect(sock, rp->ai_addr, rp->ai_addrlen);
        if (rc == 0) break;
        if (errno == EINPROGRESS && wait_io(sock, POLLOUT, deadline) == 0) {
            int err = 0; socklen_t len = sizeof(err);
            if (getsockopt(sock, SOL_SOCKET, SO_ERROR, &err, &len) == 0 && err == 0) break;
        }
        close(sock); sock = -1;
    }
    freeaddrinfo(res); return sock;
}

static void conn_close(Conn *c) {
    if (c->ssl) { SSL_shutdown(c->ssl); SSL_free(c->ssl); c->ssl = NULL; }
    if (c->fd >= 0) { close(c->fd); c->fd = -1; }
    ERR_clear_error();                 // don't leave this thread's error queue dirty
}

// Returns 0 on success. For TLS the handshake only succeeds if the certificate chains to a
// trusted CA and was issued for upstream_host.
static int conn_open(Conn *c) {
    c->ssl = NULL;
    c->fd = connect_tcp();
    if (c->fd < 0) return -1;
    if (!upstream_tls) return 0;

    c->ssl = SSL_new(tls_ctx);
    if (!c->ssl) { conn_close(c); return -1; }
    // Check the name on the certificate. An IP address is matched against IP entries and gets no
    // SNI (SNI is for hostnames only).
    X509_VERIFY_PARAM *vp = SSL_get0_param(c->ssl);
    int name_ok = X509_VERIFY_PARAM_set1_ip_asc(vp, upstream_host) == 1 ||
                  (SSL_set1_host(c->ssl, upstream_host) == 1 &&
                   SSL_set_tlsext_host_name(c->ssl, upstream_host) == 1);
    ERR_clear_error();                 // SSL_get_error needs an empty error queue before I/O
    int connected = 0;
    double deadline = deadline_now() + io_timeout_seconds;
    if (name_ok && SSL_set_fd(c->ssl, c->fd) == 1) {
        for (;;) {
            int rc = SSL_connect(c->ssl);
            if (rc == 1) { connected = 1; break; }
            int err = SSL_get_error(c->ssl, rc);
            if ((err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) ||
                wait_io(c->fd, err == SSL_ERROR_WANT_READ ? POLLIN : POLLOUT, deadline) < 0) break;
        }
    }
    if (!connected) {
        long v = SSL_get_verify_result(c->ssl);
        fprintf(stderr, "TLS connection to %s:%s failed: %s\n", upstream_host, upstream_port,
                v != X509_V_OK ? X509_verify_cert_error_string(v) : "handshake error");
        conn_close(c);
        return -1;
    }
    return 0;
}

static int conn_write_all(Conn *c, const char *buf, size_t len) {
    double deadline = deadline_now() + io_timeout_seconds;
    while (len > 0) {
        if (!c->ssl) {
            ssize_t n = write(c->fd, buf, len);
            if (n > 0) { buf += n; len -= (size_t)n; continue; }
            if (n < 0 && errno == EINTR) continue;
            if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) && wait_io(c->fd, POLLOUT, deadline) == 0) continue;
            return -1;
        }
        int n = SSL_write(c->ssl, buf, len > 16384 ? 16384 : (int)len);
        if (n > 0) { buf += n; len -= (size_t)n; continue; }
        int err = SSL_get_error(c->ssl, n);
        if ((err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) ||
            wait_io(c->fd, err == SSL_ERROR_WANT_READ ? POLLIN : POLLOUT, deadline) < 0) return -1;
    }
    return 0;
}
static ssize_t conn_read(Conn *c, char *buf, size_t len) {
    double deadline = deadline_now() + io_timeout_seconds;
    for (;;) {
        if (!c->ssl) {
            ssize_t n = read(c->fd, buf, len);
            if (n >= 0) return n;
            if (errno == EINTR) continue;
            if ((errno == EAGAIN || errno == EWOULDBLOCK) && wait_io(c->fd, POLLIN, deadline) == 0) continue;
            return -1;
        }
        int n = SSL_read(c->ssl, buf, (int)len);
        if (n > 0) return n;
        int err = SSL_get_error(c->ssl, n);
        if (err == SSL_ERROR_ZERO_RETURN) return 0;
        if ((err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) ||
            wait_io(c->fd, err == SSL_ERROR_WANT_READ ? POLLIN : POLLOUT, deadline) < 0) return -1;
    }
}

// ---------------- identical requests in flight ("single flight") ----------------
// Without this, N identical requests that arrive while the first is still waiting on the model
// all miss the cache and all go upstream (and are all billed). With it, the first one becomes
// the leader and makes the upstream call; the others wait as followers and are answered from
// the leader's recorded response. A follower's reply is byte for byte a cache hit ("X-Cache: HIT").
//
// One Flight exists per key that is being fetched right now. Rules:
//  - refs counts the leader plus every follower still looking at the Flight. It is freed when
//    refs reaches 0, so a follower can keep reading `response` after the leader has gone.
//  - `done` and `response` are written once, by the leader, under flights.lock. After that the
//    response is never changed, so followers send it to their clients without holding the lock.
//  - The leader calls flight_finish exactly once, whatever happened (see "done:" in
//    handle_client). response == NULL means "no cacheable answer": the followers wake up and
//    start over, so one of them becomes the next leader and the rest wait for that one. A failing
//    upstream is therefore hit by one request at a time, not by all N. After MAX_FOLLOWS waits a
//    request stops waiting and goes upstream by itself, which bounds how long it can be delayed.
//  - A follower waits at most coalesce_timeout_ms for one leader. On a timeout it takes the stuck
//    Flight out of the table (the leader still finishes it normally) and starts over.
//  - Lock order: flights.lock, then cache.lock (flight_join looks in the cache while holding
//    flights.lock). cache.lock is never held while taking flights.lock, and neither lock is held
//    during network I/O.
typedef struct Flight {
    char *key;
    uint64_t hash;
    int refs;               // leader + followers holding this Flight
    int done;               // the leader has finished, successfully or not
    int in_table;           // still findable by new requests
    char *response;         // the complete upstream response, or NULL if there is nothing to share
    size_t response_len;
    pthread_cond_t cond;    // followers sleep here until `done`
    struct Flight *next;    // hash chain
} Flight;

static struct {
    pthread_mutex_t lock;
    Flight *buckets[FLIGHT_BUCKETS];
    int live;               // Flights that exist right now (0 when the proxy is idle)
    int waiting;            // followers asleep right now
    long coalesced;         // requests answered from another request's upstream call
    pthread_condattr_t cond_attr;   // makes the timed waits use the monotonic clock
} flights;

enum { FLIGHT_LEAD, FLIGHT_SERVED, FLIGHT_GONE, FLIGHT_SOLO };

static long long now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

// Caller holds flights.lock.
static void flight_unlink(Flight *f) {
    if (!f->in_table) return;
    Flight **pp = &flights.buckets[f->hash % FLIGHT_BUCKETS];
    while (*pp && *pp != f) pp = &(*pp)->next;
    if (*pp) *pp = f->next;
    f->in_table = 0;
}

// Caller holds flights.lock. Drops one reference and frees the Flight with the last one.
static void flight_unref(Flight *f) {
    if (--f->refs > 0) return;
    flight_unlink(f);
    pthread_cond_destroy(&f->cond);
    free(f->key); free(f->response); free(f);
    flights.live--;
}

// The leader is finished. `response` (may be NULL) now belongs to the Flight.
static void flight_finish(Flight *f, char *response, size_t len) {
    pthread_mutex_lock(&flights.lock);
    f->response = response;
    f->response_len = len;
    f->done = 1;
    flight_unlink(f);                  // new requests find the answer in the cache instead
    pthread_cond_broadcast(&f->cond);
    flight_unref(f);
    pthread_mutex_unlock(&flights.lock);
}

// Is anyone waiting for this leader's response?
static int flight_has_followers(Flight *f) {
    pthread_mutex_lock(&flights.lock);
    int n = f->refs - 1;
    pthread_mutex_unlock(&flights.lock);
    return n > 0;
}

// Has the client's socket failed (reset or fully closed)? A client that only closed its sending
// side still counts as present: it may be waiting to read the answer.
static int client_gone(int fd) {
    struct pollfd p = { .fd = fd, .events = 0, .revents = 0 };
    return poll(&p, 1, 0) > 0 && (p.revents & (POLLERR | POLLHUP | POLLNVAL));
}

static void send_cached(int client, const char *resp, size_t len);

// Called for a cacheable request that missed the cache. Returns
//   FLIGHT_SERVED  the client has been answered: nothing left to do
//   FLIGHT_GONE    the client went away while it was waiting: nothing left to do
//   FLIGHT_LEAD    *lead is a new Flight; the caller makes the upstream call and must call
//                  flight_finish(*lead, ...) exactly once
//   FLIGHT_SOLO    make the upstream call without telling anyone (no Flight)
static int flight_join(int client, const char *key, Flight **lead) {
    uint64_t h = fnv1a(key);
    for (int follows = 0; ; follows++) {
        pthread_mutex_lock(&flights.lock);
        // Look in the cache again, this time under flights.lock. A leader stores its answer in
        // the cache before it removes its Flight, so from here either the answer is in the
        // cache or the Flight is still in the table. There is no moment where both are missing.
        size_t len = 0;
        char *cached = cache_get(&cache, key, &len);
        if (cached) {
            pthread_mutex_unlock(&flights.lock);
            send_cached(client, cached, len);
            free(cached);
            return FLIGHT_SERVED;
        }
        Flight *f = flights.buckets[h % FLIGHT_BUCKETS];
        while (f && !(f->hash == h && strcmp(f->key, key) == 0)) f = f->next;

        if (!f) {                          // nobody is fetching this: become the leader
            f = calloc(1, sizeof(Flight));
            if (f && !(f->key = strdup(key))) { free(f); f = NULL; }
            if (f && pthread_cond_init(&f->cond, &flights.cond_attr) != 0) { free(f->key); free(f); f = NULL; }
            if (f) {
                f->hash = h;
                f->refs = 1;
                f->in_table = 1;
                f->next = flights.buckets[h % FLIGHT_BUCKETS];
                flights.buckets[h % FLIGHT_BUCKETS] = f;
                flights.live++;
            }
            pthread_mutex_unlock(&flights.lock);
            *lead = f;
            return f ? FLIGHT_LEAD : FLIGHT_SOLO;
        }
        if (follows >= MAX_FOLLOWS) {      // waited behind enough leaders already
            pthread_mutex_unlock(&flights.lock);
            return FLIGHT_SOLO;
        }

        // Follow: sleep until the leader is done, the wait times out, or our own client is gone.
        f->refs++;
        flights.waiting++;
        long long deadline = now_ms() + coalesce_timeout_ms;
        int gone = 0, timed_out = 0;
        while (!f->done && !gone && !timed_out) {
            long long now = now_ms(), until = deadline;
            if (now >= deadline) { timed_out = 1; break; }
            if (until > now + WAIT_SLICE_MS) until = now + WAIT_SLICE_MS;
            struct timespec ts = { .tv_sec = (time_t)(until / 1000), .tv_nsec = (long)(until % 1000) * 1000000L };
            if (pthread_cond_timedwait(&f->cond, &flights.lock, &ts) == ETIMEDOUT && !f->done)
                gone = client_gone(client);
        }
        flights.waiting--;
        const char *resp = f->done ? f->response : NULL;
        size_t resp_len = f->response_len;
        if (resp) flights.coalesced++;
        else if (timed_out) flight_unlink(f);      // stuck leader: let a new one be chosen
        pthread_mutex_unlock(&flights.lock);

        if (resp) send_cached(client, resp, resp_len);   // our reference keeps resp alive
        pthread_mutex_lock(&flights.lock);
        flight_unref(f);
        pthread_mutex_unlock(&flights.lock);
        if (resp) return FLIGHT_SERVED;
        if (gone) return FLIGHT_GONE;
        // The leader had nothing to share (error, cut-off body, ...) or we timed out: start over.
    }
}

static void send_stats(int fd) {
    pthread_mutex_lock(&cache.lock);
    long hits = cache.hits, misses = cache.misses;
    int entries = cache.size;
    pthread_mutex_unlock(&cache.lock);
    pthread_mutex_lock(&flights.lock);
    long coalesced = flights.coalesced;
    int in_flight = flights.live, waiting = flights.waiting;
    pthread_mutex_unlock(&flights.lock);
    char json[320], out[480];
    int jl = snprintf(json, sizeof(json),
        "{\"hits\": %ld, \"misses\": %ld, \"entries\": %d, \"capacity\": %d, "
        "\"coalesced\": %ld, \"in_flight\": %d, \"waiting\": %d}",
        hits, misses, entries, cache_capacity, coalesced, in_flight, waiting);
    int ol = snprintf(out, sizeof(out),
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s", jl, json);
    write_all(fd, out, (size_t)ol);
}

static void send_json_status(int fd, const char *status, const char *json) {
    char response[1024];
    int n = snprintf(response, sizeof(response), "HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %zu\r\nConnection: close\r\n\r\n%s", status, strlen(json), json);
    if (n > 0 && (size_t)n < sizeof(response)) write_all(fd, response, (size_t)n);
}
static void send_metrics(int fd) {
    pthread_mutex_lock(&pool.lock);
    int queued = pool.queued, active = pool.active, peak = pool.peak_queued;
    pthread_mutex_unlock(&pool.lock);
    char json[512];
    snprintf(json, sizeof(json), "{\"accepted\":%llu,\"completed\":%llu,\"overloaded\":%llu,\"queued\":%d,\"active\":%d,\"peak_queued\":%d,\"reject_active\":%llu,\"reject_peak\":%llu,\"reject_evicted\":%llu}",
        atomic_load(&accepted_count), atomic_load(&completed_count), atomic_load(&overloaded_count), queued, active, peak,
        atomic_load(&reject_active), atomic_load(&reject_peak), atomic_load(&reject_evicted));
    send_json_status(fd, "200 OK", json);
}

// ---------------- request handling ----------------
// Replays a recorded upstream response, adding an X-Cache header after the status line.
// "Connection: close" tells keep-alive clients not to reuse this socket: we close it.
static void send_cached(int client, const char *resp, size_t len) {
    log_status = 200; log_cache = "HIT";
    const char *eol = memchr(resp, '\n', len);
    size_t first_line = eol ? (size_t)(eol - resp) + 1 : 0;
    if (write_all(client, resp, first_line) < 0) return;
    if (write_all(client, "X-Cache: HIT\r\nConnection: close\r\n", 33) < 0) return;
    write_all(client, resp + first_line, len - first_line);
}

static void handle_client(int client) {
    // One deadline bounds the entire incoming header and body.
    double request_deadline = deadline_now() + io_timeout_seconds;
    char head[HEADER_MAX + 1];
    size_t got = 0;
    char *end_of_headers = NULL;
    while (got < HEADER_MAX) {
        ssize_t n = read_before(client, head + got, HEADER_MAX - got, request_deadline);
        if (n <= 0) break;
        got += (size_t)n;
        head[got] = '\0';
        if ((end_of_headers = strstr(head, "\r\n\r\n"))) break;
    }
    if (!end_of_headers) { send_error(client, "400 Bad Request", "Malformed request"); return; }
    if (!valid_headers(head, end_of_headers)) { send_error(client, "400 Bad Request", "Invalid header field"); return; }
    if (header_count(head, "Host") > 1 || header_count(head, "Content-Length") > 1 ||
        header_count(head, "Transfer-Encoding") > 0) {
        send_error(client, "400 Bad Request", "Invalid framing headers"); return;
    }
    size_t header_len = (size_t)(end_of_headers - head) + 4;

    char method[16] = {0}, path[2048] = {0};
    if (sscanf(head, "%15s %2047s", method, path) != 2) {
        send_error(client, "400 Bad Request", "Malformed request line"); return;
    }

    log_probe = !strcmp(path, "/healthz") || !strcmp(path, "/readyz") || !strcmp(path, "/metrics") || !strcmp(path, "/proxy/stats");
    if (!strcmp(method, "GET") && !strcmp(path, "/healthz")) { send_json_status(client, "200 OK", "{\"status\":\"ok\"}"); return; }
    if (!strcmp(method, "GET") && !strcmp(path, "/metrics")) { send_metrics(client); return; }
    if (!strcmp(method, "GET") && !strcmp(path, "/readyz")) {
        int upstream = connect_tcp();
        if (upstream < 0) send_json_status(client, "503 Service Unavailable", "{\"status\":\"upstream_unreachable\"}");
        else { close(upstream); send_json_status(client, "200 OK", "{\"status\":\"ready\"}"); }
        return;
    }
    // The proxy's own counters, for benchmarks and monitoring. Never forwarded upstream.
    if (strcmp(method, "GET") == 0 && path_is(path, "/proxy/stats")) { send_stats(client); return; }

    // 2. Read the whole body using Content-Length (the old version did a single 8 KB read).
    char cl[32] = "0";
    get_header(head, "Content-Length", cl, sizeof(cl));
    char *length_end; errno = 0;
    long body_len = strtol(cl, &length_end, 10);
    if (errno || length_end == cl || *length_end || body_len < 0) { send_error(client, "400 Bad Request", "Invalid content length"); return; }
    if (body_len > BODY_MAX) { send_error(client, "413 Payload Too Large", "Request body too large"); return; }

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

    // The headers we forward. The credentials are only ever hashed or passed on, never logged.
    char ctype[128] = "application/json", auth[1024] = "", api_key[512] = "", aver[64] = "", abeta[512] = "";
    get_header(head, "Content-Type", ctype, sizeof(ctype));
    int has_auth  = get_header(head, "Authorization", auth, sizeof(auth));
    int has_key   = get_header(head, "x-api-key", api_key, sizeof(api_key));
    int has_aver  = get_header(head, "anthropic-version", aver, sizeof(aver));
    int has_abeta = get_header(head, "anthropic-beta", abeta, sizeof(abeta));

    char tenant[65] = "";
    int has_tenant = get_header(head, "X-Proxy-Tenant-Key", tenant, sizeof(tenant));
    if (has_auth == 2 || has_key == 2 || has_aver == 2 || has_abeta == 2 || has_tenant == 2 ||
        header_count(head, "Authorization") > 1 || header_count(head, "x-api-key") > 1 ||
        header_count(head, "X-Proxy-Tenant-Key") > 1) {
        free(body); send_error(client, "400 Bad Request", "Invalid credential headers"); return;
    }
    int tenant_index = -1;
    if (has_tenant && strlen(tenant) == 64) {
        for (int i = 0; i < tenant_count; i++) {
            if (CRYPTO_memcmp(tenant_keys[i], tenant, 64) == 0) tenant_index = i;
        }
    }
    if (has_tenant && tenant_index < 0) {
        free(body); send_error(client, "401 Unauthorized", "Invalid tenant credential"); return;
    }
    // 3. Cache lookup. The key is the path, a hash of the caller's credentials, the API version
    //    headers and the exact body. So the model, prompt, messages and options all have to
    //    match, and two different API keys never share an entry.
    int cacheable = is_cacheable(method, path) && !has_unknown_request_header(head) && (!tenant_count || tenant_index >= 0);
    if (strict_trust || configured_trusted_local >= 0) {
        int trusted_namespace = tenant_index >= 0 || (!tenant_count && configured_trusted_local == 1);
        cacheable = cacheable && trusted_namespace && !has_auth && !has_key;
    }
    char *key = NULL;
    if (cacheable) {
        char cred[65];
        credential_hash(api_key, auth, cred);
        size_t key_cap = strlen(path) + strlen(cred) + strlen(aver) + strlen(abeta) + (size_t)body_len + 32;
        key = malloc(key_cap);
        if (key && cred[0]) snprintf(key, key_cap, "%d\n%s\n%s\n%s\n%s\n%s", tenant_index, path, cred, aver, abeta, body);
        else { free(key); key = NULL; cacheable = 0; }
    }

    Flight *flight = NULL;            // set when this request leads: others may be waiting on us
    char *record = NULL;              // the upstream response, recorded while it is forwarded
    size_t rec_len = 0, rec_cap = 0;
    int cached_ok = 0;                // the record is complete and went into the cache
    if (cacheable) {
        size_t cached_len = 0;
        char *cached = cache_get(&cache, key, &cached_len);
        if (cached) {
            send_cached(client, cached, cached_len);
            printf("[HIT ] %s %s\n", method, safe_log_route(path));
            free(cached); free(key); free(body);
            return;
        }
        // If an identical request is already on its way upstream, wait for its answer instead
        // of sending (and paying for) the same request again.
        int role = coalesce ? flight_join(client, key, &flight) : FLIGHT_SOLO;
        if (role == FLIGHT_SERVED || role == FLIGHT_GONE) {
            if (role == FLIGHT_SERVED) { log_status = 200; log_cache = "HIT"; }
            if (role == FLIGHT_SERVED) printf("[HIT ] %s %s (shared with an identical request)\n", method, safe_log_route(path));
            free(key); free(body);
            return;
        }
        cache_count_miss(&cache);
    }

    // 4. Miss (or not cacheable): forward to upstream. We rebuild the headers so the
    //    upstream closes the connection when done, which tells us the response is complete.
    //    From here every path leaves through "done:", so a leader always wakes its followers.
    Conn up;
    if (conn_open(&up) < 0) {
        send_error(client, "502 Bad Gateway", "Failed to reach the LLM server. Is it running?");
        goto done;
    }
    // Host leaves out the port when it is the scheme's default (api.anthropic.com, not :443).
    char host_hdr[300];
    if (strcmp(upstream_port, upstream_tls ? "443" : "80") == 0) snprintf(host_hdr, sizeof(host_hdr), "%s", upstream_host);
    else snprintf(host_hdr, sizeof(host_hdr), "%s:%s", upstream_host, upstream_port);
    char req_head[8192];
    int rh = snprintf(req_head, sizeof(req_head),
        "%s %s HTTP/1.1\r\nHost: %s\r\nContent-Type: %s\r\nContent-Length: %ld\r\n"
        "%s%s%s%s%s%s%s%s%s%s%s%sConnection: close\r\n\r\n",
        method, path, host_hdr, ctype, body_len,
        has_auth  ? "Authorization: " : "",     has_auth  ? auth : "",    has_auth  ? "\r\n" : "",
        has_key   ? "x-api-key: " : "",         has_key   ? api_key : "", has_key   ? "\r\n" : "",
        has_aver  ? "anthropic-version: " : "", has_aver  ? aver : "",    has_aver  ? "\r\n" : "",
        has_abeta ? "anthropic-beta: " : "",    has_abeta ? abeta : "",   has_abeta ? "\r\n" : "");
    if (rh < 0 || (size_t)rh >= sizeof(req_head)) {   // would have been cut off: refuse, don't send half
        conn_close(&up); send_error(client, "431 Request Header Fields Too Large", "Request headers too large");
        goto done;
    }
    if (conn_write_all(&up, req_head, (size_t)rh) < 0 || conn_write_all(&up, body, (size_t)body_len) < 0) {
        conn_close(&up); send_error(client, "502 Bad Gateway", "Upstream write failed");
        goto done;
    }

    // 5. Stream the response to the client as it arrives (so streaming still feels live)
    //    while also recording it, so it can be cached once it's complete.
    int recording = cacheable, header_injected = 0, client_left = 0, stopped_early = 0;
    char chunk[HEADER_MAX + 1];
    ssize_t n = 0;
    size_t buffered = 0;
    char *response_end = NULL;
    while (buffered < HEADER_MAX) {
        n = conn_read(&up, chunk + buffered, HEADER_MAX - buffered);
        if (n <= 0) break;
        buffered += (size_t)n;
        chunk[buffered] = '\0';
        if ((response_end = strstr(chunk, "\r\n\r\n"))) break;
    }
    int upstream_status = 0, status_end = 0;
    if (!response_end || !valid_headers(chunk, response_end) ||
        sscanf(chunk, "HTTP/1.%*1[01] %3d%n", &upstream_status, &status_end) != 1 ||
        status_end != 12 || upstream_status < 200 || upstream_status > 599) {
        conn_close(&up); send_error(client, "502 Bad Gateway", "Invalid upstream response"); goto done;
    }
    log_status = upstream_status; log_cache = cacheable ? "MISS" : "BYPASS";
    char transfer[64];
    char response_length_header[64];
    if ((strict_trust || configured_trusted_local >= 0) &&
        (get_header(chunk, "Transfer-Encoding", transfer, sizeof(transfer)) ||
         !get_header(chunk, "Content-Length", response_length_header, sizeof(response_length_header)))) {
        cacheable = 0; recording = 0; log_cache = "BYPASS";
    }
    n = (ssize_t)buffered;
    do {
        if (recording) {
            if (rec_len + (size_t)n > RESPONSE_MAX) { recording = 0; free(record); record = NULL; }
            else {
                if (rec_len + (size_t)n > rec_cap) {
                    rec_cap = (rec_len + (size_t)n) * 2;
                    char *grown = realloc(record, rec_cap);
                    if (!grown) { recording = 0; free(record); record = NULL; }
                    else record = grown;
                }
                if (recording) { memcpy(record + rec_len, chunk, (size_t)n); rec_len += (size_t)n; }
            }
        }
        // Add "X-Cache: MISS" (and "Connection: close") right after the status line on the first chunk.
        char *eol = header_injected ? NULL : memchr(chunk, '\n', (size_t)n);
        if (client_left) {
            // nothing to send: we are only still reading for the followers (see below)
        } else if (eol) {
            size_t first_line = (size_t)(eol - chunk) + 1;
            const char *tag = cacheable ? "X-Cache: MISS\r\nConnection: close\r\n" : "X-Cache: BYPASS\r\nConnection: close\r\n";
            header_injected = 1;
            if (write_all(client, chunk, first_line) < 0 || write_all(client, tag, strlen(tag)) < 0 ||
                write_all(client, chunk + first_line, (size_t)n - first_line) < 0) client_left = 1;
        } else if (write_all(client, chunk, (size_t)n) < 0) {
            client_left = 1;                                   // client went away
        }
        // Our client is gone. Normally that ends the upstream call. But if identical requests
        // are waiting on this one, keep reading (and recording) so they still get their answer.
        if (client_left && !(flight && flight_has_followers(flight))) { stopped_early = 1; break; }
    } while ((n = conn_read(&up, chunk, HEADER_MAX)) > 0);
    int clean_close = (n == 0);       // otherwise only framing can prove the response is whole
    conn_close(&up);
    if (!header_injected && !client_left) {   // upstream accepted the connection but sent nothing back
        send_error(client, "502 Bad Gateway", "Empty response from the LLM server");
        goto done;
    }

    // 6. Only cache complete, successful responses. Checking the 200 status is not enough: the
    //    upstream may send headers and then disconnect mid-body, so we also check the body really
    //    finished (Content-Length, the final chunk, or the stream's own end marker).
    if (!stopped_early && recording && record && rec_len > 12 &&
        strncmp(record + 9, "200", 3) == 0 && response_complete(record, rec_len, clean_close)) {
        cache_put(&cache, key, record, rec_len);
        cached_ok = 1;
        printf("[MISS] %s %s (cached %zu bytes)\n", method, safe_log_route(path), rec_len);
    } else {
        printf("[PASS] %s %s\n", method, safe_log_route(path));
    }

done:
    // 7. The single way out after a miss. A leader hands its record to the followers (it goes
    //    into the cache first, above, so requests arriving from now on find it there), or tells
    //    them there is nothing to share so they can try for themselves.
    if (flight) {
        if (!cached_ok) { free(record); record = NULL; }
        flight_finish(flight, record, rec_len);    // the Flight owns the record now
    } else {
        free(record);
    }
    free(key); free(body);
}

static void linger_close(int fd) {
    shutdown(fd, SHUT_WR);
    double deadline = deadline_now() + 1.0;
    size_t drained = 0;
    char bytes[16384];
    while (drained < 2 * (size_t)BODY_MAX) {
        ssize_t n = read_before(fd, bytes, sizeof(bytes), deadline);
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
        if (!pool.queued) { pthread_mutex_unlock(&pool.lock); return NULL; }
        int client = pool.sockets[pool.first];
        pool.first = (pool.first + 1) % queue_capacity; pool.queued--; pool.active++;
        pthread_mutex_unlock(&pool.lock);
        linger_needed = 0; log_status = 0; log_probe = 1; log_cache = "NONE"; handle_client(client);
        if (log_requests && !log_probe && log_status) fprintf(stderr, "{\"event\":\"request\",\"status\":%d,\"cache\":\"%s\"}\n", log_status, log_cache);
        if (linger_needed) linger_close(client); else close(client);
        completed_count++;
        pthread_mutex_lock(&pool.lock); pool.active--; pthread_mutex_unlock(&pool.lock);
    }
}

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
    *slot = (Rejection){.fd = client, .deadline = deadline_now() + reject_linger_ms / 1000.0};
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
    double now = deadline_now();
    for (nfds_t i = first; i < count; i++) reject_advance(slots[i], polls[i].revents, now);
    *incoming = first && (polls[0].revents & POLLIN);
    return 0;
}

static int bounded_setting(const char *name, int fallback, int maximum) {
    const char *value = getenv(name); if (!value) return fallback;
    char *end; errno = 0; long n = strtol(value, &end, 10);
    if (errno || !*value || *end || n < 1 || n > maximum) {
        fprintf(stderr, "invalid setting: %s\n", name); exit(2);
    }
    return (int)n;
}

static void load_config(void) {
    const char *v;
    cache_ttl_seconds = bounded_setting("CACHE_TTL_SECONDS", cache_ttl_seconds, 86400 * 365);
    if ((v = getenv("CACHE_MAX_BYTES"))) {
        char *end; errno = 0; unsigned long long n = strtoull(v, &end, 10);
        if (errno || !*v || *v == '-' || *end || n > SIZE_MAX) { fprintf(stderr, "invalid CACHE_MAX_BYTES\n"); exit(2); }
        cache_byte_limit = (size_t)n;
    }
    worker_count = bounded_setting("PROXY_WORKERS", worker_count, MAX_WORKERS);
    queue_capacity = bounded_setting("PROXY_QUEUE", queue_capacity, MAX_QUEUE);
    shutdown_timeout_seconds = bounded_setting("SHUTDOWN_TIMEOUT_SECONDS", shutdown_timeout_seconds, 3600);
    reject_linger_ms = bounded_setting("REJECT_LINGER_MS", reject_linger_ms, 10000);
    if ((v = getenv("IO_TIMEOUT_SECONDS"))) {
        char *end; long n = strtol(v, &end, 10);
        if (*v == '\0' || *end || n < 1 || n > 3600) { fprintf(stderr, "invalid IO_TIMEOUT_SECONDS\n"); exit(2); }
        io_timeout_seconds = (int)n;
    }
    log_requests = (v = getenv("LOG_REQUESTS")) && !strcmp(v, "1");
    strict_trust = (v = getenv("CACHE_STRICT_TRUST")) && !strcmp(v, "1");
    if ((v = getenv("CACHE_TRUSTED_LOCAL"))) {
        if (strcmp(v, "0") && strcmp(v, "1")) { fprintf(stderr, "invalid CACHE_TRUSTED_LOCAL\n"); exit(2); }
        configured_trusted_local = !strcmp(v, "1");
    }
    if ((v = getenv("PROXY_TENANT_KEYS")) && *v) {
        const char *start = v;
        while (*start) {
            const char *end = strchr(start, ','); size_t len = end ? (size_t)(end - start) : strlen(start);
            if (tenant_count == 32 || len != 64 || strspn(start, "0123456789abcdefABCDEF") < 64) {
                fprintf(stderr, "invalid tenant key configuration\n"); exit(2);
            }
            for (int i = 0; i < tenant_count; i++) if (!memcmp(tenant_keys[i], start, 64)) {
                fprintf(stderr, "duplicate tenant key configuration\n"); exit(2);
            }
            memcpy(tenant_keys[tenant_count++], start, 64);
            if (!end) break;
            start = end + 1;
            if (!*start) { fprintf(stderr, "invalid tenant key configuration\n"); exit(2); }
        }
    }
    if ((v = getenv("PROXY_PORT"))) proxy_port = atoi(v);
    if ((v = getenv("PROXY_BIND")) && *v) snprintf(bind_addr, sizeof(bind_addr), "%s", v);
    if ((v = getenv("CACHE_CAPACITY")) && atoi(v) > 0) cache_capacity = atoi(v);
    if ((v = getenv("COALESCE")) && *v) coalesce = atoi(v) != 0;
    if ((v = getenv("COALESCE_TIMEOUT_MS")) && atol(v) > 0) coalesce_timeout_ms = atol(v);
    // UPSTREAM can be "host:port" (plain HTTP, e.g. "127.0.0.1:11434") or a URL with a scheme,
    // e.g. "https://api.anthropic.com". https:// turns TLS on and defaults to port 443.
    if ((v = getenv("UPSTREAM"))) {
        int had_scheme = 0;
        if (strncmp(v, "https://", 8) == 0)     { upstream_tls = 1; v += 8; had_scheme = 1; }
        else if (strncmp(v, "http://", 7) == 0) { v += 7; had_scheme = 1; }
        if (had_scheme) snprintf(upstream_port, sizeof(upstream_port), "%s", upstream_tls ? "443" : "80");
        size_t len = strcspn(v, "/");           // ignore a trailing slash or path
        const char *colon = memchr(v, ':', len);
        size_t hl = colon ? (size_t)(colon - v) : len;
        if (hl >= sizeof(upstream_host)) hl = sizeof(upstream_host) - 1;
        memcpy(upstream_host, v, hl); upstream_host[hl] = '\0';
        if (colon) snprintf(upstream_port, sizeof(upstream_port), "%.*s", (int)(len - hl - 1), colon + 1);
    }
}

// Certificates are always verified. The trusted CAs are the system's (OpenSSL also honours
// SSL_CERT_FILE / SSL_CERT_DIR); UPSTREAM_CA_FILE adds one more PEM file, e.g. a company CA.
static int tls_init(void) {
    tls_ctx = SSL_CTX_new(TLS_client_method());
    if (!tls_ctx) return -1;
    SSL_CTX_set_verify(tls_ctx, SSL_VERIFY_PEER, NULL);
    SSL_CTX_set_min_proto_version(tls_ctx, TLS1_2_VERSION);
    if (SSL_CTX_set_default_verify_paths(tls_ctx) != 1) return -1;
    const char *ca = getenv("UPSTREAM_CA_FILE");
    if (ca && *ca && SSL_CTX_load_verify_locations(tls_ctx, ca, NULL) != 1) {
        fprintf(stderr, "Could not load UPSTREAM_CA_FILE %s\n", ca);
        return -1;
    }
    return 0;
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);           // don't crash if a client disconnects early
    setvbuf(stdout, NULL, _IOLBF, 0);   // log lines show up immediately (useful in Docker)
    load_config();
    if (upstream_tls && tls_init() < 0) { fprintf(stderr, "TLS setup failed\n"); return 1; }
    memset(&cache, 0, sizeof(cache));
    cache.capacity = cache_capacity;
    pthread_mutex_init(&cache.lock, NULL);
    memset(&flights, 0, sizeof(flights));
    pthread_mutex_init(&flights.lock, NULL);
    pthread_condattr_init(&flights.cond_attr);
    pthread_condattr_setclock(&flights.cond_attr, CLOCK_MONOTONIC);

    int server_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (server_fd < 0) { perror("socket"); return 1; }
    int opt = 1;
    setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    // Clients talk to the proxy over plain HTTP, API keys included, so by default only this
    // computer can connect. PROXY_BIND=0.0.0.0 opens it to the network (Docker needs that).
    if (inet_pton(AF_INET, bind_addr, &addr.sin_addr) != 1) {
        fprintf(stderr, "PROXY_BIND is not an IPv4 address: %s\n", bind_addr); return 1;
    }
    addr.sin_port = htons((uint16_t)proxy_port);
    if (bind(server_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) { perror("bind"); return 1; }
    if (listen(server_fd, 128) < 0) { perror("listen"); return 1; }

    printf("LLM caching proxy on :%d -> upstream %s%s:%s (cache capacity %d)\n",
           proxy_port, upstream_tls ? "https://" : "", upstream_host, upstream_port, cache_capacity);

    struct sigaction sa = {.sa_handler = request_stop};
    sigemptyset(&sa.sa_mask); sigaction(SIGINT, &sa, NULL); sigaction(SIGTERM, &sa, NULL);
    sigset_t blocked; sigemptyset(&blocked); sigaddset(&blocked, SIGINT); sigaddset(&blocked, SIGTERM);
    pthread_sigmask(SIG_BLOCK, &blocked, NULL);
    pthread_t workers[MAX_WORKERS]; int started = 0;
    while (started < worker_count && !pthread_create(&workers[started], NULL, client_thread, NULL)) started++;
    pthread_sigmask(SIG_UNBLOCK, &blocked, NULL);
    for (int i = 0; i < MAX_REJECTS; i++) rejects[i].fd = -1;
    if (started != worker_count) stop_requested = 1;
    while (!stop_requested) {
        int incoming = 0;
        if (service_sockets(server_fd, atomic_load(&reject_active) ? 10 : 200, &incoming) < 0) break;
        if (!incoming || stop_requested) continue;
        int client = accept(server_fd, NULL, NULL);
        if (client < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == ECONNABORTED || errno == EPROTO) continue;
            if (errno == EMFILE || errno == ENFILE || errno == ENOBUFS || errno == ENOMEM) {
                struct timespec pause = {.tv_nsec = 20000000}; nanosleep(&pause, NULL); continue;
            }
            break;
        }
        accepted_count++;
        struct timeval tv = {.tv_sec = io_timeout_seconds};
        setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        pthread_mutex_lock(&pool.lock);
        if (pool.queued == queue_capacity) {
            pthread_mutex_unlock(&pool.lock); overloaded_count++; reject_enqueue(client);
        } else {
            pool.sockets[(pool.first + pool.queued) % queue_capacity] = client;
            pool.queued++; if (pool.queued > pool.peak_queued) pool.peak_queued = pool.queued; pthread_cond_signal(&pool.ready); pthread_mutex_unlock(&pool.lock);
        }
    }
    close(server_fd);
    struct sigaction expire = {.sa_handler = shutdown_expired};
    sigemptyset(&expire.sa_mask); sigaction(SIGALRM, &expire, NULL); alarm((unsigned)shutdown_timeout_seconds);
    pthread_mutex_lock(&pool.lock); pool.closing = 1; pthread_cond_broadcast(&pool.ready); pthread_mutex_unlock(&pool.lock);
    while (atomic_load(&reject_active)) { int ignored = 0; if (service_sockets(-1, 10, &ignored) < 0) break; }
    for (int i = 0; i < started; i++) pthread_join(workers[i], NULL);
    alarm(0); if (log_requests) fprintf(stderr, "{\"event\":\"shutdown_complete\"}\n");
    return started == worker_count ? 0 : 1;
}
