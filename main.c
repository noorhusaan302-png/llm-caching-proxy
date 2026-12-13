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
#include <openssl/ssl.h>
#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/x509v3.h>

#define HEADER_MAX     16384             // max size of request headers
#define BODY_MAX       (8 * 1024 * 1024) // max request body (8 MB)
#define RESPONSE_MAX   (32 * 1024 * 1024)// max upstream response we will cache (32 MB)
#define BUCKETS        4096              // hash table size for O(1) cache lookups

// ---------------- config (set with environment variables) ----------------
static int  proxy_port = 8080;
static char bind_addr[64] = "127.0.0.1"; // this computer only, unless PROXY_BIND says otherwise
static char upstream_host[256] = "127.0.0.1";
static char upstream_port[16]  = "11434";
static int  cache_capacity = 100;
static int  upstream_tls = 0;            // 1 when UPSTREAM starts with https://
static SSL_CTX *tls_ctx = NULL;          // shared by all threads (OpenSSL allows this)

// ---------------- LRU cache: doubly linked list + hash index ----------------
// The list keeps recency order (head = newest). The hash table finds a key in O(1).
typedef struct CacheNode {
    char *key;              // path + credential hash + body: same request = same key
    char *response;         // the full raw HTTP response from upstream
    size_t response_len;
    uint64_t hash;
    struct CacheNode *prev, *next;   // LRU list
    struct CacheNode *bucket_next;   // hash chain
} CacheNode;

typedef struct {
    int capacity, size;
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

// Returns a malloc'd copy of the cached response (caller frees), or NULL on a miss.
static char *cache_get(LRUCache *c, const char *key, size_t *len_out) {
    uint64_t h = fnv1a(key);
    pthread_mutex_lock(&c->lock);
    CacheNode *n = bucket_find(c, key, h);
    char *copy = NULL;
    if (n) {
        list_unlink(c, n);            // move to front = most recently used
        list_push_front(c, n);
        copy = malloc(n->response_len);
        if (copy) { memcpy(copy, n->response, n->response_len); *len_out = n->response_len; }
        c->hits++;
    } else {
        c->misses++;
    }
    pthread_mutex_unlock(&c->lock);
    return copy;
}

static void cache_put(LRUCache *c, const char *key, const char *resp, size_t len) {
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
    n->hash = h;
    n->bucket_next = c->buckets[h % BUCKETS];
    c->buckets[h % BUCKETS] = n;
    list_push_front(c, n);
    c->size++;

    if (c->size > c->capacity) {      // evict the least recently used entry
        CacheNode *old = c->tail;
        list_unlink(c, old);
        bucket_remove(c, old);
        free(old->key); free(old->response); free(old);
        c->size--;
    }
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
    char out[512];
    int body_len = snprintf(NULL, 0, "{\"error\": \"%s\"}", msg);
    snprintf(out, sizeof(out),
        "HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n{\"error\": \"%s\"}",
        status, body_len, msg);
    write_all(fd, out, strlen(out));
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
            dest[i] = '\0';
            return 1;
        }
        line = strstr(line, "\r\n");
    }
    return 0;
}

// Does the request path equal `want`, ignoring a query string? (SDKs may add "?beta=true".)
static int path_is(const char *path, const char *want) {
    size_t n = strlen(want);
    return strncmp(path, want, n) == 0 && (path[n] == '\0' || path[n] == '?');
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

// ---------------- upstream connection (plain TCP, or TLS for https:// upstreams) ----------------
typedef struct { int fd; SSL *ssl; } Conn;

static int connect_tcp(void) {
    struct addrinfo hints = {0}, *res, *rp;
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(upstream_host, upstream_port, &hints, &res) != 0) return -1;
    int sock = -1;
    for (rp = res; rp; rp = rp->ai_next) {
        sock = socket(rp->ai_family, rp->ai_socktype, rp->ai_protocol);
        if (sock < 0) continue;
        if (connect(sock, rp->ai_addr, rp->ai_addrlen) == 0) break;
        close(sock); sock = -1;
    }
    freeaddrinfo(res);
    return sock;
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
    if (!name_ok || SSL_set_fd(c->ssl, c->fd) != 1 || SSL_connect(c->ssl) != 1) {
        long v = SSL_get_verify_result(c->ssl);
        fprintf(stderr, "TLS connection to %s:%s failed: %s\n", upstream_host, upstream_port,
                v != X509_V_OK ? X509_verify_cert_error_string(v) : "handshake error");
        conn_close(c);
        return -1;
    }
    return 0;
}

static int conn_write_all(Conn *c, const char *buf, size_t len) {
    if (!c->ssl) return write_all(c->fd, buf, len);
    while (len > 0) {
        int n = SSL_write(c->ssl, buf, len > 16384 ? 16384 : (int)len);
        if (n <= 0) return -1;
        buf += n; len -= (size_t)n;
    }
    return 0;
}

// Returns bytes read, 0 when the upstream closed the connection cleanly, -1 on anything else
// (including a TLS connection dropped without a proper close).
static ssize_t conn_read(Conn *c, char *buf, size_t len) {
    if (!c->ssl) return read(c->fd, buf, len);
    int n = SSL_read(c->ssl, buf, (int)len);
    if (n > 0) return n;
    return SSL_get_error(c->ssl, n) == SSL_ERROR_ZERO_RETURN ? 0 : -1;
}

static void send_stats(int fd) {
    pthread_mutex_lock(&cache.lock);
    long hits = cache.hits, misses = cache.misses;
    int entries = cache.size;
    pthread_mutex_unlock(&cache.lock);
    char json[160], out[320];
    int jl = snprintf(json, sizeof(json), "{\"hits\": %ld, \"misses\": %ld, \"entries\": %d, \"capacity\": %d}",
                      hits, misses, entries, cache_capacity);
    int ol = snprintf(out, sizeof(out),
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s", jl, json);
    write_all(fd, out, (size_t)ol);
}

// ---------------- request handling ----------------
static void handle_client(int client) {
    // 1. Read until the end of the headers.
    char head[HEADER_MAX + 1];
    size_t got = 0;
    char *end_of_headers = NULL;
    while (got < HEADER_MAX) {
        ssize_t n = read(client, head + got, HEADER_MAX - got);
        if (n <= 0) break;
        got += (size_t)n;
        head[got] = '\0';
        if ((end_of_headers = strstr(head, "\r\n\r\n"))) break;
    }
    if (!end_of_headers) { send_error(client, "400 Bad Request", "Malformed request"); return; }
    size_t header_len = (size_t)(end_of_headers - head) + 4;

    char method[16] = {0}, path[2048] = {0};
    if (sscanf(head, "%15s %2047s", method, path) != 2) {
        send_error(client, "400 Bad Request", "Malformed request line"); return;
    }

    // The proxy's own counters, for benchmarks and monitoring. Never forwarded upstream.
    if (strcmp(method, "GET") == 0 && path_is(path, "/proxy/stats")) { send_stats(client); return; }

    // 2. Read the whole body using Content-Length (the old version did a single 8 KB read).
    char cl[32] = "0";
    get_header(head, "Content-Length", cl, sizeof(cl));
    long body_len = strtol(cl, NULL, 10);
    if (body_len < 0 || body_len > BODY_MAX) { send_error(client, "413 Payload Too Large", "Request body too large"); return; }

    char *body = malloc((size_t)body_len + 1);
    if (!body) { send_error(client, "500 Internal Server Error", "Out of memory"); return; }
    size_t have = got - header_len;
    if (have > (size_t)body_len) have = (size_t)body_len;
    memcpy(body, head + header_len, have);
    while (have < (size_t)body_len) {
        ssize_t n = read(client, body + have, (size_t)body_len - have);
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

    // 3. Cache lookup. The key is the path, a hash of the caller's credentials, the API version
    //    headers and the exact body. So the model, prompt, messages and options all have to
    //    match, and two different API keys never share an entry.
    int cacheable = is_cacheable(method, path);
    char *key = NULL;
    if (cacheable) {
        char cred[65];
        credential_hash(api_key, auth, cred);
        size_t key_cap = strlen(path) + strlen(cred) + strlen(aver) + strlen(abeta) + (size_t)body_len + 5;
        key = malloc(key_cap);
        if (key && cred[0]) snprintf(key, key_cap, "%s\n%s\n%s\n%s\n%s", path, cred, aver, abeta, body);
        else { free(key); key = NULL; cacheable = 0; }
    }

    if (cacheable) {
        size_t cached_len = 0;
        char *cached = cache_get(&cache, key, &cached_len);
        if (cached) {
            // Replay the exact upstream response, adding an X-Cache header after the status line.
            // "Connection: close" tells keep-alive clients not to reuse this socket: we close it.
            char *eol = memchr(cached, '\n', cached_len);
            size_t first_line = eol ? (size_t)(eol - cached) + 1 : 0;
            write_all(client, cached, first_line);
            write_all(client, "X-Cache: HIT\r\nConnection: close\r\n", 33);
            write_all(client, cached + first_line, cached_len - first_line);
            printf("[HIT ] %s %s\n", method, path);
            free(cached); free(key); free(body);
            return;
        }
    }

    // 4. Miss (or not cacheable): forward to upstream. We rebuild the headers so the
    //    upstream closes the connection when done, which tells us the response is complete.
    Conn up;
    if (conn_open(&up) < 0) {
        send_error(client, "502 Bad Gateway", "Failed to reach the LLM server. Is it running?");
        free(key); free(body); return;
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
        free(key); free(body); return;
    }
    if (conn_write_all(&up, req_head, (size_t)rh) < 0 || conn_write_all(&up, body, (size_t)body_len) < 0) {
        conn_close(&up); send_error(client, "502 Bad Gateway", "Upstream write failed");
        free(key); free(body); return;
    }

    // 5. Stream the response to the client as it arrives (so streaming still feels live)
    //    while also recording it, so it can be cached once it's complete.
    char *record = NULL;
    size_t rec_len = 0, rec_cap = 0;
    int recording = cacheable, header_injected = 0, client_gone = 0;
    char chunk[16384];
    ssize_t n;
    while ((n = conn_read(&up, chunk, sizeof(chunk))) > 0) {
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
        if (!header_injected) {
            char *eol = memchr(chunk, '\n', (size_t)n);
            if (eol) {
                size_t first_line = (size_t)(eol - chunk) + 1;
                write_all(client, chunk, first_line);
                const char *tag = cacheable ? "X-Cache: MISS\r\nConnection: close\r\n" : "X-Cache: BYPASS\r\nConnection: close\r\n";
                write_all(client, tag, strlen(tag));
                if (write_all(client, chunk + first_line, (size_t)n - first_line) < 0) { client_gone = 1; break; }
                header_injected = 1;
                continue;
            }
        }
        if (write_all(client, chunk, (size_t)n) < 0) { client_gone = 1; break; }   // client went away
    }
    int clean_close = (n == 0);       // otherwise only framing can prove the response is whole
    conn_close(&up);
    if (!header_injected) {   // upstream accepted the connection but sent nothing back
        send_error(client, "502 Bad Gateway", "Empty response from the LLM server");
        free(record); free(key); free(body); return;
    }

    // 6. Only cache complete, successful responses. Checking the 200 status is not enough: the
    //    upstream may send headers and then disconnect mid-body, so we also check the body really
    //    finished (Content-Length, the final chunk, or the stream's own end marker).
    if (!client_gone && recording && record && rec_len > 12 &&
        strncmp(record + 9, "200", 3) == 0 && response_complete(record, rec_len, clean_close)) {
        cache_put(&cache, key, record, rec_len);
        printf("[MISS] %s %s (cached %zu bytes)\n", method, path, rec_len);
    } else {
        printf("[PASS] %s %s\n", method, path);
    }
    free(record); free(key); free(body);
}

static void *client_thread(void *arg) {
    int client = *(int *)arg;
    free(arg);
    handle_client(client);
    close(client);
    return NULL;
}

static void load_config(void) {
    const char *v;
    if ((v = getenv("PROXY_PORT"))) proxy_port = atoi(v);
    if ((v = getenv("PROXY_BIND")) && *v) snprintf(bind_addr, sizeof(bind_addr), "%s", v);
    if ((v = getenv("CACHE_CAPACITY")) && atoi(v) > 0) cache_capacity = atoi(v);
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

    while (1) {
        int client = accept(server_fd, NULL, NULL);
        if (client < 0) continue;
        int *arg = malloc(sizeof(int));
        if (!arg) { close(client); continue; }
        *arg = client;
        pthread_t tid;
        if (pthread_create(&tid, NULL, client_thread, arg) != 0) { close(client); free(arg); continue; }
        pthread_detach(tid);   // thread cleans itself up when done
    }
}
