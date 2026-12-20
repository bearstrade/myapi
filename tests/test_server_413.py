"""Regression test for the oversized-body single-response contract."""

import socket
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as app_server
from api.router import AppContext


class Server413Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), app_server.MyapiHandler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        app_server.MyapiHandler.context = self.previous_context

    def test_oversized_content_length_returns_one_413_response(self):
        request = (
            b"POST /v1/keys HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 99999999999\r\n"
            b"\r\n"
        )
        response = bytearray()
        with socket.create_connection(self.server.server_address,
                                      timeout=3) as client:
            client.settimeout(3)
            client.sendall(request)
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                response.extend(chunk)

        raw_response = bytes(response)
        self.assertTrue(raw_response.startswith(b"HTTP/1.1 413 "), raw_response)
        self.assertEqual(raw_response.count(b"HTTP/1.1 "), 1, raw_response)


if __name__ == "__main__":
    unittest.main()
