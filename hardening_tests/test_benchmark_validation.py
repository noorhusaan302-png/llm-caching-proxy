import unittest
from unittest.mock import MagicMock, patch
from benchmark_sustained import valid_mock_body, valid_real_body, valid_tenant_body
from client import request


class BenchmarkValidationTest(unittest.TestCase):
    def test_real_body_must_be_a_complete_generation(self):
        good = b'{"model":"qwen2.5-coder:1.5b","response":"hello","done":true}'
        self.assertTrue(valid_real_body(good))
        for bad in (good[:-1], good.replace(b"true", b"false"), good.replace(b"hello", b""), b"[]", b"{}"):
            self.assertFalse(valid_real_body(bad))

    def test_tenant_body_requires_matching_prompt_and_complete_nonce(self):
        body = b'{"model":"qwen2.5-coder:1.5b","response":"[qwen2.5-coder:1.5b] He said \\"hi\\" to alpha [call 3]","done":true}'
        self.assertTrue(valid_tenant_body(body, "alpha"))
        self.assertFalse(valid_tenant_body(body, "beta"))
        self.assertFalse(valid_tenant_body(body[:-1], "alpha"))
    def test_validates_each_prompt_and_complete_body(self):
        valid = b'{"model":"qwen2.5-coder:1.5b","response":"[qwen2.5-coder:1.5b] He said \\"hi\\" to alpha","done":true}'
        self.assertTrue(valid_mock_body(valid, "alpha"))
        self.assertFalse(valid_mock_body(valid, "beta"))
        self.assertFalse(valid_mock_body(valid[:-1], "alpha"))

    def test_reset_after_complete_503_is_recorded_without_hiding_reset(self):
        response = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recv.side_effect = [response, ConnectionResetError(54, "reset")]
        with patch("client.socket.create_connection", return_value=sock):
            with self.assertRaises(ConnectionResetError) as caught:
                request("/api/generate", {"prompt": "test"})
        self.assertEqual(caught.exception.request_stage, "receive")
        self.assertEqual(caught.exception.response_bytes, len(response))
        self.assertTrue(caught.exception.complete_503)
