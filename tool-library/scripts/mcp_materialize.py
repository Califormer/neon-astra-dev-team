#!/usr/bin/env python3
"""mcpfs-materialize: materialize an MCP server as a plain directory (no FUSE).

Connects once to an MCP server (stdio or Streamable HTTP), then writes:
  tools/<name>     executable scripts that reconnect and call the tool live
  resources/<path> resource contents downloaded as ordinary files
  skills/<name>/   skill files (SKILL.md + supporting files)
  search           local catalog search over manifest.json (no MCP traffic)
  manifest.json    snapshot catalog; server.json  connection config (no secrets)

This file is also copied into the output directory as _mcp_runtime.py; the
generated scripts import it. Stdlib only.
"""
import base64
import hashlib
import http.client
import json
import math
import os
import selectors
import signal
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

PROTOCOL_VERSION = "2025-03-26"
GENERATED_BY = "mcpfs-materialize/1.0"
TIMEOUT = float(os.environ.get("MCPFS_MAT_TIMEOUT", "30"))


class McpError(Exception):
    def __init__(self, message, code=None, transport=False):
        super().__init__(message)
        self.code = code
        # transport=True marks a connection-level failure (reset, dropped
        # stream, 5xx) as opposed to a reply the server actually sent;
        # only those are safe to retry, and only for read-only methods.
        self.transport = transport


# ---------------------------------------------------------------- MCP client

class ProtocolError(McpError):
    """Malformed peer messages must never count as an unsupported optional surface."""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ProtocolError("duplicate JSON field")
    return fields


def _invalid_constant(value):
    raise ProtocolError("invalid JSON number")


def _message(line):
    try:
        msg = json.loads(line, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("malformed JSON-RPC response") from exc
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        raise ProtocolError("expected JSON-RPC 2.0 object")
    if "method" in msg:
        if not isinstance(msg["method"], str) or "error" in msg or "result" in msg:
            raise ProtocolError("invalid JSON-RPC notification")
    elif type(msg.get("id")) not in (int, str) or ("result" in msg) == ("error" in msg):
        raise ProtocolError("invalid JSON-RPC response")
    return msg


def _result(msg, rid):
    if "method" in msg or msg.get("id") != rid:
        raise ProtocolError("unexpected JSON-RPC response")
    if "error" in msg:
        error = msg["error"]
        if not isinstance(error, dict) or type(error.get("code")) is not int:
            raise ProtocolError("invalid JSON-RPC error")
        raise McpError(error.get("message", "rpc error"), error["code"])
    if not isinstance(msg["result"], dict):
        raise ProtocolError("expected MCP result object")
    return msg["result"]


class _BaseClient:
    def __init__(self):
        self._id = 0
        self.server_info = {}
        self.protocol_version = None

    def _next_id(self):
        self._id += 1
        return self._id

    def connect(self):
        result = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "mcpfs-materialize", "version": "1.0"},
        })
        self.server_info = result.get("serverInfo", {})
        self.protocol_version = result.get("protocolVersion")
        self.notify("notifications/initialized")
        return result

    def list_all(self, method, key, optional=False):
        """Follow cursor pagination; return [] if the method is unsupported.

        Optional surfaces (templates, skills) also tolerate a transport-level
        failure: some servers drop the connection instead of returning
        -32601 for unknown methods.
        """
        items, cursor = [], None
        while True:
            params = {"cursor": cursor} if cursor else {}
            try:
                result = self.request(method, params)
            except McpError as exc:
                if exc.code == -32601 or (optional and exc.transport and not items):
                    return []
                raise
            items.extend(result.get(key, []))
            cursor = result.get("nextCursor")
            if not cursor:
                return items

    def request(self, method, params=None):
        raise NotImplementedError

    def notify(self, method, params=None):
        raise NotImplementedError

    def close(self):
        pass


def _stdio_env(names):
    if not isinstance(names, (tuple, list)) or any(
        not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) for k in names
    ):
        raise McpError("env_vars must be a list of variable names")
    allowed = {"PATH", "HOME", "USER", "LANG", "TMPDIR", "TERM", *names}
    return {k: v for k, v in os.environ.items()
            if (k in allowed or k.startswith("LC_")) and not k.lower().endswith("_proxy")}


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise McpError("stdio request timeout")
    return remaining


class StdioClient(_BaseClient):
    def __init__(self, command, env_vars=()):
        super().__init__()
        if (not isinstance(command, list) or not command or not command[0]
                or not all(isinstance(arg, str) and "\0" not in arg for arg in command)):
            raise McpError("stdio command must be an argv list")
        if not math.isfinite(TIMEOUT) or TIMEOUT <= 0:
            raise McpError("invalid materialization timeout")
        self._closed = False
        self._buffer = bytearray()
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env=_stdio_env(env_vars), start_new_session=True, bufsize=0)
        try:
            os.set_blocking(self.proc.stdin.fileno(), False)
        except OSError:
            self.close()
            raise

    def _send(self, payload, deadline):
        data = memoryview((json.dumps(payload) + "\n").encode())
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdin, selectors.EVENT_WRITE)
            while data:
                if selector.select(_remaining(deadline)):
                    data = data[os.write(self.proc.stdin.fileno(), data):]

    def _receive(self, rid, deadline):
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = _remaining(deadline)
                end = self._buffer.find(b"\n")
                if (len(self._buffer) if end < 0 else end) > 16 * 1024 * 1024:
                    raise ProtocolError("oversized stdio frame")
                if end < 0:
                    if not selector.select(remaining):
                        continue
                    chunk = os.read(self.proc.stdout.fileno(), 65536)
                    if not chunk:
                        raise ProtocolError("server closed stdout without a complete response")
                    self._buffer.extend(chunk)
                    continue
                line = self._buffer[:end]
                del self._buffer[:end + 1]
                msg = _message(line)
                if "method" not in msg and msg["id"] == rid:
                    return msg

    def _exchange(self, method, params, rid=None):
        deadline = time.monotonic() + TIMEOUT
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if rid is not None:
            payload["id"] = rid
        try:
            self._send(payload, deadline)
            if rid is not None:
                return _result(self._receive(rid, deadline), rid)
        except OSError as exc:
            self.close()
            raise McpError("stdio transport failure", transport=True) from exc
        except McpError as exc:
            if exc.code is None:
                self.close()
            raise

    def request(self, method, params=None):
        return self._exchange(method, params, self._next_id())

    def notify(self, method, params=None):
        self._exchange(method, params)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc.wait()


class HttpClient(_BaseClient):
    def __init__(self, url, token_env=None):
        super().__init__()
        self.url = url
        self.token_env = token_env
        self.session_id = None

    def _post(self, payload, expect_reply):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.token_env:
            token = os.environ.get(self.token_env)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        body_out = json.dumps(payload).encode()
        try:
            resp, conn = self._send(body_out, headers)
        except McpError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise McpError(f"HTTP transport error: {exc}", transport=True)
        try:
            if resp.status >= 400:
                # A 4xx is the server's real answer, not a transient
                # failure; 5xx is retryable like other transport errors.
                raise McpError(
                    f"HTTP transport error: HTTP {resp.status} {resp.reason}",
                    transport=resp.status >= 500)
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            if not expect_reply:
                return None
            ctype = resp.headers.get("Content-Type", "")
            try:
                if "text/event-stream" in ctype:
                    return self._read_sse_message(resp, payload["id"])
                body = self._read_body(resp)
            except McpError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                raise McpError(f"HTTP transport error: {exc}",
                               transport=True)
            return _message(body)
        finally:
            conn.close()

    def _send(self, body, headers):
        """Preserve the POST and credentials only on same-origin redirects."""
        url = self.url
        for _ in range(6):
            resp, conn = self._send_once(url, body, headers)
            if resp.status in (307, 308) and resp.headers.get("Location"):
                conn.close()
                target = urljoin(url, resp.headers["Location"])
                if urlsplit(target)[:2] != urlsplit(url)[:2]:
                    raise McpError("cross-origin MCP redirect refused")
                url = target
                continue
            return resp, conn
        raise McpError("HTTP transport error: too many redirects",
                       transport=True)

    def _send_once(self, url, body, headers):
        parts = urlsplit(url)
        scheme = parts.scheme or "http"
        host = parts.hostname
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port, timeout=TIMEOUT)
        try:
            conn.request("POST", path, body=body, headers=headers)
            return conn.getresponse(), conn
        except (OSError, ValueError, http.client.HTTPException):
            conn.close()
            raise

    @staticmethod
    def _read_body(resp):
        try:
            return resp.read()
        except http.client.IncompleteRead as exc:
            # A proxy/CDN may drop the connection after the full body was
            # sent; whatever arrived is all there is, so try to use it.
            return exc.partial or b""

    @staticmethod
    def _read_sse_message(resp, want_id):
        """Return the JSON-RPC message for want_id from an SSE stream.

        Reads raw chunks and scans complete lines incrementally, returning
        as soon as the matching message has arrived: a Streamable HTTP
        server (or its proxy/CDN) may keep the chunked connection open
        after answering, or drop it without a terminating chunk, and both
        make http.client raise IncompleteRead for a reply that arrived
        whole. Buffered line reads would lose their partial line on that
        error, so the bytes are accumulated here instead.
        """
        data_lines = []

        def flush_event():
            if not data_lines:
                return None
            payload = "\n".join(data_lines)
            del data_lines[:]
            msg = _message(payload)
            if isinstance(msg, dict) and msg.get("id") == want_id:
                return msg
            return None

        def feed(raw):
            try:
                line = raw.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                raise ProtocolError("invalid UTF-8 in SSE response") from exc
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
                return None
            if line == "":
                return flush_event()
            return None

        buf, broken = b"", False
        while not broken:
            try:
                chunk = resp.read1(65536)
            except http.client.IncompleteRead as exc:
                chunk = exc.partial or b""
                broken = True  # stream died; scan what arrived, then stop
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                msg = feed(raw)
                if msg is not None:
                    return msg
        if buf:
            msg = feed(buf)
            if msg is not None:
                return msg
        msg = flush_event()
        if msg is not None:
            return msg
        # The stream ended (cleanly or by dropping) without our reply:
        # a transport-level failure, retryable for read-only methods.
        raise McpError("no matching message in SSE reply", transport=True)

    # Methods that only read server state (per the MCP spec), so replaying
    # them after a transport failure cannot duplicate an effect. Anything
    # else (tools/call above all) is sent exactly once.
    READ_ONLY_METHODS = frozenset({
        "initialize", "ping", "tools/list", "prompts/list", "prompts/get",
        "resources/list", "resources/templates/list", "resources/read",
        "resources/directory/read", "skills/list",
    })
    RETRY_ATTEMPTS = 4  # 1 initial try + 3 retries, backoff 0.5s/1s/2s

    def request(self, method, params=None):
        attempts = self.RETRY_ATTEMPTS if method in self.READ_ONLY_METHODS \
            else 1
        for attempt in range(attempts):
            rid = self._next_id()
            try:
                msg = self._post({"jsonrpc": "2.0", "id": rid,
                                  "method": method,
                                  "params": params or {}}, expect_reply=True)
            except McpError as exc:
                if exc.transport and attempt + 1 < attempts:
                    time.sleep(0.5 * 2 ** attempt)
                    continue
                raise
            return _result(msg, rid)

    def notify(self, method, params=None):
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}}, expect_reply=False)


def make_client(config):
    if not isinstance(config, dict):
        raise McpError("expected MCP config object")
    if config.get("transport") == "stdio":
        return StdioClient(config.get("command"), config.get("env_vars", ()))
    url = config.get("url")
    if config.get("transport") != "http" or not isinstance(url, str):
        raise McpError("expected stdio or http transport with a URL")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise McpError("invalid MCP server URL")
    return HttpClient(url, config.get("token_env"))


# ------------------------------------------------------------- name mapping

def encode_segment(seg):
    """Percent-encode one path component per mcpfs 'Files and names' rules."""
    if seg == "":
        return "~empty"
    if seg in (".", ".."):
        return "".join("%2E" for _ in seg)
    return quote(seg, safe="._-").replace("~", "%7E")


def encode_name(name):
    """Encode a tool name as a single filename component."""
    return quote(name, safe="._-").replace("~", "%7E")


def uri_to_resource_relpath(uri):
    """Map a resource URI to a path under resources/ (list of components)."""
    parts = urlsplit(uri)
    scheme = parts.scheme or "unknown"
    if not parts.netloc and not parts.path.startswith("/"):
        # Non-hierarchical URI, e.g. urn:isbn:123
        opaque = parts.path + ((";" + parts.params) if parts.params else "")
        comps = [scheme, "~opaque", encode_segment(opaque)]
    else:
        comps = [scheme]
        if parts.netloc:
            comps.append(encode_segment(parts.netloc))
        segments = parts.path.split("/")
        if segments and segments[0] == "":
            segments = segments[1:]
        comps.extend(encode_segment(s) for s in segments)
    suffix_bits = []
    if parts.query:
        suffix_bits.append(parts.query)
    if parts.fragment:
        suffix_bits.append(parts.fragment)
    if suffix_bits:
        comps[-1] += "~suffix" + "-".join(
            quote(b, safe="._-").replace("~", "%7E") for b in suffix_bits)
    # shortcut: overlong components are not hashed (mcpfs uses SHA-256 names);
    # component names >200 chars will fail on most filesystems. Rare in practice.
    return comps


def safe_join(base, *comps):
    """Join comps under base, refusing anything that escapes base."""
    target = base.joinpath(*comps)
    if not str(target.resolve()).startswith(str(base.resolve()) + os.sep):
        raise McpError(f"path escapes output directory: {target}")
    return target


# ------------------------------------------------------------- file writers

def content_to_bytes(result):
    """Convert a resources/read result to (bytes, is_json_array)."""
    contents = result.get("contents", [])
    if len(contents) != 1:
        return json.dumps(contents, indent=2).encode(), True
    part = contents[0]
    if "blob" in part:
        return base64.b64decode(part["blob"]), False
    return part.get("text", "").encode(), False


TOOL_SCRIPT = '''#!/usr/bin/env python3
{header}
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _mcp_runtime
sys.exit(_mcp_runtime.tool_main({tool_name!r}))
'''

SEARCH_SCRIPT = '''#!/usr/bin/env python3
# Local catalog search over manifest.json. No MCP request is made.
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _mcp_runtime
sys.exit(_mcp_runtime.search_main(sys.argv[1:]))
'''

SEARCH_ALL_SCRIPT = '''#!/usr/bin/env python3
# Cross-snapshot catalog search over INDEX.json. No MCP request is made.
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _mcp_runtime
sys.exit(_mcp_runtime.search_all_main(sys.argv[1:]))
'''


def _comment_lines(label, text):
    """Render server-supplied text as '# ' comment lines, one per line.

    The text is untrusted: splitlines() breaks on every line boundary, so
    no fragment can escape the comment and become code (a raw newline in
    a name/description previously produced an IndentationError). Control
    characters that can never appear in Python source (NUL, lone
    surrogates, ...) are blanked in this comment copy only; the exact
    text still lives in manifest.json and in --help output.
    """
    parts = str(text).splitlines() or [""]
    rendered = []
    for i, part in enumerate(parts):
        part = "".join(
            ch if ch == "\t" or (ord(ch) >= 0x20
                                 and not 0xD800 <= ord(ch) <= 0xDFFF)
            else " " for ch in part)
        rendered.append("# " + (label + part if i == 0 else part))
    return rendered


def tool_header(tool):
    lines = _comment_lines("Tool: ", tool.get("name", ""))
    lines += _comment_lines("Description: ", tool.get("description", ""))
    lines.append("# Input schema:")
    schema = json.dumps(tool.get("inputSchema", {}), indent=2)
    lines += ["# " + line for line in schema.splitlines()]
    lines.append("# Run with --help for usage; --name value pairs, a JSON "
                 "object argument, or JSON on stdin are accepted.")
    return "\n".join(lines)


# -------------------------------------------------------------- materialize

def clean_previous(out):
    """Remove files recorded by a previous snapshot in this directory."""
    manifest_path = out / "manifest.json"
    if not manifest_path.exists():
        return
    try:
        old = json.loads(manifest_path.read_text())
    except (json.JSONDecodeError, OSError):
        return
    if old.get("generatedBy") != GENERATED_BY:
        return  # not ours: leave everything alone
    for entry in old.get("entries", []):
        path = entry.get("path")
        if path:
            try:
                (out / path).unlink()
            except OSError:
                pass
    for name in ("search", "manifest.json", "server.json", "_mcp_runtime.py"):
        try:
            (out / name).unlink()
        except OSError:
            pass
    for sub in ("tools", "resources", "skills"):
        root = out / sub
        if root.exists():
            for dirpath, _dirs, _files in os.walk(root, topdown=False):
                try:
                    os.rmdir(dirpath)
                except OSError:
                    pass


_META_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_META_SEP_RE = re.compile(r"[_\-\s]+")
_META_KEYS = ("server", "type", "action", "object", "family", "params")
_FACET_DIMS = ("server", "type", "action", "object", "family")
_OBJECT_STOPWORDS = frozenset({
    "a", "an", "and", "as", "at", "by", "for", "from",
    "in", "into", "of", "on", "or", "per", "the", "to",
    "via", "with",
})

# Explicit family classification table: (family, scope, mode, patterns).
# Evaluated top-to-bottom; first match wins.
# scope: "redis" restricts to servers whose name contains "redis" (case-insensitive);
#        "any" applies across all servers.
# mode:  "token" matches any segment in _split_meta_name(name);
#        "cmd"   matches full lowercase name or first segment (never bare initial letter).
_FAMILY_RULES = (
    ("json", "any", "token", frozenset({"json"})),
    ("search", "any", "token", frozenset({
        "vector", "vectors", "search", "index", "indexes", "indexed",
    })),
    ("hash", "redis", "cmd", frozenset({
        "hget", "hset", "hgetall", "hdel", "hexists", "hkeys", "hvals",
        "hlen", "hscan", "hmget", "hmset", "hincrby", "hincrbyfloat",
        "hsetnx", "hstrlen", "hrandfield",
    })),
    ("stream", "redis", "cmd", frozenset({
        "xadd", "xread", "xreadgroup", "xrange", "xrevrange", "xack",
        "xgroup", "xlen", "xdel", "xinfo", "xtrim", "xpending",
        "xclaim", "xautoclaim",
    })),
    ("sorted_set", "redis", "cmd", frozenset({
        "zadd", "zrange", "zrevrange", "zrangebyscore", "zrevrangebyscore",
        "zrem", "zscore", "zcard", "zcount", "zincrby", "zrank",
        "zrevrank", "zscan", "zpopmin", "zpopmax",
    })),
    ("list", "redis", "cmd", frozenset({
        "lpush", "rpush", "lpop", "rpop", "lrange", "llen", "lindex",
        "lset", "lrem", "ltrim", "blpop", "brpop", "lmove",
    })),
    ("set", "redis", "cmd", frozenset({
        "sadd", "srem", "smembers", "sismember", "scard", "spop",
        "srandmember", "sscan", "sinter", "sunion", "sdiff",
    })),
    ("pubsub", "any", "token", frozenset({
        "publish", "subscribe", "unsubscribe", "psubscribe",
        "punsubscribe", "pubsub",
    })),
    ("admin", "redis", "cmd", frozenset({
        "client", "client_list", "client_info", "client_kill",
        "client_getname", "client_setname", "info", "dbsize", "ping",
        "config", "flushdb", "flushall", "slowlog", "memory", "acl",
    })),
)


def _split_meta_name(name):
    s = _META_CAMEL_RE.sub(
        lambda m: (m.group(1) or m.group(3)) + "_" + (m.group(2) or m.group(4)),
        str(name or "").strip(),
    )
    return [p.lower() for p in _META_SEP_RE.split(s) if p]


def _classify_family(name, parts, server):
    is_redis = "redis" in str(server or "").lower()
    raw = str(name or "").strip().lower()
    first = parts[0] if parts else ""
    token_set = set(parts)
    for family, scope, mode, patterns in _FAMILY_RULES:
        if scope == "redis" and not is_redis:
            continue
        if mode == "token" and (token_set & patterns):
            return family
        if mode == "cmd" and (raw in patterns or first in patterns):
            return family
    return ""


def _is_valid_meta(meta, server):
    return (isinstance(meta, dict)
            and all(k in meta for k in _META_KEYS)
            and isinstance(meta.get("object"), list)
            and isinstance(meta.get("family"), str)
            and meta.get("server") == server)


def build_entry_meta(entry, server):
    """Extract fixed facet metadata strictly from name, type, server, and schema."""
    name = entry.get("name", "")
    parts = _split_meta_name(name)
    action = parts[0] if parts else ""
    obj = list(dict.fromkeys(
        t for t in parts[1:] if t not in _OBJECT_STOPWORDS
    ))
    family = _classify_family(name, parts, server)
    schema = entry.get("inputSchema")
    props = schema.get("properties") if isinstance(schema, dict) else None
    params = list(props.keys()) if isinstance(props, dict) else []
    return {
        "server": server,
        "type": entry.get("type", ""),
        "action": action,
        "object": obj,
        "family": family,
        "params": params,
    }


def materialize(out_dir, config, extra_resources, server_name=None):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    client = make_client(config)
    entries, errors = [], []
    try:
        client.connect()
        tools = client.list_all("tools/list", "tools")
        resources = client.list_all("resources/list", "resources")
        templates = client.list_all("resources/templates/list",
                                     "resourceTemplates", optional=True)
        skills = client.list_all("skills/list", "skills", optional=True)

        clean_previous(out)
        # tools/<name>
        if tools:
            (out / "tools").mkdir(exist_ok=True)
        for tool in tools:
            fname = encode_name(tool["name"])
            script = out / "tools" / fname
            script.write_text(TOOL_SCRIPT.format(
                header=tool_header(tool), tool_name=tool["name"]))
            script.chmod(0o755)
            entries.append({
                "type": "tool", "name": tool["name"],
                "description": tool.get("description", ""),
                "path": f"tools/{fname}",
                "inputSchema": tool.get("inputSchema", {}),
            })

        # resources/<mapped path>; --resource URIs are added if not listed
        known = {r["uri"] for r in resources}
        for uri in extra_resources:
            if uri not in known:
                resources.append({"uri": uri})
                known.add(uri)
        relpaths = {r["uri"]: uri_to_resource_relpath(r["uri"])
                    for r in resources}
        # a resource that is also a parent of another keeps bytes in ~value
        all_paths = {"/".join(p) for p in relpaths.values()}
        for uri, comps in relpaths.items():
            joined = "/".join(comps)
            if any(p.startswith(joined + "/") for p in all_paths):
                relpaths[uri] = comps + ["~value"]
        for res in resources:
            uri = res["uri"]
            comps = relpaths[uri]
            try:
                result = client.request("resources/read", {"uri": uri})
                data, _ = content_to_bytes(result)
            except ProtocolError:
                raise
            except McpError as exc:
                errors.append({"uri": uri, "error": str(exc)})
                print(f"warning: skipped unreadable resource {uri}: {exc}",
                      file=sys.stderr)
                continue
            target = safe_join(out / "resources", *comps)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            entries.append({
                "type": "resource", "name": res.get("name", uri),
                "description": res.get("description", ""), "uri": uri,
                "path": "resources/" + "/".join(comps),
            })

        # skills/<name>/...
        for skill in skills:
            _materialize_skill(client, out, skill, entries, errors)

        srv_name = server_name or out.name
        for entry in entries:
            entry["meta"] = build_entry_meta(entry, srv_name)

        server_config = dict(config)
        server_config["extra_resources"] = list(extra_resources)
        manifest = {
            "generatedBy": GENERATED_BY,
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "server": {
                "transport": config["transport"],
                "serverInfo": client.server_info,
                "protocolVersion": client.protocol_version,
            },
            "resourceTemplates": [
                {"uriTemplate": t.get("uriTemplate"),
                 "name": t.get("name", ""),
                 "description": t.get("description", "")}
                for t in templates
            ],
            "entries": entries,
            "errors": errors,
        }
    finally:
        client.close()

    _write_snapshot(out, server_config, manifest)
    return manifest


def _write_snapshot(out, server_config, manifest):
    (out / "server.json").write_text(json.dumps(server_config, indent=2) + "\n")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    shutil.copy(os.path.abspath(__file__), out / "_mcp_runtime.py")
    search = out / "search"
    search.write_text(SEARCH_SCRIPT)
    search.chmod(0o755)


def _write_skill_file(out, skill_name, rel, data):
    comps = [encode_segment(c) if c in (".", "..") else c
             for c in rel.split("/") if c not in ("", ".")]
    if not comps:
        return None
    target = safe_join(out / "skills" / skill_name, *comps)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _materialize_skill(client, out, skill, entries, errors):
    uri = skill.get("uri", "")
    frontmatter = skill.get("frontmatter") or {}
    name = frontmatter.get("name") or (
        uri.rstrip("/").split("/")[-2] if "/" in uri.rstrip("/") else "skill")
    name = encode_segment(name)
    base = uri.rsplit("/", 1)[0]  # directory containing SKILL.md
    files = skill.get("resources")
    written = []
    if isinstance(files, list):
        for item in files:
            furi = item.get("uri", "")
            rel = furi[len(base) + 1:] if furi.startswith(base + "/") else \
                furi.rsplit("/", 1)[-1]
            try:
                result = client.request("resources/read", {"uri": furi})
                data, _ = content_to_bytes(result)
            except ProtocolError:
                raise
            except McpError as exc:
                errors.append({"uri": furi, "error": str(exc)})
                continue
            digest = item.get("digest", "")
            if digest.startswith("sha256:") and \
                    hashlib.sha256(data).hexdigest() != digest[7:]:
                errors.append({"uri": furi, "error": "sha256 digest mismatch"})
                continue
            if _write_skill_file(out, name, rel, data):
                written.append(rel)
    elif files == "dynamic":
        written = _materialize_dynamic_skill(client, out, name, base, errors)
    if written:
        entries.append({
            "type": "skill", "name": frontmatter.get("name", name),
            "description": frontmatter.get("description", ""), "uri": uri,
            "path": f"skills/{name}/SKILL.md", "files": written,
        })


def _materialize_dynamic_skill(client, out, name, base, errors):
    written = []

    def walk(dir_uri):
        cursor = None
        while True:
            params = {"uri": dir_uri}
            if cursor:
                params["cursor"] = cursor
            try:
                result = client.request("resources/directory/read", params)
            except ProtocolError:
                raise
            except McpError as exc:
                errors.append({"uri": dir_uri, "error": str(exc)})
                return
            for item in result.get("resources", []):
                iuri = item.get("uri", "")
                if item.get("mimeType") == "inode/directory":
                    walk(iuri)
                    continue
                rel = iuri[len(base) + 1:] if iuri.startswith(base + "/") \
                    else iuri.rsplit("/", 1)[-1]
                try:
                    data, _ = content_to_bytes(
                        client.request("resources/read", {"uri": iuri}))
                except ProtocolError:
                    raise
                except McpError as exc:
                    errors.append({"uri": iuri, "error": str(exc)})
                    continue
                if _write_skill_file(out, name, rel, data):
                    written.append(rel)
            cursor = result.get("nextCursor")
            if not cursor:
                return

    walk(base)
    return written


# ------------------------------------------------------- generated runtimes

def _root():
    return Path(os.path.dirname(os.path.abspath(__file__)))


def _load_json(name):
    return json.loads((_root() / name).read_text())


def _coerce(value, spec):
    t = (spec or {}).get("type")
    if t == "integer":
        return int(value)
    if t == "number":
        return float(value)
    if t == "boolean":
        if isinstance(value, bool):
            return value
        return value.lower() in ("true", "1", "yes")
    if t in ("array", "object"):
        return json.loads(value)
    if t is None:
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
    return value


def _parse_tool_args(argv, schema):
    """Parse mcpfs-style tool arguments into (arguments dict, pretty flag)."""
    props = (schema or {}).get("properties", {})
    args, pretty, i, literal = {}, False, 0, False
    positional = None
    while i < len(argv):
        tok = argv[i]
        if tok == "--" and not literal:
            literal = True
            i += 1
            continue
        if tok.startswith("--"):
            body = tok[2:]
            if "=" in body:
                key, value = body.split("=", 1)
                if key == "pretty" and not literal:
                    pretty = value.lower() != "false"
                else:
                    args[key] = _coerce(value, props.get(key))
                i += 1
                continue
            key = body
            if key == "pretty" and not literal:
                pretty = True
                i += 1
                continue
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                args[key] = _coerce(argv[i + 1], props.get(key))
                i += 2
            else:
                args[key] = _coerce("true", props.get(key, {"type": "boolean"}))
                i += 1
            continue
        positional = tok
        i += 1
    if positional is not None:
        parsed = json.loads(positional)
        if not isinstance(parsed, dict):
            raise McpError("positional argument must be a JSON object")
        args.update(parsed)
    elif not args and not sys.stdin.isatty():
        data = sys.stdin.read().strip()
        if data:
            parsed = json.loads(data)
            if not isinstance(parsed, dict):
                raise McpError("stdin argument must be a JSON object")
            args.update(parsed)
    return args, pretty


def _print_result(result, pretty):
    indent = 2 if pretty else None
    if "structuredContent" in result:
        value = result["structuredContent"]
        if isinstance(value, str):
            print(value)
        else:
            print(json.dumps(value, indent=indent))
        return
    content = result.get("content", [])
    if len(content) == 1 and content[0].get("type") == "text" \
            and "annotations" not in content[0]:
        sys.stdout.write(content[0].get("text", ""))
        if content and not content[0].get("text", "").endswith("\n"):
            sys.stdout.write("\n")
        return
    print(json.dumps(content, indent=indent))


def tool_main(tool_name):
    argv = sys.argv[1:]
    manifest = _load_json("manifest.json")
    entry = next((e for e in manifest.get("entries", [])
                  if e["type"] == "tool" and e["name"] == tool_name), None)
    if entry is None:
        print(f"mcpfs-materialize: tool {tool_name!r} not in manifest",
              file=sys.stderr)
        return 1
    if argv and argv[0] in ("--help", "-h"):
        print(f"{tool_name} - {entry.get('description', '')}")
        print("\nUsage: " + tool_name +
              " [--pretty] [--name value | --name=value ...] [JSON object]")
        print("With no arguments, a JSON object is read from stdin.")
        print("\nInput schema:")
        print(json.dumps(entry.get("inputSchema", {}), indent=2))
        return 0
    try:
        arguments, pretty = _parse_tool_args(argv,
                                             entry.get("inputSchema", {}))
    except (ValueError, McpError) as exc:
        print(f"mcpfs-materialize: bad arguments: {exc}", file=sys.stderr)
        return 2
    config = _load_json("server.json")
    client = make_client(config)
    try:
        client.connect()
        result = client.request("tools/call", {"name": tool_name,
                                               "arguments": arguments})
    except McpError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": str(exc)}}),
              file=sys.stderr)
        return 1
    finally:
        client.close()
    _print_result(result, pretty)
    return 1 if result.get("isError") else 0


# Centralized query alias table (Chinese -> English retrieval terms, plus a
# few high-value cross-primitive English synonyms).
# How to extend: add `"中文词": ("en_term1", "en_term2", ...)` here.
# Longer Chinese keys match first and cover shorter substrings so compound
# words (e.g. "节点") do not trigger single-character aliases (e.g. "点").
# Aliases expand the query rather than replacing the original terms.
SEARCH_ALIASES = {
    # Browser / Chrome DevTools
    "截图": ("screenshot", "capture"),
    "截屏": ("screenshot", "capture"),
    "快照": ("snapshot", "dom"),
    "点按钮": ("click", "button", "element"),
    "点击": ("click", "element"),
    "单击": ("click",),
    "按钮": ("button", "click", "element"),
    "元素": ("element", "selector", "uid"),
    "填写": ("fill", "input", "form", "type"),
    "填表": ("fill", "form", "input"),
    "表单": ("form", "fill", "input"),
    "输入": ("fill", "input", "type", "text"),
    "悬停": ("hover",),
    "悬浮": ("hover",),
    "拖拽": ("drag",),
    "拖动": ("drag",),
    "按键": ("press", "key", "keyboard"),
    "键盘": ("key", "press", "keyboard"),
    "上传": ("upload", "file"),
    "弹窗": ("dialog", "alert", "handle"),
    "对话框": ("dialog", "alert", "handle"),
    "标签页": ("page", "tab"),
    "标签": ("page", "tab"),
    "网页": ("page", "web", "url", "browser"),
    "页面": ("page", "tab", "web"),
    "浏览器": ("browser", "page", "web"),
    "跳转": ("navigate", "url", "page"),
    "导航": ("navigate", "page", "url"),
    "打开": ("navigate", "new", "open", "page"),
    "访问": ("navigate", "url", "fetch", "page"),
    "新建": ("new", "create", "add"),
    "关闭": ("close",),
    "切换": ("select", "switch", "page"),
    "选择": ("select",),
    "窗口": ("resize", "page", "viewport", "window"),
    "尺寸": ("resize", "viewport", "size"),
    "等待": ("wait",),
    "控制台": ("console", "message", "log"),
    "报错": ("error", "console", "log"),
    "网络": ("network", "request", "http"),
    "请求": ("request", "network", "http", "fetch"),
    "抓包": ("network", "request"),
    "性能": ("performance", "trace", "insight"),
    "追踪": ("trace", "performance"),
    "脚本": ("script", "evaluate", "js"),
    "模拟": ("emulate", "network", "cpu"),
    "弱网": ("emulate", "network", "throttle"),
    # Redis / Data structures / Messaging
    "消息队列": ("stream", "queue", "xadd", "xread", "publish"),
    "队列": ("stream", "queue", "list", "xadd", "xread", "lpush", "rpop"),
    "发布": ("publish", "stream", "xadd", "message", "send"),
    "推送": ("publish", "push", "xadd", "send"),
    "发消息": ("publish", "message", "xadd", "send"),
    "消息": ("message", "stream", "publish", "console"),
    "订阅": ("subscribe", "stream", "xread"),
    "消费": ("xread", "stream", "pop", "rpop"),
    "哈希": ("hash", "hget", "hset", "hgetall"),
    "散列": ("hash", "hget", "hset"),
    "键值": ("key", "value", "hash", "get", "set"),
    "过期": ("expire", "ttl", "timeout"),
    "有效期": ("expire", "ttl"),
    "超时": ("timeout", "expire", "ttl"),
    "连接": ("client", "connection", "connect"),
    "客户端": ("client", "connection"),
    "列表": ("list", "lrange", "lpush", "rpush"),
    "集合": ("set", "sadd", "smembers"),
    "有序集合": ("sorted", "zset", "zadd", "zrange", "score"),
    "排行": ("zrange", "zadd", "score", "sorted"),
    "向量": ("vector", "index", "search"),
    "索引": ("index", "vector", "search"),
    "扫描": ("scan", "keys", "list"),
    "遍历": ("scan", "keys", "list"),
    "节点": ("node",),
    # Database / Schema / Scope & Size semantic groups
    "数据库": ("database", "databases", "db", "dbsize"),
    "表结构": ("describe", "schema", "table", "column"),
    "结构": ("schema", "describe", "structure"),
    "大小": ("size", "dbsize", "len", "length", "count", "resize"),
    "全部": ("all", "getall", "hgetall", "list", "scan"),
    "所有": ("all", "list", "scan"),
    "字段": ("field", "hgetall", "hget", "hset", "column"),
    "会话": ("session",),
    # Apify / Scraping / Docs / General CRUD
    "搜索": ("search", "find", "query"),
    "检索": ("search", "query", "find"),
    "查找": ("search", "find", "get"),
    "爬虫": ("actor", "scrape", "scraper", "crawl", "browser"),
    "抓取": ("scrape", "fetch", "crawl", "browser", "actor"),
    "采集": ("scrape", "crawl", "actor", "dataset"),
    "文档": ("doc", "docs", "documentation", "guide"),
    "数据集": ("dataset", "item", "output", "result"),
    "存储": ("store", "storage", "record", "key", "value"),
    "记录": ("record", "item", "entry", "log"),
    "详情": ("detail", "details", "info", "schema"),
    "日志": ("log", "logs", "console"),
    "运行": ("run", "call", "execute", "start"),
    "调用": ("call", "run", "execute", "actor"),
    "执行": ("execute", "run", "evaluate", "call"),
    "获取": ("get", "fetch", "read", "hget"),
    "读取": ("read", "get", "fetch", "xread"),
    "查询": ("query", "get", "list", "search", "find"),
    "查看": ("get", "list", "info", "show", "read", "scan"),
    "列出": ("list", "get", "scan"),
    "写入": ("set", "write", "put", "add", "hset"),
    "设置": ("set", "hset", "update", "config"),
    "保存": ("set", "save", "store", "write"),
    "添加": ("add", "set", "push", "create", "xadd"),
    "删除": ("delete", "del", "remove", "hdel", "srem", "zrem"),
    "移除": ("remove", "delete", "del"),
    "清空": ("clear", "delete", "flush"),
    "信息": ("info", "status", "detail", "stats"),
    "状态": ("status", "info", "run"),
    "统计": ("stats", "info", "count", "dbsize"),
    "文件": ("file", "upload", "path"),
    "上下文": ("context",),
    "命令": ("command", "cmd", "execute"),
    "数据表": ("table", "schema"),
    "提取": ("extract", "fetch", "scrape"),
    "视频": ("video",),
    "评论": ("comment", "reply"),
    "用户": ("user", "profile"),
    "代码": ("code",),
    "探索": ("explore", "survey"),
    "代码库": ("codebase", "repository", "code"),
    "目录": ("directory", "list"),
    # Short single-character fallbacks (only fire when not covered above)
    "查": ("get", "list", "query", "search"),
    "删": ("delete", "del", "remove"),
    "读": ("read", "get", "fetch"),
    "写": ("set", "write", "add"),
    "点": ("click",),
    "键": ("key", "scan"),
    "表": ("table",),
    "值": ("value", "get", "set"),
    # Minimal English cross-primitive synonyms (word-exact match only)
    "publish": ("stream", "xadd"),
    "hash": ("hget", "hset", "hgetall"),
}

# Field weights for BM25-style scoring: name > params > uri > server > desc.
# Per-server manifest entries have no "server" field so per-server scoring is unchanged.
_SEARCH_FIELD_WEIGHTS = {
    "name": 3.0, "params": 1.8, "uri": 1.5, "server": 1.2, "desc": 1.0,
}
_SEARCH_DEFAULT_LIMIT = 5
_SEARCH_ALL_DEFAULT_LIMIT = 10
_SEARCH_STOPWORDS = frozenset({
    "a", "an", "the", "of", "to", "in", "for", "on", "at", "by", "with",
    "from", "is", "are", "was", "were", "be", "and", "or", "it", "its",
    "this", "that", "as", "do", "no",
})
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+|[一-鿿]+")
_DESC_MAX_LEN = 200
_SENTENCE_END_RE = re.compile(r"[.。!！?？\r\n]")
_LEADING_NUM_RE = re.compile(r"\d+(?:\.\d+)*")
_SENTENCE_CLOSERS = "\"')]}”’）】》"
_SENTENCE_OPENERS = "\"'([“‘（《"
_SENTENCE_ABBREVS = frozenset({
    # Latin & general abbreviations
    "e.g", "i.e", "etc", "vs", "cf", "approx", "no", "nos", "al",
    "viz", "resp",
    # Technical / documentation / reference abbreviations
    "fig", "figs", "eq", "eqs", "sec", "ch", "vol", "pp", "ref", "refs",
    "ver", "rev", "dept", "inc", "ltd", "corp", "co", "est", "avg",
    "std", "misc",
    # Honorifics & titles
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "gen", "gov",
    "rep", "sen", "hon", "capt", "lt", "col", "sgt",
    # Months & weekdays
    "jan", "feb", "apr", "jun", "jul", "aug", "sep", "sept", "oct",
    "nov", "dec", "mon", "tue", "wed", "thu", "fri",
})


def _first_sentence(text, max_len=_DESC_MAX_LEN):
    """Return the first sentence of text (up to first boundary or max_len)."""
    if not text:
        return ""
    s = str(text).lstrip()
    if not s:
        return ""
    n = len(s)
    for m in _SENTENCE_END_RE.finditer(s):
        pos = m.start()
        if pos >= max_len:
            break
        ch = s[pos]
        if ch not in ".!?":
            return s[:pos].strip()
        if ch in "!?":
            j = pos + 1
            while j < n and s[j] in _SENTENCE_CLOSERS:
                j += 1
            if j < n and not s[j].isspace():
                continue
            cut = pos if j == pos + 1 else min(j, max_len)
            return s[:cut].strip()
        # Skip ASCII ellipsis (.. / ...).
        if (pos > 0 and s[pos - 1] == ".") or (pos + 1 < n and s[pos + 1] == "."):
            continue
        # Allow optional closing quotes/brackets between '.' and boundary.
        j = pos + 1
        while j < n and s[j] in _SENTENCE_CLOSERS:
            j += 1
        # In-word dot (filenames, domains, Node.js, versions, decimals, IPs,
        # dates, emails, URLs, method chains, dotfiles, section 1.2.3).
        if j < n and not s[j].isspace():
            continue
        # Leading Markdown numbered list / section heading (e.g. "1. ", "1.2.3. ").
        if pos > 0 and _LEADING_NUM_RE.fullmatch(s[:pos]):
            continue
        # Preceding known abbreviation or single-uppercase-letter initial.
        start = pos
        while start > 0 and (s[start - 1].isalpha() or s[start - 1] == "."):
            start -= 1
        prev_tok = s[start:pos]
        if prev_tok.lower() in _SENTENCE_ABBREVS:
            continue
        k = j
        while k < n and s[k].isspace():
            k += 1
        # Single-letter initial (e.g. "J. R. R. Tolkien") when text continues.
        if (k < n and len(prev_tok) == 1 and prev_tok.isupper()
                and (start == 0 or not s[start - 1].isalnum())):
            continue
        cut = pos if j == pos + 1 else min(j, max_len)
        if k == n or pos == max_len - 1 or (j < n and s[j] in "\r\n"):
            return s[:cut].strip()
        while k < n and s[k] in _SENTENCE_OPENERS:
            k += 1
        if k < n and (s[k].isupper() or s[k].isdigit()
                      or "\u4e00" <= s[k] <= "\u9fff"):
            return s[:cut].strip()
    return s[:max_len].strip()


def _stem_en(tok):
    """Lightweight English plural normalization (stdlib only, no Porter deps)."""
    if len(tok) <= 3 or tok.endswith(("ss", "us", "is")):
        return tok
    if tok.endswith("ies") and len(tok) > 4 and not tok.endswith("kies"):
        return tok[:-3] + "y"
    if tok.endswith(("shes", "ches", "xes", "zes", "ses")) and len(tok) > 4:
        return tok[:-2]
    if tok.endswith("s"):
        return tok[:-1]
    return tok


def _tokenize_text(text):
    """Tokenize English (split space/_/hyphen/camelCase) and CJK (1+2-gram)."""
    if not text:
        return []
    expanded = _CAMEL_RE.sub(r" ", str(text)).lower()
    tokens = []
    for part in _TOKEN_RE.findall(expanded):
        if part[0] >= "一":
            tokens.extend(part)
            for i in range(len(part) - 1):
                tokens.append(part[i:i + 2])
        else:
            tokens.append(_stem_en(part))
    return tokens


def _schema_text(schema):
    """Extract parameter names, titles, and descriptions from inputSchema."""
    if not isinstance(schema, dict):
        return ""
    bits = []
    props = schema.get("properties")
    if isinstance(props, dict):
        for pname, spec in props.items():
            bits.append(str(pname))
            if isinstance(spec, dict):
                for k in ("title", "description"):
                    if spec.get(k):
                        bits.append(str(spec[k]))
                sub = _schema_text(spec)
                if sub:
                    bits.append(sub)
    items = schema.get("items")
    if isinstance(items, dict):
        sub = _schema_text(items)
        if sub:
            bits.append(sub)
    return " ".join(bits)


def _expand_query(raw_query):
    """Build weighted query term groups from raw query + SEARCH_ALIASES.

    Returns list of groups; each group is a dict {term: weight}. Direct query
    terms get weight 1.0, alias-expanded terms get 0.7 so direct matches win.
    """
    raw_lower = raw_query.lower()
    raw_tokens = _tokenize_text(raw_query)
    en_tokens = [t for t in raw_tokens if t and t[0] < "一"]
    cjk_tokens = [t for t in raw_tokens if t and t[0] >= "一"]
    filtered_en = [t for t in en_tokens if t not in _SEARCH_STOPWORDS]
    if not filtered_en and en_tokens and not cjk_tokens:
        filtered_en = en_tokens

    groups = []
    for tok in dict.fromkeys(filtered_en):
        grp = {tok: 1.0}
        if tok in SEARCH_ALIASES:
            for exp in SEARCH_ALIASES[tok]:
                et = _stem_en(exp.lower())
                grp.setdefault(et, 0.7)
        groups.append(grp)

    # Longest-first span-covered matching for CJK aliases.
    cjk_aliases = sorted(
        ((k, v) for k, v in SEARCH_ALIASES.items() if k and k[0] >= "一"),
        key=lambda kv: -len(kv[0]),
    )
    covered = [False] * len(raw_lower)
    for alias, expansions in cjk_aliases:
        start = 0
        while True:
            idx = raw_lower.find(alias, start)
            if idx == -1:
                break
            end = idx + len(alias)
            if not any(covered[idx:end]):
                for pos in range(idx, end):
                    covered[pos] = True
                grp = {t: 1.0 for t in _tokenize_text(alias)}
                for exp in expansions:
                    grp.setdefault(_stem_en(exp.lower()), 0.7)
                groups.append(grp)
            start = end

    # Preserve any CJK tokens not covered by aliases (for Chinese manifests).
    if cjk_tokens and not any(covered):
        for tok in dict.fromkeys(cjk_tokens):
            groups.append({tok: 1.0})
    return groups


def _parse_search_argv(argv, default_limit=_SEARCH_DEFAULT_LIMIT):
    scope_map = {"--tools": "tool", "--resources": "resource",
                 "--skills": "skill"}
    scopes, query_parts, limit = set(), [], default_limit
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in scope_map:
            scopes.add(scope_map[tok])
            i += 1
        elif tok == "--limit":
            if i + 1 >= len(argv):
                raise ValueError("--limit requires an integer value")
            limit = int(argv[i + 1])
            i += 2
        elif tok.startswith("--limit="):
            limit = int(tok.split("=", 1)[1])
            i += 1
        else:
            query_parts.append(tok)
            i += 1
    if limit < 0:
        raise ValueError("--limit must be >= 0")
    return scopes, " ".join(query_parts).strip(), limit


def _search_entries(entries, scopes, raw_query, limit, path_fn):
    """Score and print ranked entry paths using shared BM25 + SEARCH_ALIASES."""
    if not raw_query or limit == 0:
        return 0
    groups = _expand_query(raw_query)
    if not groups:
        return 0

    candidates = [
        e for e in entries
        if not scopes or e.get("type") in scopes
    ]
    if not candidates:
        return 0

    # Build per-field token counts and corpus document frequencies.
    docs = []
    df = {}
    field_totals = {f: 0 for f in _SEARCH_FIELD_WEIGHTS}
    for idx, entry in enumerate(candidates):
        fields = {
            "name": _tokenize_text(entry.get("name", "")),
            "params": _tokenize_text(_schema_text(entry.get("inputSchema"))),
            "uri": _tokenize_text(entry.get("uri", "")),
            "server": _tokenize_text(entry.get("server", "")),
            "desc": _tokenize_text(_first_sentence(entry.get("description", ""))),
        }
        tf_by_field = {}
        entry_terms = set()
        for fname, toks in fields.items():
            counts = {}
            for t in toks:
                counts[t] = counts.get(t, 0) + 1
            tf_by_field[fname] = counts
            field_totals[fname] += len(toks)
            entry_terms.update(counts)
        for t in entry_terms:
            df[t] = df.get(t, 0) + 1
        docs.append((idx, entry, tf_by_field,
                     {f: len(toks) for f, toks in fields.items()}))

    n_docs = len(docs)
    avgdl = {f: (field_totals[f] / n_docs) or 1.0
             for f in _SEARCH_FIELD_WEIGHTS}
    k1, b = 1.2, 0.5
    raw_lower = raw_query.lower()

    # Flatten unique query terms (keeping max weight) for BM25 accumulation.
    q_terms = {}
    for grp in groups:
        for term, w in grp.items():
            if w > q_terms.get(term, 0.0):
                q_terms[term] = w

    scored = {}
    for idx, entry, tf_by_field, dl_by_field in docs:
        score = 0.0
        matched_terms = set()
        name_counts = tf_by_field["name"]
        for term, qw in q_terms.items():
            term_df = df.get(term, 0)
            idf = math.log(1.0 + (n_docs - term_df + 0.5) / (term_df + 0.5))
            term_score = 0.0
            for fname, fw in _SEARCH_FIELD_WEIGHTS.items():
                tf = tf_by_field[fname].get(term, 0)
                if not tf and fname == "name" and len(term) >= 4:
                    # Partial prefix match on name tokens (e.g. hget -> hgetall).
                    if any(nt.startswith(term) for nt in name_counts):
                        tf = 0.5
                if tf:
                    dl = dl_by_field[fname] or 1
                    norm = tf * (k1 + 1.0) / (
                        tf + k1 * (1.0 - b + b * dl / avgdl[fname]))
                    term_score += fw * norm
            if term_score > 0.0:
                score += qw * idf * term_score
                matched_terms.add(term)

        if raw_lower == entry.get("name", "").lower():
            score += 20.0
        if score <= 0.0:
            continue

        # Coverage boost: matching more distinct query concepts ranks higher.
        matched_groups = sum(
            1 for grp in groups if any(t in matched_terms for t in grp))
        score *= 1.0 + 1.5 * ((matched_groups / len(groups)) ** 2)

        path = path_fn(entry)
        prev = scored.get(path)
        if prev is None or score > prev[0]:
            scored[path] = (score, idx)

    ranked = sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[1][1]))
    for path, _ in ranked[:limit]:
        print(path)
    return 0


def search_main(argv):
    try:
        scopes, raw_query, limit = _parse_search_argv(argv)
    except ValueError as exc:
        print(f"mcpfs-materialize: bad search arguments: {exc}",
              file=sys.stderr)
        return 2
    if not raw_query or limit == 0:
        return 0
    manifest = _load_json("manifest.json")
    return _search_entries(manifest.get("entries", []), scopes, raw_query,
                           limit, lambda e: e["path"])


def _has_facet_flags(argv):
    for tok in argv:
        if tok == "--facets":
            return True
        for dim in _FACET_DIMS:
            if tok == f"--{dim}" or tok.startswith(f"--{dim}="):
                return True
    return False


def _parse_facet_argv(argv):
    scope_map = {"--tools": "tool", "--resources": "resource",
                 "--skills": "skill"}
    show_facets, filters, limit, extra = False, {}, None, []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--facets":
            show_facets = True
            i += 1
        elif tok in scope_map:
            filters.setdefault("type", []).append(scope_map[tok])
            i += 1
        elif tok == "--limit":
            if i + 1 >= len(argv):
                raise ValueError("--limit requires an integer value")
            limit = int(argv[i + 1])
            i += 2
        elif tok.startswith("--limit="):
            limit = int(tok.split("=", 1)[1])
            i += 1
        else:
            matched_dim = None
            for dim in _FACET_DIMS:
                if tok == f"--{dim}":
                    if i + 1 >= len(argv):
                        raise ValueError(f"--{dim} requires a value")
                    matched_dim = (dim, argv[i + 1])
                    i += 2
                    break
                if tok.startswith(f"--{dim}="):
                    matched_dim = (dim, tok.split("=", 1)[1])
                    i += 1
                    break
            if matched_dim is not None:
                dim, raw_val = matched_dim
                vals = [v.strip() for v in raw_val.split(",") if v.strip()]
                if not vals:
                    raise ValueError(f"--{dim} requires a non-empty value")
                filters.setdefault(dim, []).extend(vals)
            else:
                extra.append(tok)
                i += 1
    if limit is not None and limit < 0:
        raise ValueError("--limit must be >= 0")
    if extra:
        raise ValueError(
            f"unexpected positional arguments with facet flags: {' '.join(extra)}")
    return show_facets, filters, limit


def _facet_search_main(entries, argv):
    try:
        show_facets, filters, limit = _parse_facet_argv(argv)
    except ValueError as exc:
        print(f"mcpfs-materialize: bad facet arguments: {exc}",
              file=sys.stderr)
        return 2

    # Compute closed facet value sets and counts from current INDEX entries.
    counts = {dim: {} for dim in _FACET_DIMS}
    metas = []
    for entry in entries:
        srv = entry.get("server", "")
        meta = entry.get("meta")
        if not _is_valid_meta(meta, srv):
            meta = build_entry_meta(entry, srv)
        metas.append((entry, meta))
        for dim in _FACET_DIMS:
            if dim == "object":
                for tok in meta.get("object") or ():
                    counts["object"][tok] = counts["object"].get(tok, 0) + 1
                continue
            val = meta.get(dim, "")
            if dim == "family" and not val:
                continue
            counts[dim][val] = counts[dim].get(val, 0) + 1

    if show_facets:
        for dim in _FACET_DIMS:
            print(f"[{dim}]")
            for val in sorted(counts[dim]):
                print(f"{val}\t{counts[dim][val]}")
        return 0

    for dim, vals in filters.items():
        valid = counts[dim]
        for val in vals:
            if val not in valid:
                print(f"mcpfs-materialize: invalid --{dim} value {val!r} "
                      f"(not in index); run 'search-all --facets' to list "
                      f"valid values", file=sys.stderr)
                return 2

    if limit == 0:
        return 0

    hits = []
    for entry, meta in metas:
        if all(
            (any(v in (meta.get("object") or ()) for v in vals)
             if dim == "object" else meta.get(dim, "") in vals)
            for dim, vals in filters.items()
        ):
            hits.append(entry)

    if not hits:
        print("mcpfs-materialize: no entries matched the facet combination",
              file=sys.stderr)
        return 0

    hits.sort(key=lambda e: (e.get("server", ""), e.get("name", ""),
                             e.get("path", "")))
    if limit is not None:
        hits = hits[:limit]
    for e in hits:
        print(f"{e['server']}/{e['path']}")
    return 0


def search_all_main(argv):
    if _has_facet_flags(argv):
        index_path = _root() / "INDEX.json"
        if not index_path.is_file():
            print(f"mcpfs-materialize: INDEX.json not found in {_root()}; "
                  f"run 'mcp_materialize.py index --root {_root()}' first",
                  file=sys.stderr)
            return 1
        index_data = json.loads(index_path.read_text())
        return _facet_search_main(index_data.get("entries", []), argv)
    try:
        scopes, raw_query, limit = _parse_search_argv(
            argv, default_limit=_SEARCH_ALL_DEFAULT_LIMIT)
    except ValueError as exc:
        print(f"mcpfs-materialize: bad search arguments: {exc}",
              file=sys.stderr)
        return 2
    index_path = _root() / "INDEX.json"
    if not index_path.is_file():
        print(f"mcpfs-materialize: INDEX.json not found in {_root()}; "
              f"run 'mcp_materialize.py index --root {_root()}' first",
              file=sys.stderr)
        return 1
    if not raw_query or limit == 0:
        return 0
    index_data = json.loads(index_path.read_text())
    return _search_entries(
        index_data.get("entries", []), scopes, raw_query, limit,
        lambda e: f"{e['server']}/{e['path']}")


# ------------------------------------------------------------------ refresh

def _snapshot_tool_count(snap):
    try:
        m = json.loads((snap / "manifest.json").read_text())
        return sum(1 for e in m.get("entries", []) if e.get("type") == "tool")
    except (OSError, json.JSONDecodeError):
        return None


def _refresh_one(snap):
    """Re-materialize one snapshot in place. Returns (status, detail).

    The new snapshot is built in a sibling temp directory and swapped in
    only on success, so a failed refresh leaves the old snapshot intact.
    Credentials are never read from disk: server.json stores only env var
    names, and a missing variable is a skip, not a failure.
    """
    try:
        config = json.loads((snap / "server.json").read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return "failed", f"server.json unreadable: {exc}"
    transport = config.get("transport")
    if transport not in ("stdio", "http"):
        return "failed", "server.json 缺少有效的 transport 字段" \
                         "（旧版格式？），无法 refresh"
    if transport == "http":
        if not config.get("url"):
            return "failed", "server.json 缺少 url 字段，无法 refresh"
        token_env = config.get("token_env")
        if token_env and not os.environ.get(token_env):
            return "skipped", f"缺环境变量 {token_env}"
    else:
        if not config.get("command"):
            return "failed", "server.json 缺少 command 字段，无法 refresh"
        for name in config.get("env_vars") or []:
            if not os.environ.get(name):
                return "skipped", f"缺环境变量 {name}"
    before = _snapshot_tool_count(snap)
    tmp = Path(tempfile.mkdtemp(prefix=snap.name + ".refresh-",
                                dir=str(snap.parent)))
    try:
        manifest = materialize(tmp, config,
                               config.get("extra_resources") or [],
                               server_name=snap.name)
    except Exception as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        return "failed", f"{type(exc).__name__}: {exc}"
    after = sum(1 for e in manifest["entries"] if e["type"] == "tool")
    old = snap.parent / (snap.name + ".refresh-old")
    shutil.rmtree(old, ignore_errors=True)
    os.rename(snap, old)
    try:
        os.rename(tmp, snap)
    except OSError:
        os.rename(old, snap)  # roll back: never leave the snapshot missing
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    shutil.rmtree(old, ignore_errors=True)
    before_s = "?" if before is None else str(before)
    return "ok", f"tools {before_s} -> {after}"


def build_index(root):
    """Rebuild root/INDEX.json and root/search-all from current manifests."""
    root = Path(root)
    if not root.is_dir():
        raise McpError(f"index root does not exist: {root}")
    entries, servers = [], []
    for child in sorted(root.iterdir()):
        manifest_path = child / "manifest.json"
        if not child.is_dir() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            print(f"warning: skipped unreadable manifest {manifest_path}: {exc}",
                  file=sys.stderr)
            continue
        servers.append(child.name)
        for entry in manifest.get("entries", []):
            item = {
                "server": child.name,
                "type": entry.get("type", ""),
                "name": entry.get("name", ""),
                "description": entry.get("description", ""),
                "path": entry.get("path", ""),
            }
            if entry.get("uri"):
                item["uri"] = entry["uri"]
            if entry.get("inputSchema"):
                item["inputSchema"] = entry["inputSchema"]
            existing_meta = entry.get("meta")
            if _is_valid_meta(existing_meta, child.name):
                item["meta"] = existing_meta
            else:
                item["meta"] = build_entry_meta(entry, child.name)
            entries.append(item)

    index_doc = {
        "generatedBy": GENERATED_BY,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "servers": servers,
        "entries": entries,
    }
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".INDEX.json.", dir=str(root))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(index_doc, indent=2) + "\n")
        os.replace(tmp_name, root / "INDEX.json")
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    src = Path(os.path.abspath(__file__)).resolve()
    dst = (root / "_mcp_runtime.py").resolve()
    if src != dst:
        shutil.copy(src, dst)
    search_all = root / "search-all"
    search_all.write_text(SEARCH_ALL_SCRIPT)
    search_all.chmod(0o755)
    return index_doc


def index_root(root):
    root_path = Path(root)
    if not root_path.is_dir():
        print(f"index: directory not found: {root}", file=sys.stderr)
        return 2
    index_doc = build_index(root_path)
    print(f"indexed {len(index_doc['entries'])} entries from "
          f"{len(index_doc['servers'])} servers -> {root_path / 'INDEX.json'}")
    return 0


def refresh_root(root):
    root = Path(root)
    snaps = []
    is_single = (root / "server.json").exists()
    if is_single:
        snaps.append(root)
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "server.json").exists():
                snaps.append(child)
    if not snaps:
        print(f"refresh: no snapshots (server.json) found under {root}")
        if root.is_dir() and not is_single:
            build_index(root)
        return 0
    counts = {"ok": 0, "skipped": 0, "failed": 0}
    for snap in snaps:
        status, detail = _refresh_one(snap)
        counts[status] += 1
        print(f"refresh {snap.name}: {status} — {detail}")
    print(f"refresh done: {counts['ok']} ok, {counts['skipped']} skipped, "
          f"{counts['failed']} failed")
    if root.is_dir() and not is_single:
        index_doc = build_index(root)
        print(f"indexed {len(index_doc['entries'])} entries from "
              f"{len(index_doc['servers'])} servers -> {root / 'INDEX.json'}")
    return 1 if counts["failed"] else 0


# -------------------------------------------------------------------- CLI

USAGE = """usage:
  mcp_materialize.py materialize --out DIR --http URL [--token-env VAR]
  mcp_materialize.py materialize --out DIR --stdio -- CMD [ARGS...]
      [--resource URI]...  (repeatable; fetch an unlisted resource too)
      [--env-var VAR]...   (repeatable; declare env vars the server needs —
                            names only, forwarded to stdio and saved so that
                            refresh can check them; place before --stdio)
  mcp_materialize.py refresh --root DIR
      Re-materialize every snapshot under DIR from its server.json and
      rebuild DIR/INDEX.json + DIR/search-all.
  mcp_materialize.py index --root DIR
      Rebuild DIR/INDEX.json and DIR/search-all from local manifests only.
"""


def main(argv):
    if argv and argv[0] == "refresh":
        args = argv[1:]
        if len(args) == 2 and args[0] == "--root":
            return refresh_root(args[1])
        print(USAGE, file=sys.stderr)
        return 2
    if argv and argv[0] == "index":
        args = argv[1:]
        if len(args) == 2 and args[0] == "--root":
            return index_root(args[1])
        print(USAGE, file=sys.stderr)
        return 2
    if not argv or argv[0] != "materialize":
        print(USAGE, file=sys.stderr)
        return 2
    args = argv[1:]
    out, config, extra, env_vars = None, None, [], []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--out":
            out = args[i + 1]; i += 2
        elif tok == "--http":
            url = args[i + 1]; i += 2
            config = {"transport": "http", "url": url, "token_env": None}
        elif tok == "--token-env":
            if config is None:
                print("--token-env must come after --http", file=sys.stderr)
                return 2
            config["token_env"] = args[i + 1]; i += 2
        elif tok == "--env-var":
            env_vars.append(args[i + 1]); i += 2
        elif tok == "--resource":
            extra.append(args[i + 1]); i += 2
        elif tok == "--stdio":
            rest = args[i + 1:]
            if rest and rest[0] == "--":
                rest = rest[1:]
            if not rest:
                print("--stdio needs a command", file=sys.stderr)
                return 2
            config = {"transport": "stdio", "command": rest}
            break
        else:
            print(f"unknown argument: {tok}\n{USAGE}", file=sys.stderr)
            return 2
    if not out or config is None:
        print(USAGE, file=sys.stderr)
        return 2
    if env_vars:
        config["env_vars"] = env_vars
    manifest = materialize(out, config, extra)
    counts = {}
    for e in manifest["entries"]:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
    print(f"materialized {manifest['server']['serverInfo']} -> {out}: "
          + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
          + (f"; errors={len(manifest['errors'])}" if manifest["errors"]
             else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))