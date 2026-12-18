"""Offline JSON-RPC framing, environment boundaries and process lifetime."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mcp_materialize as mcp

SERVER = """
import json, os, sys
for raw in sys.stdin:
    request = json.loads(raw)
    assert request['jsonrpc'] == '2.0'
    if 'id' not in request:
        assert request['method'] == 'notifications/initialized'
        continue
    print(json.dumps({'jsonrpc':'2.0','method':'notifications/progress'}))
    result = {'initialize': {'serverInfo': {'name':'local'},'protocolVersion':'2025-03-26'},
              'tools/list': {'tools':[{'name':'demo','inputSchema':{'type':'object'}}]},
              'environment': {'names':list(os.environ)}}.get(request['method'], {})
    print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':result}), flush=True)
"""


def command(script):
    return [sys.executable, "-I", "-S", "-c", script]


class TransportTests(unittest.TestCase):
    def client(self, code, **opts):
        client = mcp.make_client(dict(transport="stdio", command=command(code), **opts))
        self.addCleanup(client.close)
        return client

    def assert_closed(self, client):
        self.assertIsNotNone(client.proc.poll())
        self.assertTrue(client.proc.stdin.closed)
        self.assertTrue(client.proc.stdout.closed)

    def test_bad_configs_rejected(self):
        for config in ({}, {"transport": "ssh"}, {"transport": "http", "url": "file:///tmp"},
                       {"transport": "stdio", "command": "shell command"},
                       {"transport": "stdio", "command": ["unused"], "env_vars": ["A=B"]}):
            with self.subTest(config=config), self.assertRaises(mcp.McpError):
                mcp.make_client(config)

    def test_materialize_and_clean_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            client = self.client(SERVER)
            with patch.object(mcp, "make_client", return_value=client):
                manifest = mcp.materialize(out, {"transport": "stdio", "command": command(SERVER)}, [])
            self.assert_closed(client)
            self.assertEqual(manifest["server"]["serverInfo"], {"name":"local"})
            self.assertEqual(manifest["entries"][0]["name"], "demo")
            self.assertTrue(os.access(out / "tools/demo", os.X_OK))

    def test_child_environment(self):
        excluded = {"HTTP_PROXY", "https_proxy", "ALL_PROXY", "no_proxy", "OPENAI_API_KEY", "PYTHONPATH"}
        with patch.dict(os.environ, {k: "unused" for k in excluded | {"DECLARED"}}):
            client = self.client(SERVER, env_vars=["DECLARED", "HTTP_PROXY"])
        client.connect()
        names = client.request("environment")["names"]
        self.assertIn("DECLARED", names)
        self.assertFalse(excluded.intersection(names))

    def test_http_direct_and_no_cross_origin_redirect(self):
        with patch.dict(os.environ, {"HTTPS_PROXY":"http://invalid.example"}), \
                patch.object(mcp.http.client, "HTTPSConnection") as cls:
            client = mcp.make_client({"transport":"http","url":"https://local.invalid/mcp"})
            response = cls.return_value.getresponse.return_value
            response.status = 307
            response.headers = {"Location": "https://elsewhere.invalid/"}
            with self.assertRaisesRegex(mcp.McpError, "cross-origin"):
                client.request("tools/list")
            cls.assert_called_once_with("local.invalid", 443, timeout=mcp.TIMEOUT)
            cls.return_value.close.assert_called_once()

    def test_malformed_frames_fail_closed_even_for_optional_calls(self):
        for line in ("{", "null", "[]", '{"jsonrpc":"2.0","id":1}', '{"id":1,"id":1}',
                     '{"jsonrpc":"2.0","id":1,"result":NaN}'):
            with self.subTest(line=line):
                client = self.client(f"input(); print({line!r}, flush=True); import time; time.sleep(5)")
                with self.assertRaises(mcp.ProtocolError):
                    client.list_all("skills/list", "skills", optional=True)
                self.assert_closed(client)

    def test_unrelated_frames_cannot_reset_deadline(self):
        with patch.object(mcp, "TIMEOUT", 0.3):
            client = self.client("""
import time
input()
for _ in range(300):
    print('{"jsonrpc":"2.0","id":42,"result":{}}', flush=True)
    time.sleep(0.01)
""")
            start = time.monotonic()
            with self.assertRaisesRegex(mcp.McpError, "timeout"):
                client.request("initialize")
            self.assertLess(time.monotonic() - start, 2)
            self.assert_closed(client)

    def test_blocked_write_and_closed_stdout(self):
        with patch.object(mcp, "TIMEOUT", 0.25):
            stalled = self.client("import time; time.sleep(5)")
            with self.assertRaisesRegex(mcp.McpError, "timeout"):
                stalled.request("test", {"data":"x" * 1048576})
            self.assert_closed(stalled)
        closed = self.client("input()")
        with self.assertRaisesRegex(mcp.McpError, "closed stdout"):
            closed.request("initialize")
        self.assert_closed(closed)
