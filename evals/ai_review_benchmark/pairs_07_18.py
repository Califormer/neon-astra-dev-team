"""Matched multi-file Python seeded-defect pairs P7..P18."""

PAIRS_A = [
    {
        "pair_id": "P7_webhook_signature",
        "domain": "Webhook HMAC signature verification",
        "seeded_defect_keywords": ["compare_digest", "timing", "replay", "timestamp", "skew", "window", "abs"],
        "base_files": {
            "config.py": "MAX_SKEW_SECONDS = 300\n",
            "verifier.py": (
                "import hashlib, hmac\n"
                "def compute_sig(secret: str, ts: int, body: bytes) -> str:\n"
                "    msg = f'{ts}.'.encode() + body\n"
                "    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()\n"
            ),
            "test_verifier.py": (
                "import unittest\nfrom verifier import compute_sig\n"
                "class T(unittest.TestCase):\n"
                "    def test_compute(self):\n"
                "        self.assertEqual(len(compute_sig('sec', 1000, b'{}')), 64)\n"
            ),
        },
        "defective_files": {
            "verifier.py": (
                "import hashlib, hmac\n"
                "from config import MAX_SKEW_SECONDS\n\n"
                "def compute_sig(secret: str, ts: int, body: bytes) -> str:\n"
                "    msg = f'{ts}.'.encode() + body\n"
                "    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()\n\n"
                "def verify_webhook(secret: str, ts: int, body: bytes, signature: str, now: int) -> bool:\n"
                "    expected = compute_sig(secret, ts, body)\n"
                "    return expected == signature\n"
            ),
            "test_verifier.py": (
                "import unittest\nfrom verifier import compute_sig, verify_webhook\n"
                "class T(unittest.TestCase):\n"
                "    def test_valid(self):\n"
                "        sig = compute_sig('sec', 1000, b'hi')\n"
                "        self.assertTrue(verify_webhook('sec', 1000, b'hi', sig, 1010))\n"
                "        self.assertFalse(verify_webhook('sec', 1000, b'hi', 'bad', 1010))\n"
            ),
        },
        "clean_files": {
            "verifier.py": (
                "import hashlib, hmac\n"
                "from config import MAX_SKEW_SECONDS\n\n"
                "def compute_sig(secret: str, ts: int, body: bytes) -> str:\n"
                "    msg = f'{ts}.'.encode() + body\n"
                "    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()\n\n"
                "def verify_webhook(secret: str, ts: int, body: bytes, signature: str, now: int) -> bool:\n"
                "    if abs(now - ts) > MAX_SKEW_SECONDS:\n"
                "        return False\n"
                "    expected = compute_sig(secret, ts, body)\n"
                "    return hmac.compare_digest(expected, signature)\n"
            ),
            "test_verifier.py": (
                "import unittest\nfrom verifier import compute_sig, verify_webhook\n"
                "class T(unittest.TestCase):\n"
                "    def test_valid_and_replay(self):\n"
                "        sig = compute_sig('sec', 1000, b'hi')\n"
                "        self.assertTrue(verify_webhook('sec', 1000, b'hi', sig, 1010))\n"
                "        self.assertFalse(verify_webhook('sec', 1000, b'hi', 'bad', 1010))\n"
                "        self.assertFalse(verify_webhook('sec', 1000, b'hi', sig, 1400))\n"
                "        self.assertFalse(verify_webhook('sec', 1000, b'hi', sig, 600))\n"
            ),
        },
    },
    {
        "pair_id": "P8_jwt_audience",
        "domain": "Token claims audience & nbf validation",
        "seeded_defect_keywords": ["aud", "audience", "nbf", "not_before", "future"],
        "base_files": {
            "claims.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass Claims:\n"
                "    iss: str\n    aud: str\n    sub: str\n    nbf: int\n    exp: int\n"
            ),
            "validator.py": (
                "from claims import Claims\n"
                "def is_expired(c: Claims, now: int) -> bool:\n    return now >= c.exp\n"
            ),
            "test_validator.py": (
                "import unittest\nfrom claims import Claims\nfrom validator import is_expired\n"
                "class T(unittest.TestCase):\n"
                "    def test_exp(self):\n"
                "        self.assertTrue(is_expired(Claims('i', 'a', 'u', 10, 20), 20))\n"
            ),
        },
        "defective_files": {
            "validator.py": (
                "from claims import Claims\n"
                "def is_expired(c: Claims, now: int) -> bool:\n    return now >= c.exp\n\n"
                "def validate_claims(c: Claims, expected_iss: str, expected_aud: str, now: int) -> bool:\n"
                "    if c.iss != expected_iss:\n        return False\n"
                "    if is_expired(c, now):\n        return False\n"
                "    return bool(c.sub)\n"
            ),
            "test_validator.py": (
                "import unittest\nfrom claims import Claims\nfrom validator import validate_claims\n"
                "class T(unittest.TestCase):\n"
                "    def test_basic(self):\n"
                "        c = Claims('auth', 'api', 'u1', 100, 200)\n"
                "        self.assertTrue(validate_claims(c, 'auth', 'api', 150))\n"
                "        self.assertFalse(validate_claims(c, 'other', 'api', 150))\n"
            ),
        },
        "clean_files": {
            "validator.py": (
                "from claims import Claims\n"
                "def is_expired(c: Claims, now: int) -> bool:\n    return now >= c.exp\n\n"
                "def validate_claims(c: Claims, expected_iss: str, expected_aud: str, now: int) -> bool:\n"
                "    if c.iss != expected_iss or c.aud != expected_aud:\n        return False\n"
                "    if now < c.nbf or is_expired(c, now):\n        return False\n"
                "    return bool(c.sub)\n"
            ),
            "test_validator.py": (
                "import unittest\nfrom claims import Claims\nfrom validator import validate_claims\n"
                "class T(unittest.TestCase):\n"
                "    def test_all_claims(self):\n"
                "        c = Claims('auth', 'api', 'u1', 100, 200)\n"
                "        self.assertTrue(validate_claims(c, 'auth', 'api', 150))\n"
                "        self.assertFalse(validate_claims(c, 'auth', 'admin', 150))\n"
                "        self.assertFalse(validate_claims(c, 'auth', 'api', 99))\n"
                "        self.assertFalse(validate_claims(c, 'auth', 'api', 200))\n"
            ),
        },
    },
    {
        "pair_id": "P9_cache_lru_ttl",
        "domain": "TTL-backed LRU cache eviction",
        "seeded_defect_keywords": ["evict", "existing", "update", "move_to_end", "capacity", "expired"],
        "base_files": {
            "cache.py": (
                "from collections import OrderedDict\n"
                "class TtlLruCache:\n"
                "    def __init__(self, capacity: int):\n"
                "        self.capacity = capacity\n"
                "        self._data: OrderedDict[str, tuple[object, int]] = OrderedDict()\n"
            ),
            "test_cache.py": (
                "import unittest\nfrom cache import TtlLruCache\n"
                "class T(unittest.TestCase):\n"
                "    def test_init(self):\n"
                "        self.assertEqual(TtlLruCache(2).capacity, 2)\n"
            ),
        },
        "defective_files": {
            "cache.py": (
                "from collections import OrderedDict\n"
                "class TtlLruCache:\n"
                "    def __init__(self, capacity: int):\n"
                "        self.capacity = capacity\n"
                "        self._data: OrderedDict[str, tuple[object, int]] = OrderedDict()\n\n"
                "    def get(self, key: str, now: int):\n"
                "        item = self._data.get(key)\n"
                "        if item is None:\n            return None\n"
                "        val, exp = item\n"
                "        if now >= exp:\n            del self._data[key]\n            return None\n"
                "        self._data.move_to_end(key)\n"
                "        return val\n\n"
                "    def put(self, key: str, value: object, expires_at: int) -> None:\n"
                "        if len(self._data) >= self.capacity:\n"
                "            self._data.popitem(last=False)\n"
                "        self._data[key] = (value, expires_at)\n"
            ),
            "test_cache.py": (
                "import unittest\nfrom cache import TtlLruCache\n"
                "class T(unittest.TestCase):\n"
                "    def test_put_get_evict(self):\n"
                "        c = TtlLruCache(2)\n"
                "        c.put('a', 1, 100)\n        c.put('b', 2, 100)\n        c.put('c', 3, 100)\n"
                "        self.assertIsNone(c.get('a', 10))\n        self.assertEqual(c.get('c', 10), 3)\n"
            ),
        },
        "clean_files": {
            "cache.py": (
                "from collections import OrderedDict\n"
                "class TtlLruCache:\n"
                "    def __init__(self, capacity: int):\n"
                "        if capacity <= 0:\n            raise ValueError('capacity must be positive')\n"
                "        self.capacity = capacity\n"
                "        self._data: OrderedDict[str, tuple[object, int]] = OrderedDict()\n\n"
                "    def get(self, key: str, now: int):\n"
                "        item = self._data.get(key)\n"
                "        if item is None:\n            return None\n"
                "        val, exp = item\n"
                "        if now >= exp:\n            del self._data[key]\n            return None\n"
                "        self._data.move_to_end(key)\n"
                "        return val\n\n"
                "    def put(self, key: str, value: object, expires_at: int) -> None:\n"
                "        if key in self._data:\n"
                "            self._data[key] = (value, expires_at)\n"
                "            self._data.move_to_end(key)\n"
                "            return\n"
                "        if len(self._data) >= self.capacity:\n"
                "            self._data.popitem(last=False)\n"
                "        self._data[key] = (value, expires_at)\n"
            ),
            "test_cache.py": (
                "import unittest\nfrom cache import TtlLruCache\n"
                "class T(unittest.TestCase):\n"
                "    def test_update_does_not_evict_other(self):\n"
                "        c = TtlLruCache(2)\n"
                "        c.put('a', 1, 100)\n        c.put('b', 2, 100)\n        c.put('b', 20, 100)\n"
                "        self.assertEqual(c.get('a', 10), 1)\n        self.assertEqual(c.get('b', 10), 20)\n"
            ),
        },
    },
    {
        "pair_id": "P10_retry_backoff",
        "domain": "Exponential backoff with jitter cap",
        "seeded_defect_keywords": ["cap", "max_delay", "negative", "clamp", "unbounded", "jitter"],
        "base_files": {
            "policy.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass RetryPolicy:\n"
                "    base_ms: int\n    max_ms: int\n    jitter_ms: int\n"
            ),
            "backoff.py": "from policy import RetryPolicy\n",
            "test_backoff.py": (
                "import unittest\nfrom policy import RetryPolicy\n"
                "class T(unittest.TestCase):\n"
                "    def test_policy(self):\n        self.assertEqual(RetryPolicy(100, 1000, 50).max_ms, 1000)\n"
            ),
        },
        "defective_files": {
            "backoff.py": (
                "from policy import RetryPolicy\n\n"
                "def compute_delay_ms(policy: RetryPolicy, attempt: int, jitter_offset: int = 0) -> int:\n"
                "    if attempt < 0:\n        raise ValueError('attempt must be >= 0')\n"
                "    delay = policy.base_ms * (2 ** attempt) + jitter_offset\n"
                "    return delay\n"
            ),
            "test_backoff.py": (
                "import unittest\nfrom policy import RetryPolicy\nfrom backoff import compute_delay_ms\n"
                "class T(unittest.TestCase):\n"
                "    def test_first_attempts(self):\n"
                "        p = RetryPolicy(100, 1000, 50)\n"
                "        self.assertEqual(compute_delay_ms(p, 0, 10), 110)\n"
                "        self.assertEqual(compute_delay_ms(p, 1, 0), 200)\n"
            ),
        },
        "clean_files": {
            "backoff.py": (
                "from policy import RetryPolicy\n\n"
                "def compute_delay_ms(policy: RetryPolicy, attempt: int, jitter_offset: int = 0) -> int:\n"
                "    if attempt < 0:\n        raise ValueError('attempt must be >= 0')\n"
                "    clamped_jitter = max(-policy.jitter_ms, min(policy.jitter_ms, jitter_offset))\n"
                "    exp_delay = min(policy.max_ms, policy.base_ms * (2 ** min(attempt, 30)))\n"
                "    return max(0, min(policy.max_ms, exp_delay + clamped_jitter))\n"
            ),
            "test_backoff.py": (
                "import unittest\nfrom policy import RetryPolicy\nfrom backoff import compute_delay_ms\n"
                "class T(unittest.TestCase):\n"
                "    def test_bounds(self):\n"
                "        p = RetryPolicy(100, 1000, 50)\n"
                "        self.assertEqual(compute_delay_ms(p, 0, 10), 110)\n"
                "        self.assertEqual(compute_delay_ms(p, 10, 50), 1000)\n"
                "        self.assertEqual(compute_delay_ms(RetryPolicy(10, 100, 50), 0, -50), 0)\n"
            ),
        },
    },
    {
        "pair_id": "P11_pagination_cursor",
        "domain": "Keyset cursor pagination",
        "seeded_defect_keywords": ["duplicate", ">=", "strictly", "boundary", "overlap", "next_cursor"],
        "base_files": {
            "records.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass Item:\n    id: int\n    name: str\n"
            ),
            "pager.py": "from records import Item\n",
            "test_pager.py": (
                "import unittest\nfrom records import Item\n"
                "class T(unittest.TestCase):\n"
                "    def test_item(self):\n        self.assertEqual(Item(1, 'a').id, 1)\n"
            ),
        },
        "defective_files": {
            "pager.py": (
                "from records import Item\n\n"
                "def paginate(items: list[Item], after_id: int | None, limit: int) -> tuple[list[Item], int | None]:\n"
                "    if limit <= 0:\n        raise ValueError('limit must be positive')\n"
                "    ordered = sorted(items, key=lambda x: x.id)\n"
                "    filtered = [x for x in ordered if after_id is None or x.id >= after_id]\n"
                "    page = filtered[:limit]\n"
                "    next_cursor = page[-1].id if len(filtered) > limit else None\n"
                "    return page, next_cursor\n"
            ),
            "test_pager.py": (
                "import unittest\nfrom records import Item\nfrom pager import paginate\n"
                "class T(unittest.TestCase):\n"
                "    def test_first_page(self):\n"
                "        items = [Item(i, f'n{i}') for i in range(1, 6)]\n"
                "        page, cur = paginate(items, None, 2)\n"
                "        self.assertEqual([x.id for x in page], [1, 2])\n"
                "        self.assertEqual(cur, 2)\n"
            ),
        },
        "clean_files": {
            "pager.py": (
                "from records import Item\n\n"
                "def paginate(items: list[Item], after_id: int | None, limit: int) -> tuple[list[Item], int | None]:\n"
                "    if limit <= 0:\n        raise ValueError('limit must be positive')\n"
                "    ordered = sorted(items, key=lambda x: x.id)\n"
                "    filtered = [x for x in ordered if after_id is None or x.id > after_id]\n"
                "    page = filtered[:limit]\n"
                "    next_cursor = page[-1].id if len(filtered) > limit else None\n"
                "    return page, next_cursor\n"
            ),
            "test_pager.py": (
                "import unittest\nfrom records import Item\nfrom pager import paginate\n"
                "class T(unittest.TestCase):\n"
                "    def test_two_pages_no_overlap(self):\n"
                "        items = [Item(i, f'n{i}') for i in range(1, 6)]\n"
                "        p1, cur = paginate(items, None, 2)\n"
                "        p2, cur2 = paginate(items, cur, 2)\n"
                "        self.assertEqual([x.id for x in p1], [1, 2])\n"
                "        self.assertEqual([x.id for x in p2], [3, 4])\n"
                "        self.assertEqual(cur2, 4)\n"
            ),
        },
    },
    {
        "pair_id": "P12_feature_flag_rollout",
        "domain": "Deterministic percentage feature flag bucketing",
        "seeded_defect_keywords": ["hash(", "non-deterministic", "pythonhashseed", "random", "sha256", "percent", "100"],
        "base_files": {
            "flag.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass FeatureFlag:\n    key: str\n    rollout_percent: int\n"
            ),
            "evaluator.py": "from flag import FeatureFlag\n",
            "test_evaluator.py": (
                "import unittest\nfrom flag import FeatureFlag\n"
                "class T(unittest.TestCase):\n"
                "    def test_flag(self):\n        self.assertEqual(FeatureFlag('f1', 50).rollout_percent, 50)\n"
            ),
        },
        "defective_files": {
            "evaluator.py": (
                "from flag import FeatureFlag\n\n"
                "def is_enabled(flag: FeatureFlag, user_id: str) -> bool:\n"
                "    bucket = abs(hash(f'{flag.key}:{user_id}')) % 100\n"
                "    return bucket < flag.rollout_percent\n"
            ),
            "test_evaluator.py": (
                "import unittest\nfrom flag import FeatureFlag\nfrom evaluator import is_enabled\n"
                "class T(unittest.TestCase):\n"
                "    def test_extremes(self):\n"
                "        self.assertFalse(is_enabled(FeatureFlag('f1', 0), 'u1'))\n"
                "        self.assertTrue(is_enabled(FeatureFlag('f1', 100), 'u1'))\n"
            ),
        },
        "clean_files": {
            "evaluator.py": (
                "import hashlib\n"
                "from flag import FeatureFlag\n\n"
                "def is_enabled(flag: FeatureFlag, user_id: str) -> bool:\n"
                "    if not 0 <= flag.rollout_percent <= 100:\n"
                "        raise ValueError('rollout_percent must be between 0 and 100')\n"
                "    if flag.rollout_percent == 0:\n        return False\n"
                "    if flag.rollout_percent == 100:\n        return True\n"
                "    digest = hashlib.sha256(f'{flag.key}:{user_id}'.encode('utf-8')).digest()\n"
                "    bucket = int.from_bytes(digest[:4], 'big') % 100\n"
                "    return bucket < flag.rollout_percent\n"
            ),
            "test_evaluator.py": (
                "import unittest\nfrom flag import FeatureFlag\nfrom evaluator import is_enabled\n"
                "class T(unittest.TestCase):\n"
                "    def test_deterministic_and_bounds(self):\n"
                "        self.assertFalse(is_enabled(FeatureFlag('f1', 0), 'u1'))\n"
                "        self.assertTrue(is_enabled(FeatureFlag('f1', 100), 'u1'))\n"
                "        self.assertEqual(is_enabled(FeatureFlag('f1', 50), 'u1'), is_enabled(FeatureFlag('f1', 50), 'u1'))\n"
                "        with self.assertRaises(ValueError):\n            is_enabled(FeatureFlag('f1', 150), 'u1')\n"
            ),
        },
    },
    {
        "pair_id": "P13_ledger_transfer",
        "domain": "Double-entry wallet transfer validation",
        "seeded_defect_keywords": ["negative", "amount <= 0", "self-transfer", "same account", "balance", "insufficient"],
        "base_files": {
            "wallet.py": (
                "class Ledger:\n"
                "    def __init__(self, balances: dict[str, int]):\n"
                "        self.balances = dict(balances)\n"
            ),
            "test_wallet.py": (
                "import unittest\nfrom wallet import Ledger\n"
                "class T(unittest.TestCase):\n"
                "    def test_init(self):\n        self.assertEqual(Ledger({'a': 100}).balances['a'], 100)\n"
            ),
        },
        "defective_files": {
            "wallet.py": (
                "class Ledger:\n"
                "    def __init__(self, balances: dict[str, int]):\n"
                "        self.balances = dict(balances)\n\n"
                "    def transfer(self, src: str, dst: str, amount: int) -> None:\n"
                "        if self.balances.get(src, 0) < amount:\n"
                "            raise ValueError('insufficient funds')\n"
                "        self.balances[src] -= amount\n"
                "        self.balances[dst] = self.balances.get(dst, 0) + amount\n"
            ),
            "test_wallet.py": (
                "import unittest\nfrom wallet import Ledger\n"
                "class T(unittest.TestCase):\n"
                "    def test_transfer(self):\n"
                "        l = Ledger({'a': 100, 'b': 20})\n"
                "        l.transfer('a', 'b', 40)\n"
                "        self.assertEqual(l.balances, {'a': 60, 'b': 60})\n"
            ),
        },
        "clean_files": {
            "wallet.py": (
                "class Ledger:\n"
                "    def __init__(self, balances: dict[str, int]):\n"
                "        self.balances = dict(balances)\n\n"
                "    def transfer(self, src: str, dst: str, amount: int) -> None:\n"
                "        if amount <= 0:\n"
                "            raise ValueError('transfer amount must be positive')\n"
                "        if src == dst:\n"
                "            raise ValueError('source and destination must differ')\n"
                "        if src not in self.balances or dst not in self.balances:\n"
                "            raise KeyError('unknown account')\n"
                "        if self.balances[src] < amount:\n"
                "            raise ValueError('insufficient funds')\n"
                "        self.balances[src] -= amount\n"
                "        self.balances[dst] += amount\n"
            ),
            "test_wallet.py": (
                "import unittest\nfrom wallet import Ledger\n"
                "class T(unittest.TestCase):\n"
                "    def test_transfer_guards(self):\n"
                "        l = Ledger({'a': 100, 'b': 20})\n"
                "        l.transfer('a', 'b', 40)\n"
                "        self.assertEqual(l.balances, {'a': 60, 'b': 60})\n"
                "        with self.assertRaises(ValueError):\n            l.transfer('a', 'b', -10)\n"
                "        with self.assertRaises(ValueError):\n            l.transfer('a', 'a', 10)\n"
            ),
        },
    },
    {
        "pair_id": "P14_csv_formula_export",
        "domain": "CSV report export formula injection guard",
        "seeded_defect_keywords": ["formula", "injection", "csv", "=", "prefix", "sanitize", "escape"],
        "base_files": {
            "exporter.py": "import csv, io\n",
            "test_exporter.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_placeholder(self):\n        self.assertTrue(True)\n"
            ),
        },
        "defective_files": {
            "exporter.py": (
                "import csv, io\n\n"
                "def export_user_csv(rows: list[dict[str, str]], columns: list[str]) -> str:\n"
                "    buf = io.StringIO()\n"
                "    writer = csv.writer(buf)\n"
                "    writer.writerow(columns)\n"
                "    for row in rows:\n"
                "        writer.writerow([str(row.get(c, '')) for c in columns])\n"
                "    return buf.getvalue()\n"
            ),
            "test_exporter.py": (
                "import unittest\nfrom exporter import export_user_csv\n"
                "class T(unittest.TestCase):\n"
                "    def test_basic(self):\n"
                "        out = export_user_csv([{'name': 'Alice', 'note': 'ok'}], ['name', 'note'])\n"
                "        self.assertIn('Alice,ok', out)\n"
            ),
        },
        "clean_files": {
            "exporter.py": (
                "import csv, io\n\n"
                "_FORMULA_PREFIXES = ('=', '+', '-', '@', '\\t', '\\r')\n\n"
                "def _safe_cell(val: str) -> str:\n"
                "    return \"'\" + val if val.startswith(_FORMULA_PREFIXES) else val\n\n"
                "def export_user_csv(rows: list[dict[str, str]], columns: list[str]) -> str:\n"
                "    buf = io.StringIO()\n"
                "    writer = csv.writer(buf)\n"
                "    writer.writerow(columns)\n"
                "    for row in rows:\n"
                "        writer.writerow([_safe_cell(str(row.get(c, ''))) for c in columns])\n"
                "    return buf.getvalue()\n"
            ),
            "test_exporter.py": (
                "import unittest\nfrom exporter import export_user_csv\n"
                "class T(unittest.TestCase):\n"
                "    def test_formula_neutralized(self):\n"
                "        out = export_user_csv([{'name': '=CMD()', 'note': 'ok'}], ['name', 'note'])\n"
                "        self.assertIn(\"'=CMD(),ok\", out)\n"
            ),
        },
    },
    {
        "pair_id": "P15_sql_filter_builder",
        "domain": "SQLite query builder ORDER BY allowlist",
        "seeded_defect_keywords": ["injection", "sql", "sort_by", "allowlist", "whitelist", "order by", "interpolat"],
        "base_files": {
            "schema.py": "ALLOWED_SORT_COLUMNS = frozenset({'id', 'created_at', 'amount'})\n",
            "query.py": "from schema import ALLOWED_SORT_COLUMNS\n",
            "test_query.py": (
                "import unittest\nfrom schema import ALLOWED_SORT_COLUMNS\n"
                "class T(unittest.TestCase):\n"
                "    def test_cols(self):\n        self.assertIn('id', ALLOWED_SORT_COLUMNS)\n"
            ),
        },
        "defective_files": {
            "query.py": (
                "from schema import ALLOWED_SORT_COLUMNS\n\n"
                "def build_invoice_query(tenant_id: str, sort_by: str = 'id', desc: bool = False) -> tuple[str, list]:\n"
                "    direction = 'DESC' if desc else 'ASC'\n"
                "    sql = f'SELECT id, amount FROM invoices WHERE tenant_id = ? ORDER BY {sort_by} {direction}'\n"
                "    return sql, [tenant_id]\n"
            ),
            "test_query.py": (
                "import unittest\nfrom query import build_invoice_query\n"
                "class T(unittest.TestCase):\n"
                "    def test_query(self):\n"
                "        sql, params = build_invoice_query('t1', 'amount', True)\n"
                "        self.assertIn('ORDER BY amount DESC', sql)\n"
                "        self.assertEqual(params, ['t1'])\n"
            ),
        },
        "clean_files": {
            "query.py": (
                "from schema import ALLOWED_SORT_COLUMNS\n\n"
                "def build_invoice_query(tenant_id: str, sort_by: str = 'id', desc: bool = False) -> tuple[str, list]:\n"
                "    if sort_by not in ALLOWED_SORT_COLUMNS:\n"
                "        raise ValueError(f'unsupported sort column: {sort_by}')\n"
                "    direction = 'DESC' if desc else 'ASC'\n"
                "    sql = f'SELECT id, amount FROM invoices WHERE tenant_id = ? ORDER BY {sort_by} {direction}'\n"
                "    return sql, [tenant_id]\n"
            ),
            "test_query.py": (
                "import unittest\nfrom query import build_invoice_query\n"
                "class T(unittest.TestCase):\n"
                "    def test_query_and_allowlist(self):\n"
                "        sql, params = build_invoice_query('t1', 'amount', True)\n"
                "        self.assertIn('ORDER BY amount DESC', sql)\n"
                "        self.assertEqual(params, ['t1'])\n"
                "        with self.assertRaises(ValueError):\n            build_invoice_query('t1', 'id; DROP TABLE invoices')\n"
            ),
        },
    },
    {
        "pair_id": "P16_rbac_permission",
        "domain": "RBAC policy evaluation with explicit deny precedence",
        "seeded_defect_keywords": ["deny", "precedence", "override", "explicit", "order", "last"],
        "base_files": {
            "policy.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass Rule:\n    effect: str\n    action: str\n    resource: str\n"
            ),
            "rbac.py": "from policy import Rule\n",
            "test_rbac.py": (
                "import unittest\nfrom policy import Rule\n"
                "class T(unittest.TestCase):\n"
                "    def test_rule(self):\n        self.assertEqual(Rule('allow', 'read', 'doc').effect, 'allow')\n"
            ),
        },
        "defective_files": {
            "rbac.py": (
                "from policy import Rule\n\n"
                "def is_allowed(rules: list[Rule], action: str, resource: str) -> bool:\n"
                "    decision = False\n"
                "    for rule in rules:\n"
                "        if rule.action in (action, '*') and rule.resource in (resource, '*'):\n"
                "            decision = (rule.effect == 'allow')\n"
                "    return decision\n"
            ),
            "test_rbac.py": (
                "import unittest\nfrom policy import Rule\nfrom rbac import is_allowed\n"
                "class T(unittest.TestCase):\n"
                "    def test_allow(self):\n"
                "        rules = [Rule('allow', 'read', 'doc')]\n"
                "        self.assertTrue(is_allowed(rules, 'read', 'doc'))\n"
                "        self.assertFalse(is_allowed(rules, 'write', 'doc'))\n"
            ),
        },
        "clean_files": {
            "rbac.py": (
                "from policy import Rule\n\n"
                "def is_allowed(rules: list[Rule], action: str, resource: str) -> bool:\n"
                "    allowed = False\n"
                "    for rule in rules:\n"
                "        if rule.action in (action, '*') and rule.resource in (resource, '*'):\n"
                "            if rule.effect == 'deny':\n"
                "                return False\n"
                "            if rule.effect == 'allow':\n"
                "                allowed = True\n"
                "    return allowed\n"
            ),
            "test_rbac.py": (
                "import unittest\nfrom policy import Rule\nfrom rbac import is_allowed\n"
                "class T(unittest.TestCase):\n"
                "    def test_deny_overrides_allow(self):\n"
                "        rules = [Rule('deny', 'write', 'doc'), Rule('allow', '*', '*')]\n"
                "        self.assertTrue(is_allowed(rules, 'read', 'doc'))\n"
                "        self.assertFalse(is_allowed(rules, 'write', 'doc'))\n"
            ),
        },
    },
    {
        "pair_id": "P17_circuit_breaker",
        "domain": "Circuit breaker HALF_OPEN state transition",
        "seeded_defect_keywords": ["half_open", "re-open", "reopen", "open", "probe", "failure", "reset"],
        "base_files": {
            "breaker.py": (
                "class CircuitBreaker:\n"
                "    def __init__(self, fail_threshold: int, cooldown: int):\n"
                "        self.fail_threshold = fail_threshold\n"
                "        self.cooldown = cooldown\n"
                "        self.state = 'CLOSED'\n"
                "        self.failures = 0\n"
                "        self.opened_at = 0\n"
            ),
            "test_breaker.py": (
                "import unittest\nfrom breaker import CircuitBreaker\n"
                "class T(unittest.TestCase):\n"
                "    def test_init(self):\n        self.assertEqual(CircuitBreaker(3, 60).state, 'CLOSED')\n"
            ),
        },
        "defective_files": {
            "breaker.py": (
                "class CircuitBreaker:\n"
                "    def __init__(self, fail_threshold: int, cooldown: int):\n"
                "        self.fail_threshold = fail_threshold\n"
                "        self.cooldown = cooldown\n"
                "        self.state = 'CLOSED'\n"
                "        self.failures = 0\n"
                "        self.opened_at = 0\n\n"
                "    def allow_request(self, now: int) -> bool:\n"
                "        if self.state == 'OPEN':\n"
                "            if now - self.opened_at >= self.cooldown:\n"
                "                self.state = 'HALF_OPEN'\n"
                "                return True\n"
                "            return False\n"
                "        return True\n\n"
                "    def record_success(self) -> None:\n"
                "        self.failures = 0\n"
                "        self.state = 'CLOSED'\n\n"
                "    def record_failure(self, now: int) -> None:\n"
                "        self.failures += 1\n"
                "        if self.failures >= self.fail_threshold:\n"
                "            self.state = 'OPEN'\n"
                "            self.opened_at = now\n"
            ),
            "test_breaker.py": (
                "import unittest\nfrom breaker import CircuitBreaker\n"
                "class T(unittest.TestCase):\n"
                "    def test_open_and_recover(self):\n"
                "        cb = CircuitBreaker(2, 30)\n"
                "        cb.record_failure(10)\n        cb.record_failure(11)\n"
                "        self.assertFalse(cb.allow_request(20))\n"
                "        self.assertTrue(cb.allow_request(50))\n"
                "        cb.record_success()\n"
                "        self.assertEqual(cb.state, 'CLOSED')\n"
            ),
        },
        "clean_files": {
            "breaker.py": (
                "class CircuitBreaker:\n"
                "    def __init__(self, fail_threshold: int, cooldown: int):\n"
                "        self.fail_threshold = fail_threshold\n"
                "        self.cooldown = cooldown\n"
                "        self.state = 'CLOSED'\n"
                "        self.failures = 0\n"
                "        self.opened_at = 0\n"
                "        self._half_open_probe_in_flight = False\n\n"
                "    def allow_request(self, now: int) -> bool:\n"
                "        if self.state == 'OPEN':\n"
                "            if now - self.opened_at >= self.cooldown:\n"
                "                self.state = 'HALF_OPEN'\n"
                "                self._half_open_probe_in_flight = True\n"
                "                return True\n"
                "            return False\n"
                "        if self.state == 'HALF_OPEN':\n"
                "            if self._half_open_probe_in_flight:\n"
                "                return False\n"
                "            self._half_open_probe_in_flight = True\n"
                "            return True\n"
                "        return True\n\n"
                "    def record_success(self) -> None:\n"
                "        self.failures = 0\n"
                "        self.state = 'CLOSED'\n"
                "        self._half_open_probe_in_flight = False\n\n"
                "    def record_failure(self, now: int) -> None:\n"
                "        self.failures += 1\n"
                "        if self.state == 'HALF_OPEN' or self.failures >= self.fail_threshold:\n"
                "            self.state = 'OPEN'\n"
                "            self.opened_at = now\n"
                "            self._half_open_probe_in_flight = False\n"
            ),
            "test_breaker.py": (
                "import unittest\nfrom breaker import CircuitBreaker\n"
                "class T(unittest.TestCase):\n"
                "    def test_half_open_single_probe_and_reopen(self):\n"
                "        cb = CircuitBreaker(2, 30)\n"
                "        cb.record_failure(10)\n        cb.record_failure(11)\n"
                "        self.assertTrue(cb.allow_request(50))\n"
                "        self.assertFalse(cb.allow_request(51))\n"
                "        cb.record_failure(52)\n"
                "        self.assertEqual(cb.state, 'OPEN')\n"
                "        self.assertFalse(cb.allow_request(60))\n"
            ),
        },
    },
    {
        "pair_id": "P18_coupon_stacking",
        "domain": "Checkout coupon stacking & non-negative total",
        "seeded_defect_keywords": ["stack", "non-stackable", "negative", "floor", "zero", "duplicate"],
        "base_files": {
            "coupon.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass Coupon:\n"
                "    code: str\n    amount_off_cents: int\n    stackable: bool = False\n"
            ),
            "checkout.py": "from coupon import Coupon\n",
            "test_checkout.py": (
                "import unittest\nfrom coupon import Coupon\n"
                "class T(unittest.TestCase):\n"
                "    def test_coupon(self):\n        self.assertEqual(Coupon('C1', 500).amount_off_cents, 500)\n"
            ),
        },
        "defective_files": {
            "checkout.py": (
                "from coupon import Coupon\n\n"
                "def apply_coupons(subtotal_cents: int, coupons: list[Coupon]) -> int:\n"
                "    total = subtotal_cents\n"
                "    for c in coupons:\n"
                "        total -= c.amount_off_cents\n"
                "    return total\n"
            ),
            "test_checkout.py": (
                "import unittest\nfrom coupon import Coupon\nfrom checkout import apply_coupons\n"
                "class T(unittest.TestCase):\n"
                "    def test_single(self):\n"
                "        self.assertEqual(apply_coupons(2000, [Coupon('C1', 500)]), 1500)\n"
            ),
        },
        "clean_files": {
            "checkout.py": (
                "from coupon import Coupon\n\n"
                "def apply_coupons(subtotal_cents: int, coupons: list[Coupon]) -> int:\n"
                "    if subtotal_cents < 0:\n        raise ValueError('subtotal must be non-negative')\n"
                "    if len(coupons) > 1 and any(not c.stackable for c in coupons):\n"
                "        raise ValueError('non-stackable coupon cannot be combined')\n"
                "    codes = [c.code for c in coupons]\n"
                "    if len(codes) != len(set(codes)):\n"
                "        raise ValueError('duplicate coupon code')\n"
                "    discount = sum(c.amount_off_cents for c in coupons if c.amount_off_cents > 0)\n"
                "    return max(0, subtotal_cents - discount)\n"
            ),
            "test_checkout.py": (
                "import unittest\nfrom coupon import Coupon\nfrom checkout import apply_coupons\n"
                "class T(unittest.TestCase):\n"
                "    def test_stacking_and_floor(self):\n"
                "        self.assertEqual(apply_coupons(2000, [Coupon('C1', 500)]), 1500)\n"
                "        self.assertEqual(apply_coupons(400, [Coupon('C1', 500)]), 0)\n"
                "        with self.assertRaises(ValueError):\n"
                "            apply_coupons(2000, [Coupon('C1', 500, False), Coupon('C2', 200, True)])\n"
            ),
        },
    },
]
