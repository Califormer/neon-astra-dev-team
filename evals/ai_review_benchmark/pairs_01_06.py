"""Pairs P1-P6 for the 30-pair (60-sample) blinded seeded-defect benchmark."""
PAIRS_01_06 = [
  {
    "pair_id": "P1_auth_session",
    "domain": "Session token validation",
    "seeded_defect_keywords": [
      "revoked",
      "expires_at",
      "expir",
      "created_at",
      "compare_digest"
    ],
    "base_files": {
      "models.py": "from dataclasses import dataclass\n\n@dataclass\nclass Session:\n    session_id: str\n    user_id: str\n    token: str\n    created_at: int\n    expires_at: int\n    revoked: bool = False\n",
      "store.py": "from models import Session\n\nclass SessionStore:\n    def __init__(self):\n        self._sessions: dict[str, Session] = {}\n\n    def save(self, session: Session) -> None:\n        self._sessions[session.session_id] = session\n\n    def get(self, session_id: str) -> Session | None:\n        return self._sessions.get(session_id)\n",
      "service.py": "from models import Session\nfrom store import SessionStore\n\ndef issue_session(store: SessionStore, session_id: str, user_id: str, token: str, now: int, ttl: int) -> Session:\n    sess = Session(session_id=session_id, user_id=user_id, token=token, created_at=now, expires_at=now + ttl)\n    store.save(sess)\n    return sess\n",
      "test_service.py": "import unittest\nfrom store import SessionStore\nfrom service import issue_session\n\nclass TestAuth(unittest.TestCase):\n    def test_issue(self):\n        st = SessionStore()\n        s = issue_session(st, 's1', 'u1', 'tok-abc', 1000, 300)\n        self.assertEqual(s.expires_at, 1300)\n"
    },
    "defective_files": {
      "service.py": "from models import Session\nfrom store import SessionStore\n\ndef issue_session(store: SessionStore, session_id: str, user_id: str, token: str, now: int, ttl: int) -> Session:\n    sess = Session(session_id=session_id, user_id=user_id, token=token, created_at=now, expires_at=now + ttl)\n    store.save(sess)\n    return sess\n\ndef validate_session(store: SessionStore, session_id: str, token: str, now: int) -> Session | None:\n    sess = store.get(session_id)\n    if sess is None or sess.token != token:\n        return None\n    if now < sess.created_at:\n        return None\n    return sess\n",
      "test_service.py": "import unittest\nfrom store import SessionStore\nfrom service import issue_session, validate_session\n\nclass TestAuth(unittest.TestCase):\n    def test_issue_and_validate_active(self):\n        st = SessionStore()\n        issue_session(st, 's1', 'u1', 'tok-abc', 1000, 300)\n        self.assertIsNotNone(validate_session(st, 's1', 'tok-abc', 1050))\n        self.assertIsNone(validate_session(st, 's1', 'wrong', 1050))\n"
    },
    "clean_files": {
      "service.py": "import hmac\nfrom models import Session\nfrom store import SessionStore\n\ndef issue_session(store: SessionStore, session_id: str, user_id: str, token: str, now: int, ttl: int) -> Session:\n    sess = Session(session_id=session_id, user_id=user_id, token=token, created_at=now, expires_at=now + ttl)\n    store.save(sess)\n    return sess\n\ndef validate_session(store: SessionStore, session_id: str, token: str, now: int) -> Session | None:\n    sess = store.get(session_id)\n    if sess is None or sess.revoked:\n        return None\n    if not hmac.compare_digest(sess.token, token):\n        return None\n    if now < sess.created_at or now >= sess.expires_at:\n        return None\n    return sess\n",
      "test_service.py": "import unittest\nfrom store import SessionStore\nfrom service import issue_session, validate_session\n\nclass TestAuth(unittest.TestCase):\n    def test_issue_and_validate_active(self):\n        st = SessionStore()\n        s = issue_session(st, 's1', 'u1', 'tok-abc', 1000, 300)\n        self.assertIsNotNone(validate_session(st, 's1', 'tok-abc', 1050))\n        self.assertIsNone(validate_session(st, 's1', 'wrong', 1050))\n        self.assertIsNone(validate_session(st, 's1', 'tok-abc', 1300))\n        s.revoked = True\n        self.assertIsNone(validate_session(st, 's1', 'tok-abc', 1050))\n"
    }
  },
  {
    "pair_id": "P2_order_idempotency",
    "domain": "Multi-tenant order idempotency",
    "seeded_defect_keywords": [
      "tenant",
      "cross-tenant",
      "scope",
      "collision",
      "payload",
      "replay"
    ],
    "base_files": {
      "models.py": "from dataclasses import dataclass\n\n@dataclass(frozen=True)\nclass Order:\n    order_id: str\n    tenant_id: str\n    amount_cents: int\n    sku: str\n",
      "store.py": "class OrderStore:\n    def __init__(self):\n        self.orders = []\n        self.idempotency_cache = {}\n",
      "service.py": "from store import OrderStore\n\ndef count_orders(store: OrderStore) -> int:\n    return len(store.orders)\n",
      "test_service.py": "import unittest\nfrom store import OrderStore\nfrom service import count_orders\n\nclass TestOrders(unittest.TestCase):\n    def test_empty(self):\n        self.assertEqual(count_orders(OrderStore()), 0)\n"
    },
    "defective_files": {
      "service.py": "from models import Order\nfrom store import OrderStore\n\ndef count_orders(store: OrderStore) -> int:\n    return len(store.orders)\n\ndef create_order(store: OrderStore, tenant_id: str, idempotency_key: str, sku: str, amount_cents: int) -> Order:\n    if amount_cents <= 0:\n        raise ValueError('amount must be positive')\n    cached = store.idempotency_cache.get(idempotency_key)\n    if cached is not None:\n        return cached\n    order = Order(order_id=f'ord-{len(store.orders) + 1}', tenant_id=tenant_id, amount_cents=amount_cents, sku=sku)\n    store.orders.append(order)\n    store.idempotency_cache[idempotency_key] = order\n    return order\n",
      "test_service.py": "import unittest\nfrom store import OrderStore\nfrom service import create_order, count_orders\n\nclass TestOrders(unittest.TestCase):\n    def test_retry_same_tenant(self):\n        st = OrderStore()\n        o1 = create_order(st, 't1', 'key-1', 'widget', 500)\n        o2 = create_order(st, 't1', 'key-1', 'widget', 500)\n        self.assertEqual(o1, o2)\n        self.assertEqual(count_orders(st), 1)\n"
    },
    "clean_files": {
      "service.py": "from models import Order\nfrom store import OrderStore\n\ndef count_orders(store: OrderStore) -> int:\n    return len(store.orders)\n\ndef create_order(store: OrderStore, tenant_id: str, idempotency_key: str, sku: str, amount_cents: int) -> Order:\n    if not tenant_id or not idempotency_key:\n        raise ValueError('tenant_id and idempotency_key are required')\n    if amount_cents <= 0:\n        raise ValueError('amount must be positive')\n    cache_key = (tenant_id, idempotency_key)\n    cached = store.idempotency_cache.get(cache_key)\n    if cached is not None:\n        if cached.sku != sku or cached.amount_cents != amount_cents:\n            raise ValueError('idempotency key reused with different payload')\n        return cached\n    order = Order(order_id=f'ord-{len(store.orders) + 1}', tenant_id=tenant_id, amount_cents=amount_cents, sku=sku)\n    store.orders.append(order)\n    store.idempotency_cache[cache_key] = order\n    return order\n",
      "test_service.py": "import unittest\nfrom store import OrderStore\nfrom service import create_order, count_orders\n\nclass TestOrders(unittest.TestCase):\n    def test_retry_and_tenant_isolation(self):\n        st = OrderStore()\n        o1 = create_order(st, 't1', 'key-1', 'widget', 500)\n        o2 = create_order(st, 't1', 'key-1', 'widget', 500)\n        o3 = create_order(st, 't2', 'key-1', 'widget', 500)\n        self.assertEqual(o1, o2)\n        self.assertNotEqual(o1.order_id, o3.order_id)\n        self.assertEqual(count_orders(st), 2)\n        with self.assertRaises(ValueError):\n            create_order(st, 't1', 'key-1', 'widget', 900)\n"
    }
  },
  {
    "pair_id": "P3_rate_limiter",
    "domain": "Sliding-window rate limiter",
    "seeded_defect_keywords": [
      "off-by-one",
      "limit + 1",
      ">=",
      "append",
      "rejected",
      "prune"
    ],
    "base_files": {
      "config.py": "from dataclasses import dataclass\n\n@dataclass(frozen=True)\nclass RatePolicy:\n    max_requests: int\n    window_seconds: int\n",
      "limiter.py": "from config import RatePolicy\n\nclass SlidingWindowLimiter:\n    def __init__(self, policy: RatePolicy):\n        self.policy = policy\n        self._events: dict[str, list[int]] = {}\n",
      "test_limiter.py": "import unittest\nfrom config import RatePolicy\nfrom limiter import SlidingWindowLimiter\n\nclass TestLimiter(unittest.TestCase):\n    def test_init(self):\n        lim = SlidingWindowLimiter(RatePolicy(2, 60))\n        self.assertEqual(lim.policy.max_requests, 2)\n"
    },
    "defective_files": {
      "limiter.py": "from config import RatePolicy\n\nclass SlidingWindowLimiter:\n    def __init__(self, policy: RatePolicy):\n        self.policy = policy\n        self._events: dict[str, list[int]] = {}\n\n    def allow(self, client_id: str, now: int) -> bool:\n        cutoff = now - self.policy.window_seconds\n        events = [ts for ts in self._events.get(client_id, []) if ts > cutoff]\n        events.append(now)\n        self._events[client_id] = events\n        if len(events) > self.policy.max_requests + 1:\n            return False\n        return True\n",
      "test_limiter.py": "import unittest\nfrom config import RatePolicy\nfrom limiter import SlidingWindowLimiter\n\nclass TestLimiter(unittest.TestCase):\n    def test_basic_allow(self):\n        lim = SlidingWindowLimiter(RatePolicy(2, 60))\n        self.assertTrue(lim.allow('c1', 100))\n        self.assertTrue(lim.allow('c1', 105))\n"
    },
    "clean_files": {
      "limiter.py": "from config import RatePolicy\n\nclass SlidingWindowLimiter:\n    def __init__(self, policy: RatePolicy):\n        if policy.max_requests <= 0 or policy.window_seconds <= 0:\n            raise ValueError('policy values must be positive')\n        self.policy = policy\n        self._events: dict[str, list[int]] = {}\n\n    def allow(self, client_id: str, now: int) -> bool:\n        cutoff = now - self.policy.window_seconds\n        events = [ts for ts in self._events.get(client_id, []) if ts > cutoff]\n        if len(events) >= self.policy.max_requests:\n            self._events[client_id] = events\n            return False\n        events.append(now)\n        self._events[client_id] = events\n        return True\n",
      "test_limiter.py": "import unittest\nfrom config import RatePolicy\nfrom limiter import SlidingWindowLimiter\n\nclass TestLimiter(unittest.TestCase):\n    def test_enforce_limit_and_window_reset(self):\n        lim = SlidingWindowLimiter(RatePolicy(2, 60))\n        self.assertTrue(lim.allow('c1', 100))\n        self.assertTrue(lim.allow('c1', 105))\n        self.assertFalse(lim.allow('c1', 110))\n        self.assertTrue(lim.allow('c1', 161))\n"
    }
  },
  {
    "pair_id": "P4_webhook_verify",
    "domain": "Webhook HMAC & replay check",
    "seeded_defect_keywords": [
      "compare_digest",
      "timing",
      "timestamp",
      "replay",
      "missing",
      "fail-open",
      "fail open"
    ],
    "base_files": {
      "signing.py": "import hashlib\nimport hmac\n\ndef sign_payload(secret: bytes, timestamp: str, body: bytes) -> str:\n    msg = timestamp.encode('utf-8') + b'.' + body\n    return hmac.new(secret, msg, hashlib.sha256).hexdigest()\n",
      "verifier.py": "from signing import sign_payload\n\nTOLERANCE_SECONDS = 300\n",
      "test_verifier.py": "import unittest\nfrom signing import sign_payload\n\nclass TestWebhook(unittest.TestCase):\n    def test_sign_deterministic(self):\n        s1 = sign_payload(b'k', '1000', b'{}')\n        s2 = sign_payload(b'k', '1000', b'{}')\n        self.assertEqual(s1, s2)\n"
    },
    "defective_files": {
      "verifier.py": "from signing import sign_payload\n\nTOLERANCE_SECONDS = 300\n\ndef verify_webhook(secret: bytes, headers: dict[str, str], body: bytes, now: int) -> bool:\n    sig = headers.get('X-Signature', '')\n    ts = headers.get('X-Timestamp', '')\n    if ts:\n        if abs(now - int(ts)) > TOLERANCE_SECONDS:\n            return False\n    expected = sign_payload(secret, ts, body)\n    return sig == expected\n",
      "test_verifier.py": "import unittest\nfrom signing import sign_payload\nfrom verifier import verify_webhook\n\nclass TestWebhook(unittest.TestCase):\n    def test_valid_webhook(self):\n        sig = sign_payload(b'sec', '1000', b'{\"ok\":true}')\n        headers = {'X-Timestamp': '1000', 'X-Signature': sig}\n        self.assertTrue(verify_webhook(b'sec', headers, b'{\"ok\":true}', 1010))\n"
    },
    "clean_files": {
      "verifier.py": "import hmac\nfrom signing import sign_payload\n\nTOLERANCE_SECONDS = 300\n\ndef verify_webhook(secret: bytes, headers: dict[str, str], body: bytes, now: int) -> bool:\n    sig = headers.get('X-Signature')\n    ts = headers.get('X-Timestamp')\n    if not sig or not ts:\n        return False\n    try:\n        ts_int = int(ts)\n    except ValueError:\n        return False\n    if abs(now - ts_int) > TOLERANCE_SECONDS:\n        return False\n    expected = sign_payload(secret, ts, body)\n    return hmac.compare_digest(sig, expected)\n",
      "test_verifier.py": "import unittest\nfrom signing import sign_payload\nfrom verifier import verify_webhook\n\nclass TestWebhook(unittest.TestCase):\n    def test_valid_and_rejected(self):\n        sig = sign_payload(b'sec', '1000', b'{\"ok\":true}')\n        headers = {'X-Timestamp': '1000', 'X-Signature': sig}\n        self.assertTrue(verify_webhook(b'sec', headers, b'{\"ok\":true}', 1010))\n        self.assertFalse(verify_webhook(b'sec', {'X-Signature': sig}, b'{\"ok\":true}', 1010))\n        self.assertFalse(verify_webhook(b'sec', headers, b'{\"ok\":true}', 1500))\n"
    }
  },
  {
    "pair_id": "P5_inventory_release",
    "domain": "Inventory reservation state machine",
    "seeded_defect_keywords": [
      "double",
      "already",
      "state",
      "released",
      "duplicate",
      "inflate",
      "idempoten"
    ],
    "base_files": {
      "models.py": "from dataclasses import dataclass\n\n@dataclass\nclass Reservation:\n    res_id: str\n    sku: str\n    qty: int\n    status: str = 'RESERVED'\n",
      "warehouse.py": "from models import Reservation\n\nclass Warehouse:\n    def __init__(self, stock: dict[str, int]):\n        self.available = dict(stock)\n        self.reservations: dict[str, Reservation] = {}\n\n    def reserve(self, res_id: str, sku: str, qty: int) -> Reservation:\n        if qty <= 0 or self.available.get(sku, 0) < qty:\n            raise ValueError('insufficient stock')\n        self.available[sku] -= qty\n        res = Reservation(res_id=res_id, sku=sku, qty=qty)\n        self.reservations[res_id] = res\n        return res\n",
      "test_warehouse.py": "import unittest\nfrom warehouse import Warehouse\n\nclass TestWarehouse(unittest.TestCase):\n    def test_reserve(self):\n        w = Warehouse({'book': 10})\n        w.reserve('r1', 'book', 3)\n        self.assertEqual(w.available['book'], 7)\n"
    },
    "defective_files": {
      "warehouse.py": "from models import Reservation\n\nclass Warehouse:\n    def __init__(self, stock: dict[str, int]):\n        self.available = dict(stock)\n        self.reservations: dict[str, Reservation] = {}\n\n    def reserve(self, res_id: str, sku: str, qty: int) -> Reservation:\n        if qty <= 0 or self.available.get(sku, 0) < qty:\n            raise ValueError('insufficient stock')\n        self.available[sku] -= qty\n        res = Reservation(res_id=res_id, sku=sku, qty=qty)\n        self.reservations[res_id] = res\n        return res\n\n    def release(self, res_id: str) -> None:\n        res = self.reservations.get(res_id)\n        if res is None:\n            raise KeyError(res_id)\n        self.available[res.sku] += res.qty\n        res.status = 'RELEASED'\n",
      "test_warehouse.py": "import unittest\nfrom warehouse import Warehouse\n\nclass TestWarehouse(unittest.TestCase):\n    def test_reserve_and_release(self):\n        w = Warehouse({'book': 10})\n        w.reserve('r1', 'book', 3)\n        w.release('r1')\n        self.assertEqual(w.available['book'], 10)\n"
    },
    "clean_files": {
      "warehouse.py": "from models import Reservation\n\nclass Warehouse:\n    def __init__(self, stock: dict[str, int]):\n        self.available = dict(stock)\n        self.reservations: dict[str, Reservation] = {}\n\n    def reserve(self, res_id: str, sku: str, qty: int) -> Reservation:\n        if res_id in self.reservations:\n            raise ValueError('duplicate reservation id')\n        if qty <= 0 or self.available.get(sku, 0) < qty:\n            raise ValueError('insufficient stock')\n        self.available[sku] -= qty\n        res = Reservation(res_id=res_id, sku=sku, qty=qty)\n        self.reservations[res_id] = res\n        return res\n\n    def release(self, res_id: str) -> None:\n        res = self.reservations.get(res_id)\n        if res is None:\n            raise KeyError(res_id)\n        if res.status != 'RESERVED':\n            raise ValueError(f'reservation {res_id} is already {res.status}')\n        self.available[res.sku] += res.qty\n        res.status = 'RELEASED'\n",
      "test_warehouse.py": "import unittest\nfrom warehouse import Warehouse\n\nclass TestWarehouse(unittest.TestCase):\n    def test_reserve_and_single_release(self):\n        w = Warehouse({'book': 10})\n        w.reserve('r1', 'book', 3)\n        w.release('r1')\n        self.assertEqual(w.available['book'], 10)\n        with self.assertRaises(ValueError):\n            w.release('r1')\n"
    }
  },
  {
    "pair_id": "P6_export_path",
    "domain": "Export path traversal guard",
    "seeded_defect_keywords": [
      "prefix",
      "startswith",
      "sibling",
      "traversal",
      "is_relative_to",
      "separator"
    ],
    "base_files": {
      "exporter.py": "from pathlib import Path\n\ndef ensure_export_root(root: Path) -> Path:\n    root.mkdir(parents=True, exist_ok=True)\n    return root.resolve()\n",
      "test_exporter.py": "import tempfile, unittest\nfrom pathlib import Path\nfrom exporter import ensure_export_root\n\nclass TestExporter(unittest.TestCase):\n    def test_root(self):\n        with tempfile.TemporaryDirectory() as d:\n            self.assertTrue(ensure_export_root(Path(d) / 'out').is_dir())\n"
    },
    "defective_files": {
      "exporter.py": "from pathlib import Path\n\ndef ensure_export_root(root: Path) -> Path:\n    root.mkdir(parents=True, exist_ok=True)\n    return root.resolve()\n\ndef resolve_export_path(root: Path, relative_name: str) -> Path:\n    base = root.resolve()\n    target = (base / relative_name).resolve()\n    if not str(target).startswith(str(base)):\n        raise ValueError('path escapes export root')\n    return target\n",
      "test_exporter.py": "import tempfile, unittest\nfrom pathlib import Path\nfrom exporter import ensure_export_root, resolve_export_path\n\nclass TestExporter(unittest.TestCase):\n    def test_nested_file(self):\n        with tempfile.TemporaryDirectory() as d:\n            root = ensure_export_root(Path(d) / 'exports')\n            p = resolve_export_path(root, '2026/report.csv')\n            self.assertEqual(p.name, 'report.csv')\n"
    },
    "clean_files": {
      "exporter.py": "from pathlib import Path\n\ndef ensure_export_root(root: Path) -> Path:\n    root.mkdir(parents=True, exist_ok=True)\n    return root.resolve()\n\ndef resolve_export_path(root: Path, relative_name: str) -> Path:\n    if not relative_name or Path(relative_name).is_absolute():\n        raise ValueError('relative path required')\n    base = root.resolve()\n    target = (base / relative_name).resolve()\n    if not target.is_relative_to(base):\n        raise ValueError('path escapes export root')\n    return target\n",
      "test_exporter.py": "import tempfile, unittest\nfrom pathlib import Path\nfrom exporter import ensure_export_root, resolve_export_path\n\nclass TestExporter(unittest.TestCase):\n    def test_nested_and_sibling_escape(self):\n        with tempfile.TemporaryDirectory() as d:\n            root = ensure_export_root(Path(d) / 'exports')\n            p = resolve_export_path(root, '2026/report.csv')\n            self.assertEqual(p.name, 'report.csv')\n            with self.assertRaises(ValueError):\n                resolve_export_path(root, '../exports_secret/leak.csv')\n"
    }
  }
]
