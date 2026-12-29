"""Focused checks for the TLS reliability benchmark's diagnostic helpers."""
import subprocess
import unittest
from unittest.mock import Mock, patch

from benchmark_tls_reuse import TracedHTTPSConnection, java_processes


class TLSReuseBenchmarkTests(unittest.TestCase):
    def test_java_detection_uses_executable_name_without_arguments(self):
        result = subprocess.CompletedProcess([], 0, stdout="  42 /usr/bin/java\n  43 /bin/sleep\n  44 java\n", stderr="")
        with patch("benchmark_tls_reuse.subprocess.run", return_value=result):
            self.assertEqual(java_processes(), [42, 44])

    def test_tls_handshake_failure_preserves_stage(self):
        stage = ["initial"]
        context = Mock()
        context.wrap_socket.side_effect = ConnectionResetError()
        connection = TracedHTTPSConnection("localhost", 8443, context=context, timeout=3, stage=stage)
        def tcp_connect(conn):
            conn.sock = Mock()
        with patch("http.client.HTTPConnection.connect", tcp_connect):
            with self.assertRaises(ConnectionResetError):
                connection.connect()
        self.assertEqual(stage[0], "tls_handshake")

    def test_tcp_failure_preserves_stage(self):
        stage = ["initial"]
        connection = TracedHTTPSConnection("localhost", 8443, context=Mock(), timeout=3, stage=stage)
        with patch("http.client.HTTPConnection.connect", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                connection.connect()
        self.assertEqual(stage[0], "tcp_connect")


if __name__ == "__main__":
    unittest.main()
