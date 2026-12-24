import hashlib
import http.server
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from halfword import setup_llm as S


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.src = self.root / "src.bin"
        self.src.write_bytes(b"halfword" * 1000)
        self.sha = hashlib.sha256(self.src.read_bytes()).hexdigest()
        self.url = self.src.as_uri()

    def test_download_verifies_and_renames(self):
        dest = self.root / "out" / "model.gguf"
        seen = []
        S._download(self.url, self.sha, 8000, dest, "model", lambda l, d, t: seen.append(d))
        self.assertEqual(dest.read_bytes(), self.src.read_bytes())
        self.assertFalse(dest.with_name("model.gguf.part").exists())
        self.assertEqual(seen[-1], 8000)

    def test_bad_checksum_removes_part(self):
        dest = self.root / "model.gguf"
        with self.assertRaises(IOError):
            S._download(self.url, "0" * 64, 8000, dest, "model", None)
        self.assertFalse(dest.exists())
        self.assertFalse(dest.with_name("model.gguf.part").exists())

    def test_cancel(self):
        with self.assertRaises(InterruptedError):
            S._download(self.url, self.sha, 8000, self.root / "m.gguf", "m", None, cancel=lambda: True)

    def test_unknown_model(self):
        with self.assertRaises(ValueError):
            S.install("nope.gguf")


DATA = bytes(range(256)) * 400  # 102400 байт


class BrokenLinkTest(unittest.TestCase):
    """Обрыв посреди файла, нет связи, сертификат: загрузка продолжается с места, скачанное не пропадает (T-190)."""

    def setUp(self):
        test = self
        self.cuts, self.ranges = [], []  # на каком байте ответа рвать соединение; что просил клиент

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                rng = self.headers.get("Range")
                start = int(rng.split("=")[1].rstrip("-")) if rng else 0
                test.ranges.append(start)
                body = DATA[start:]
                self.send_response(206 if rng else 200)
                self.send_header("Content-Length", str(len(body)))
                if rng:
                    self.send_header("Content-Range", f"bytes {start}-{len(DATA) - 1}/{len(DATA)}")
                self.end_headers()
                self.wfile.write(body[:test.cuts.pop(0)] if test.cuts else body)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_port}/m.bin"
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dest = Path(self._tmp.name) / "m.bin"
        self.part = self.dest.with_name("m.bin.part")
        p = mock.patch.object(S, "RETRY_PAUSE_S", 0)
        p.start()
        self.addCleanup(p.stop)

    def get(self, sha=None, url=None, cancel=None):
        S._download(url or self.url, sha or hashlib.sha256(DATA).hexdigest(), len(DATA), self.dest, "m", None, cancel)

    def test_cut_connection_resumes(self):
        self.cuts = [30000, 20000]
        self.get()
        self.assertEqual(self.dest.read_bytes(), DATA)
        self.assertEqual(self.ranges, [0, 30000, 50000])

    def test_no_link_keeps_part_and_says_so(self):
        self.part.write_bytes(DATA[:40000])
        with self.assertRaises(S.NetError) as e:
            self.get(url="http://127.0.0.1:9/m.bin")
        self.assertIn("проверьте интернет", str(e.exception))
        self.assertEqual(self.part.stat().st_size, 40000)
        self.get()  # связь появилась
        self.assertEqual(self.ranges, [40000])
        self.assertEqual(self.dest.read_bytes(), DATA)

    def test_curl_when_python_cannot(self):
        def bad(*a):
            raise OSError("CERTIFICATE_VERIFY_FAILED")
        self.part.write_bytes(DATA[:10])
        with mock.patch.object(S, "_fetch_py", bad):
            self.get()
        self.assertEqual(self.dest.read_bytes(), DATA)

    def test_curl_checks_sha(self):
        def bad(*a):
            raise OSError("CERTIFICATE_VERIFY_FAILED")
        with mock.patch.object(S, "_fetch_py", bad), self.assertRaises(S.DamagedError):
            self.get(sha="0" * 64)
        self.assertFalse(self.dest.exists() or self.part.exists())

    def test_cancel_stops_curl(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
        with mock.patch.object(S, "_curl_cmd", lambda u, p: cmd), self.assertRaises(InterruptedError):
            S._fetch_curl(self.url, self.part, len(DATA), "m", None, lambda: True)

    def test_no_space(self):
        with mock.patch.object(S.shutil, "disk_usage", lambda p: mock.Mock(free=1000)), \
                self.assertRaisesRegex(IOError, "мало места"):
            self.get()


if __name__ == "__main__":
    unittest.main()
