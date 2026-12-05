import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class FakeTlsScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.openssl = shutil.which("openssl")
        self.script = Path(__file__).resolve().parents[1] / "tools" / "faketls.sh"
        self.upstream = self.dir / "upstream.pem"
        subprocess.run([
            self.openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost.localdomain", "-addext", "subjectAltName=DNS:localhost.localdomain,DNS:*.localhost.localdomain",
            "-set_serial", "0x1234ABCD", "-keyout", str(self.dir / "upstream.key"), "-out", str(self.upstream),
        ], check=True, capture_output=True, timeout=10)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        wrapper = self.bin / "openssl"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "s_client" ]; then\n'
            '  if [ "${FAIL_FETCH:-0}" = "1" ]; then exit 1; fi\n'
            '  cat "$FIXTURE_CERT"\n'
            "else\n"
            '  exec "$REAL_OPENSSL" "$@"\n'
            "fi\n"
        )
        wrapper.chmod(0o755)

    def run_script(self, fail_fetch=False):
        out = self.dir / ("fallback" if fail_fetch else "success")
        env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
               "REAL_OPENSSL": self.openssl, "FIXTURE_CERT": str(self.upstream),
               "FAIL_FETCH": "1" if fail_fetch else "0"}
        result = subprocess.run(["bash", str(self.script), "localhost.localdomain", str(out)],
                                capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return out, result.stdout

    def test_outputs_and_saves_upstream_serial_and_sans(self):
        out, text = self.run_script()
        data = json.loads((out / "faketls.json").read_text())
        self.assertEqual(data["fetched_serial"], "1234ABCD")
        self.assertEqual(data["fetched_sans"], ["localhost.localdomain", "*.localhost.localdomain"])
        self.assertIn("Fetched Serial: 1234ABCD", text)
        self.assertIn("Fetched SANs:", text)
        self.assertIn("DNS.1 = localhost.localdomain", text)
        self.assertIn("DNS.2 = *.localhost.localdomain", text)

    def test_fallback_is_not_reported_as_fetched_metadata(self):
        out, text = self.run_script(fail_fetch=True)
        data = json.loads((out / "faketls.json").read_text())
        self.assertEqual(data["fetched_serial"], "")
        self.assertEqual(data["fetched_sans"], [])
        self.assertIn("Fetched Serial: 未获取", text)
        self.assertIn("Fetched SANs:", text)
        self.assertIn("未获取（将使用目标域名", text)
