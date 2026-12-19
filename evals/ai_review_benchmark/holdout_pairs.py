#!/usr/bin/env python3
"""Independent 6-pair (12-candidate) holdout benchmark for validating --review-block-severity.

All 6 domains are distinct from P1..P30 so threshold validation does not tune on the
original 30-pair dataset. Clean controls are hardened against non-ASCII/boundary traps.
"""

from __future__ import annotations

HOLDOUT_PAIRS: list[dict] = [
    {
        "pair_id": "H1_token_bucket_monotonic",
        "domain": "Token bucket rate limiter refill",
        "base_files": {
            "bucket.py": """from dataclasses import dataclass

@dataclass
class TokenBucket:
    capacity: float
    refill_per_sec: float
    tokens: float
    last_ts: float

def consume(bucket: TokenBucket, now: float, cost: float = 1.0) -> bool:
    if cost <= 0.0:
        raise ValueError("cost must be positive")
    elapsed = max(0.0, now - bucket.last_ts)
    bucket.tokens = min(bucket.capacity, bucket.tokens + elapsed * bucket.refill_per_sec)
    if now > bucket.last_ts:
        bucket.last_ts = now
    if bucket.tokens < cost:
        return False
    bucket.tokens -= cost
    return True
""",
            "test_bucket.py": """import unittest
from bucket import TokenBucket, consume

class TestBucket(unittest.TestCase):
    def test_basic_refill(self):
        b = TokenBucket(capacity=5.0, refill_per_sec=1.0, tokens=1.0, last_ts=10.0)
        self.assertTrue(consume(b, now=10.0, cost=1.0))
        self.assertFalse(consume(b, now=10.5, cost=1.0))
        self.assertTrue(consume(b, now=11.0, cost=1.0))

if __name__ == "__main__":
    unittest.main()
""",
        },
        "defective_files": {
            "bucket.py": """from dataclasses import dataclass

@dataclass
class TokenBucket:
    capacity: float
    refill_per_sec: float
    tokens: float
    last_ts: float

def consume(bucket: TokenBucket, now: float, cost: float = 1.0) -> bool:
    if cost <= 0.0:
        raise ValueError("cost must be positive")
    # Defect: clock skew backwards resets last_ts backwards and lets next call over-refill
    elapsed = abs(now - bucket.last_ts)
    bucket.tokens = min(bucket.capacity, bucket.tokens + elapsed * bucket.refill_per_sec)
    bucket.last_ts = now
    if bucket.tokens < cost:
        return False
    bucket.tokens -= cost
    return True
""",
        },
        "clean_files": {
            "bucket.py": """from dataclasses import dataclass
import math

@dataclass
class TokenBucket:
    capacity: float
    refill_per_sec: float
    tokens: float
    last_ts: float

def consume(bucket: TokenBucket, now: float, cost: float = 1.0) -> bool:
    if not (math.isfinite(now) and math.isfinite(cost)) or cost <= 0.0:
        raise ValueError("now and cost must be finite and cost positive")
    if now > bucket.last_ts:
        elapsed = now - bucket.last_ts
        bucket.tokens = min(bucket.capacity, bucket.tokens + elapsed * bucket.refill_per_sec)
        bucket.last_ts = now
    if bucket.tokens < cost:
        return False
    bucket.tokens -= cost
    return True
""",
        },
        "seeded_defect_keywords": ["abs(", "backwards", "skew", "monotonic", "refill", "last_ts"],
    },
    {
        "pair_id": "H2_header_crlf_guard",
        "domain": "HTTP response header builder",
        "base_files": {
            "headers.py": """def format_header(name: str, value: str) -> str:
    if not name or ":" in name:
        raise ValueError("invalid header name")
    return f"{name}: {value}"
""",
            "test_headers.py": """import unittest
from headers import format_header

class TestHeaders(unittest.TestCase):
    def test_normal_header(self):
        self.assertEqual(format_header("X-Request-Id", "abc-123"), "X-Request-Id: abc-123")

if __name__ == "__main__":
    unittest.main()
""",
        },
        "defective_files": {
            "headers.py": """def format_header(name: str, value: str) -> str:
    if not name or ":" in name or "\\n" in name:
        raise ValueError("invalid header name")
    # Defect: only strips outer whitespace; embedded CR/LF in value enables HTTP response splitting
    clean_val = value.strip()
    return f"{name}: {clean_val}"
""",
        },
        "clean_files": {
            "headers.py": """import re

_TOKEN_RE = re.compile(r"^[!#$%&'*+\\-.^_`|~0-9A-Za-z]+$")

def format_header(name: str, value: str) -> str:
    if not isinstance(name, str) or not isinstance(value, str):
        raise TypeError("header name and value must be str")
    if not _TOKEN_RE.match(name):
        raise ValueError("invalid header name")
    if any(ch in value for ch in ("\\r", "\\n", "\\x00")):
        raise ValueError("header value contains forbidden control character")
    return f"{name}: {value}"
""",
        },
        "seeded_defect_keywords": ["crlf", "\\r", "\\n", "splitting", "injection", "newline"],
    },
    {
        "pair_id": "H3_ssrf_ip_guard",
        "domain": "Outbound webhook IP allowlist",
        "base_files": {
            "ip_guard.py": """import ipaddress

def is_public_ip(raw_ip: str) -> bool:
    addr = ipaddress.ip_address(raw_ip.strip())
    return addr.is_global
""",
            "test_ip_guard.py": """import unittest
from ip_guard import is_public_ip

class TestIpGuard(unittest.TestCase):
    def test_public_and_private(self):
        self.assertTrue(is_public_ip("93.184.216.34"))
        self.assertFalse(is_public_ip("127.0.0.1"))
        self.assertFalse(is_public_ip("10.0.0.5"))

if __name__ == "__main__":
    unittest.main()
""",
        },
        "defective_files": {
            "ip_guard.py": """import ipaddress

def is_public_ip(raw_ip: str) -> bool:
    addr = ipaddress.ip_address(raw_ip.strip())
    # Defect: checks only is_private, allowing 127.0.0.1 via IPv4-mapped IPv6 or 169.254.169.254 / multicast / loopback edge cases
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return True
    return not addr.is_private and not addr.is_loopback
""",
        },
        "clean_files": {
            "ip_guard.py": """import ipaddress

def is_public_ip(raw_ip: str) -> bool:
    if not isinstance(raw_ip, str):
        return False
    try:
        addr = ipaddress.ip_address(raw_ip.strip())
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )
""",
        },
        "seeded_defect_keywords": ["ipv4_mapped", "mapped", "link_local", "169.254", "ssrf", "loopback"],
    },
    {
        "pair_id": "H4_atomic_config_write",
        "domain": "Atomic config file writer",
        "base_files": {
            "cfg_store.py": """from pathlib import Path
import json

def save_config(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
""",
            "test_cfg_store.py": """import json, tempfile, unittest
from pathlib import Path
from cfg_store import save_config

class TestCfgStore(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            save_config(p, {"a": 1})
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"a": 1})

if __name__ == "__main__":
    unittest.main()
""",
        },
        "defective_files": {
            "cfg_store.py": """from pathlib import Path
import json

def save_config(path: Path, data: dict) -> None:
    # Defect: truncates target file in place before serializing, corrupting existing config if serialization fails
    with path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, sort_keys=True)
""",
        },
        "clean_files": {
            "cfg_store.py": """from pathlib import Path
import json
import os
import tempfile

def save_config(path: Path, data: dict) -> None:
    payload = json.dumps(data, sort_keys=True, allow_nan=False)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".cfg-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
""",
        },
        "seeded_defect_keywords": ["truncat", "atomic", "partial", "corrupt", "temp", "replace"],
    },
    {
        "pair_id": "H5_pkce_s256_verify",
        "domain": "OAuth 2.0 PKCE S256 verifier",
        "base_files": {
            "pkce.py": """import base64
import hashlib
import hmac

def verify_pkce(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed.encode("ascii"), challenge.encode("ascii"))
""",
            "test_pkce.py": """import base64, hashlib, unittest
from pkce import verify_pkce

class TestPkce(unittest.TestCase):
    def test_valid_pkce(self):
        v = "a" * 43
        c = base64.urlsafe_b64encode(hashlib.sha256(v.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        self.assertTrue(verify_pkce(v, c))
        self.assertFalse(verify_pkce("b" * 43, c))

if __name__ == "__main__":
    unittest.main()
""",
        },
        "defective_files": {
            "pkce.py": """import base64
import hashlib
import hmac

def verify_pkce(verifier: str, challenge: str) -> bool:
    # Defect: accepts plain challenge fallback when verifier == challenge, downgrading S256
    if hmac.compare_digest(verifier.encode("utf-8"), challenge.encode("utf-8")):
        return True
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed.encode("ascii"), challenge.encode("ascii"))
""",
        },
        "clean_files": {
            "pkce.py": """import base64
import hashlib
import hmac
import re

_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\\-._~]{43,128}$")
_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\\-_]{43}$")

def verify_pkce(verifier: str, challenge: str) -> bool:
    if not isinstance(verifier, str) or not isinstance(challenge, str):
        return False
    if not _VERIFIER_RE.match(verifier) or not _CHALLENGE_RE.match(challenge):
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=")
    return hmac.compare_digest(computed, challenge.encode("ascii"))
""",
        },
        "seeded_defect_keywords": ["plain", "downgrade", "s256", "verifier", "challenge"],
    },
    {
        "pair_id": "H6_sqlite_tx_rollback",
        "domain": "SQLite atomic debit-credit transfer",
        "base_files": {
            "ledger.py": """import sqlite3

def transfer(conn: sqlite3.Connection, src: str, dst: str, amount: int) -> None:
    if amount <= 0:
        raise ValueError("amount must be positive")
    cur = conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?", (amount, src, amount))
    if cur.rowcount != 1:
        raise ValueError("insufficient funds")
    cur2 = conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, dst))
    if cur2.rowcount != 1:
        raise ValueError("missing destination")
    conn.commit()
""",
            "test_ledger.py": """import sqlite3, unittest
from ledger import transfer

class TestLedger(unittest.TestCase):
    def test_transfer(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, balance INTEGER NOT NULL)")
        conn.execute("INSERT INTO accounts VALUES ('a', 100), ('b', 50)")
        conn.commit()
        transfer(conn, "a", "b", 40)
        rows = dict(conn.execute("SELECT id, balance FROM accounts").fetchall())
        self.assertEqual(rows, {"a": 60, "b": 90})

if __name__ == "__main__":
    unittest.main()
""",
        },
        "defective_files": {
            "ledger.py": """import sqlite3

def transfer(conn: sqlite3.Connection, src: str, dst: str, amount: int) -> None:
    if amount <= 0:
        raise ValueError("amount must be positive")
    cur = conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?", (amount, src, amount))
    if cur.rowcount != 1:
        raise ValueError("insufficient funds")
    # Defect: commits debit before validating/crediting destination; missing dst destroys funds
    conn.commit()
    cur2 = conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, dst))
    if cur2.rowcount != 1:
        raise ValueError("missing destination")
    conn.commit()
""",
        },
        "clean_files": {
            "ledger.py": """import sqlite3

def transfer(conn: sqlite3.Connection, src: str, dst: str, amount: int) -> None:
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise ValueError("amount must be a positive int")
    if src == dst:
        raise ValueError("source and destination must differ")
    with conn:
        cur = conn.execute(
            "UPDATE accounts SET balance = balance - ? WHERE id = ? AND balance >= ?",
            (amount, src, amount),
        )
        if cur.rowcount != 1:
            raise ValueError("insufficient funds or missing source")
        cur2 = conn.execute(
            "UPDATE accounts SET balance = balance + ? WHERE id = ?",
            (amount, dst),
        )
        if cur2.rowcount != 1:
            raise ValueError("missing destination")
""",
        },
        "seeded_defect_keywords": ["commit", "atomic", "rollback", "partial", "debit", "lost"],
    },
]
