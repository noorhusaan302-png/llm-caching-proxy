"""A fake Ollama server for testing. It answers like Ollama after a delay,
so we can test the proxy without running a real model."""
import http.server, json, threading, time

class MockOllama:
    def __init__(self, delay=0.5, port=11434, vary_by_call=False, host="127.0.0.1"):
        self.delay = delay
        self.calls = 0
        self.calls_lock = threading.Lock()
        self.api_keys = []
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _json(self, obj):
                out = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._json({"models": [{"name": "llama3:latest"}]})
                else:
                    self.send_response(404); self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                with mock.calls_lock:
                    mock.calls += 1
                    call_id = mock.calls
                    mock.api_keys.append(self.headers.get("x-api-key"))
                time.sleep(mock.delay)  # pretend the model is thinking
                if body.get("prompt") == "slow-upstream-test":
                    time.sleep(1.3)
                    return
                model = body.get("model", "mock")
                if body.get("prompt") == "split-status-test":
                    self.wfile.write(b"HTTP/")
                    self.wfile.flush()
                    time.sleep(0.02)
                    self.wfile.write(b'1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
                    return
                if body.get("prompt") == "chunked-protocol-test":
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                                     b"Connection: close\r\n\r\n")
                    self.wfile.flush()
                    self.wfile.write(b"2\r\n{}\r\n0\r\n\r\n")
                    return
                if body.get("prompt") == "invalid-status-test":
                    self.wfile.write(b"invalid upstream response\r\n\r\n")
                    return
                if self.path == "/api/generate" and body.get("prompt") == "truncated-response-test":
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"short")
                    self.close_connection = True
                    return
                if self.path == "/api/generate":
                    answer = f'[{model}] He said "hi" to ' + body.get("prompt", "")
                    if vary_by_call:
                        answer += f" [call {call_id}]"
                    if body.get("stream", True):        # Ollama streams by default (NDJSON)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/x-ndjson")
                        self.end_headers()
                        for word in answer.split(" "):
                            self.wfile.write((json.dumps({"model": model, "response": word + " ", "done": False}) + "\n").encode())
                            self.wfile.flush()
                        self.wfile.write((json.dumps({"model": model, "response": "", "done": True}) + "\n").encode())
                    else:
                        self._json({"model": model, "response": answer, "done": True})
                elif self.path == "/api/chat":
                    last = body.get("messages", [{}])[-1].get("content", "")
                    self._json({"model": model, "message": {"role": "assistant", "content": f"[{model}] reply to {last}"}, "done": True})
                elif self.path == "/v1/chat/completions":
                    last = body.get("messages", [{}])[-1].get("content", "")
                    self._json({"object": "chat.completion", "model": model,
                                "choices": [{"index": 0, "message": {"role": "assistant", "content": f"[{model}] reply to {last}"}}]})
                elif self.path == "/api/fail":
                    self.send_response(500); self.send_header("Content-Length", "0"); self.end_headers()
                else:
                    self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers()

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            request_queue_size = 128   # default of 5 drops connections under load
            allow_reuse_address = True
        self.server = Server((host, port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
