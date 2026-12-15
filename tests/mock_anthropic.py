"""A fake Claude API (POST /v1/messages) for testing. It answers in the same shape as the real
Messages API, including the SSE event sequence for streaming, so the proxy can be tested without
an API key. Pass certfile/keyfile to serve HTTPS."""
import http.server, json, random, ssl, threading, time

class MockAnthropic:
    def __init__(self, delay=0.2, port=18434, certfile=None, keyfile=None):
        self.delay = delay
        self.calls = 0
        self.last_headers = {}     # headers of the most recent POST, lower-cased
        self.lock = threading.Lock()
        # For the coalescing tests and benchmark: calls per prompt, the tokens of every answer
        # produced ("billed"), a gate that holds answers back, and how long a stall lasts.
        self.calls_by_prompt = {}
        self.billed_input_tokens = self.billed_output_tokens = 0
        self.gate = threading.Event()
        self.gate.set()
        self.stall = 3.0
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _json(self, status, obj):
                out = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                self.close_connection = True

            def _error(self, status, kind, message):
                self._json(status, {"type": "error", "error": {"type": kind, "message": message}})

            def do_GET(self):
                if self.path == "/v1/models":
                    self._json(200, {"data": [{"type": "model", "id": "claude-mock"}], "has_more": False})
                else:
                    self._error(404, "not_found_error", "Not found")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                with mock.lock:
                    mock.calls += 1
                    n = mock.calls
                    mock.last_headers = {k.lower(): v for k, v in self.headers.items()}
                if not self.path.startswith("/v1/messages"):
                    return self._error(404, "not_found_error", "Not found")
                if not self.headers.get("x-api-key") and not self.headers.get("Authorization"):
                    return self._error(401, "authentication_error", "x-api-key header is required")
                if not self.headers.get("anthropic-version"):
                    return self._error(400, "invalid_request_error", "anthropic-version header is required")
                body = json.loads(raw or b"{}")
                model = body.get("model", "claude-mock")
                content = body.get("messages", [{}])[-1].get("content", "")
                prompt = content if isinstance(content, str) else json.dumps(content)
                with mock.lock:
                    seen = mock.calls_by_prompt.get(prompt, 0) + 1   # 1 on the first call for this prompt
                    mock.calls_by_prompt[prompt] = seen
                time.sleep(mock.delay)  # pretend the model is thinking
                mock.gate.wait(60)
                if prompt == "__overloaded__" or prompt.startswith("__always_500__"):
                    return self._error(529, "overloaded_error", "Overloaded")
                # "Flaky" prompts go wrong on their first call only, then answer normally.
                if prompt.startswith("__flaky_500__") and seen == 1:
                    return self._error(500, "api_error", "Internal server error")
                if prompt.startswith("__flaky_stall__") and seen == 1:
                    time.sleep(mock.stall)
                cut = prompt.startswith("__flaky_cut__") and seen == 1
                if prompt.startswith("__chaos__"):       # stress test: fail at random
                    roll = random.random()
                    time.sleep(random.random() * 0.03)
                    if roll < 0.15:
                        return self._error(500, "api_error", "Internal server error")
                    cut = roll < 0.30
                    if roll > 0.97:
                        time.sleep(mock.stall)
                answer = f"[{model}] reply to {prompt}"
                # Rough token counts (about 4 characters per token), enough for cost arithmetic.
                usage = {"input_tokens": max(1, len(raw) // 4), "output_tokens": max(1, len(answer) // 4)}
                if cut and not body.get("stream"):       # promises more bytes than it sends
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "4000")
                    self.end_headers()
                    self.wfile.write(b'{"id": "msg_cut", "type": "message", "content": [{"type": "text", "text": "half an ans')
                    self.close_connection = True
                    return
                with mock.lock:
                    mock.billed_input_tokens += usage["input_tokens"]
                    mock.billed_output_tokens += usage["output_tokens"]
                msg_id = f"msg_mock_{n:06d}"    # different on every call, so a replay is detectable
                if body.get("stream"):
                    return self._stream("__cut_stream__" if cut else prompt, model, answer, usage, msg_id)
                self._json(200, {"id": msg_id, "type": "message", "role": "assistant", "model": model,
                                 "content": [{"type": "text", "text": answer}],
                                 "stop_reason": "end_turn", "stop_sequence": None, "usage": usage})

            def _stream(self, prompt, model, answer, usage, msg_id):
                """The real API streams SSE with chunked transfer encoding and ends with message_stop."""
                def event(name, data):
                    payload = f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()
                    self.wfile.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
                    self.wfile.flush()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.close_connection = True
                event("message_start", {"type": "message_start", "message": {
                    "id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [],
                    "stop_reason": None, "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 1}}})
                event("content_block_start", {"type": "content_block_start", "index": 0,
                                              "content_block": {"type": "text", "text": ""}})
                event("ping", {"type": "ping"})
                for word in answer.split(" "):
                    event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                  "delta": {"type": "text_delta", "text": word + " "}})
                if prompt == "__cut_stream__":          # drops the connection mid-stream
                    return
                if prompt == "__error_mid_stream__":    # error after a 200, properly framed, no message_stop
                    event("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
                    self.wfile.write(b"0\r\n\r\n")
                    return
                event("content_block_stop", {"type": "content_block_stop", "index": 0})
                event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                        "usage": {"output_tokens": usage["output_tokens"]}})
                event("message_stop", {"type": "message_stop"})
                self.wfile.write(b"0\r\n\r\n")

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            request_queue_size = 128
            allow_reuse_address = True
            daemon_threads = True
            def handle_error(self, request, client_address):
                pass   # failed TLS handshakes are expected in the certificate tests
        self.server = Server(("127.0.0.1", port), Handler)
        if certfile:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile, keyfile)
            self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
