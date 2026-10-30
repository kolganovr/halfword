"""Синтаксис скриптов панели: сломанный app.js не должен уходить в коммит (без node тест пропускается)."""
import shutil
import subprocess
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "halfword" / "web"
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "нет node")
class WebSyntaxTest(unittest.TestCase):
    def test_js_parses(self):
        files = sorted(WEB.glob("*.js"))
        self.assertTrue(files)
        for f in files:
            r = subprocess.run([NODE, "--check", str(f)], capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(r.returncode, 0, f"{f.name}: {r.stderr.strip()}")


if __name__ == "__main__":
    unittest.main()
