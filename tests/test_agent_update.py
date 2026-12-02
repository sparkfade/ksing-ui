import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "agent.py"
CANDIDATE = b'''VERSION = "9.0.0"
def main():
    print("updated agent running: " + VERSION)
if __name__ == "__main__":
    main()
'''


def manifest(data=CANDIDATE):
    return {"agent_target_version": "9.0.0", "agent_sha256": hashlib.sha256(data).hexdigest()}


class AgentUpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.script = self.dir / "agent.py"
        shutil.copy2(SOURCE, self.script)
        self.configure("https://example.invalid")

    def configure(self, panel, ca=""):
        (self.dir / "agent.json").write_text(json.dumps({
            "panel": panel, "ca": ca, "dir": str(self.dir), "token": "fixture-token",
        }))

    def load(self):
        spec = importlib.util.spec_from_file_location("_node_updater", self.script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_rejects_http_invalid_manifest_and_non_upgrades_without_download(self):
        agent = self.load()
        for version, sha in (("9.0.0", "bad"), (False, "a"*64), ("1.0.0", "a"*64),
                             (agent.VERSION, "a"*64), ("https://example.invalid/other", "b"*64)):
            with self.subTest(version=version), patch.object(agent, "api") as download:
                agent.self_update({"agent_target_version": version, "agent_sha256": sha})
                download.assert_not_called()
        self.configure("http://example.invalid")
        agent = self.load()
        with patch.object(agent, "api") as download:
            agent.self_update(manifest())
            download.assert_not_called()
        self.assertEqual(self.script.read_bytes(), SOURCE.read_bytes())

    def test_bad_digest_syntax_or_version_never_replaces_live_agent(self):
        for data, offer in ((CANDIDATE + b"\n", manifest()), (b"invalid:", manifest(b"invalid:")),
                            (CANDIDATE, {**manifest(), "agent_target_version": "10.0.0"})):
            agent = self.load()
            with patch.object(agent, "api", return_value=data) as download, patch.object(os, "execv") as restart:
                agent.self_update(offer)
                self.assertTrue(agent.AGENT_UPDATE_ERROR)
                agent.self_update(offer)  # 冷却期内仍可处理配置，不重复下载
                self.assertEqual(download.call_count, 1)
                restart.assert_not_called()
            self.assertEqual(self.script.read_bytes(), SOURCE.read_bytes())
            self.assertFalse((self.dir / "agent.py.previous").exists())
            self.assertEqual(list(self.dir.glob(".agent-update-*")), [])

    def test_exec_failure_restores_original_and_preserves_pending_accounting(self):
        pending = self.dir / "agent-pending.json"
        pending.write_bytes(b'{"id":"fixture"}')
        agent = self.load()
        with patch.object(agent, "api", return_value=CANDIDATE), \
                patch.object(os, "execv", side_effect=OSError("fixture exec failed")) as restart:
            agent.self_update(manifest())
        restart.assert_called_once()
        self.assertIn("fixture exec failed", agent.AGENT_UPDATE_ERROR)
        self.assertEqual(self.script.read_bytes(), SOURCE.read_bytes())
        self.assertEqual(pending.read_bytes(), b'{"id":"fixture"}')
        self.assertEqual(list(self.dir.glob(".agent-update-*")), [])

    @contextlib.contextmanager
    def tls_panel(self):
        """真实临时 TLS 端点，只在本机运行。"""
        cert, key = self.dir / "ca.pem", self.dir / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=fixture", "-keyout", str(key), "-out", str(cert)],
                       capture_output=True, check=True)
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(self.path)
                if self.headers.get("Authorization") != "Bearer fixture-token":
                    self.send_error(401)
                    return
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/elsewhere")
                    self.end_headers()
                    return
                if self.path.startswith("/agent/config?"):
                    body = json.dumps({"unchanged": True, **manifest()}).encode()
                elif self.path == "/agent/agent.py?sha256=" + manifest()["agent_sha256"]:
                    body = CANDIDATE
                elif self.path == "/size-check":
                    body = b"12345"
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as h:
            h.socket = ctx.wrap_socket(h.socket, server_side=True)
            thread = threading.Thread(target=h.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"https://127.0.0.1:{h.server_port}", str(cert), calls
            finally:
                h.shutdown()
                thread.join()

    def test_https_pull_really_reexecutes_new_agent_on_unchanged_config(self):
        with self.tls_panel() as (url, ca, calls):
            self.configure(url, ca)
            (self.dir / "config.json").write_text("{}")
            runner = subprocess.run([sys.executable, "-c",
                                     'import agent; agent.pull_config({"hash":"same"})'],
                                    cwd=self.dir, capture_output=True, text=True, timeout=10, check=True)
            self.assertIn("updated agent running: 9.0.0", runner.stdout)
            self.assertEqual(calls, ["/agent/config?hash=same&wait=0",
                                     "/agent/agent.py?sha256=" + manifest()["agent_sha256"]])
            self.assertEqual(self.script.read_bytes(), CANDIDATE)
            self.assertEqual((self.dir / "agent.py.previous").read_bytes(), SOURCE.read_bytes())
            self.assertEqual(self.script.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(self.dir.glob(".agent-update-*")), [])

    def test_tls_trust_redirect_and_size_boundaries(self):
        with self.tls_panel() as (url, ca, calls):
            self.configure(url, str(self.dir / "missing-ca.pem"))
            with self.assertRaises(FileNotFoundError):
                self.load()
            self.configure(url)  # 系统 CA 未信任临时自签证书
            with self.assertRaises(urllib.error.URLError) as e:
                self.load().api("GET", "/size-check")
            self.assertIsInstance(e.exception.reason, ssl.SSLCertVerificationError)
            self.assertEqual(calls, [])
            self.configure(url, ca)
            agent = self.load()
            with self.assertRaises(urllib.error.HTTPError) as e:
                agent.api("GET", "/redirect")
            self.assertEqual(e.exception.code, 302)
            self.assertEqual(calls, ["/redirect"])
            with self.assertRaisesRegex(ValueError, "大小限制"):
                agent.api("GET", "/size-check", max_bytes=4)
