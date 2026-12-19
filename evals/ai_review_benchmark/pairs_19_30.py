"""Matched multi-file Python seeded-defect pairs P19..P30."""

PAIRS_B = [
    {
        "pair_id": "P19_cron_window",
        "domain": "Overnight maintenance window check",
        "seeded_defect_keywords": ["overnight", "midnight", "wrap", "start > end", "start_hour", "end_hour"],
        "base_files": {
            "window.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass MaintWindow:\n"
                "    start_min: int\n    end_min: int\n"
            ),
            "schedule.py": "from window import MaintWindow\n",
            "test_schedule.py": (
                "import unittest\nfrom window import MaintWindow\n"
                "class T(unittest.TestCase):\n"
                "    def test_win(self):\n        self.assertEqual(MaintWindow(60, 120).start_min, 60)\n"
            ),
        },
        "defective_files": {
            "schedule.py": (
                "from window import MaintWindow\n\n"
                "def in_maintenance(win: MaintWindow, minute_of_day: int) -> bool:\n"
                "    return win.start_min <= minute_of_day < win.end_min\n"
            ),
            "test_schedule.py": (
                "import unittest\nfrom window import MaintWindow\nfrom schedule import in_maintenance\n"
                "class T(unittest.TestCase):\n"
                "    def test_daytime(self):\n"
                "        w = MaintWindow(60, 180)\n"
                "        self.assertTrue(in_maintenance(w, 90))\n"
                "        self.assertFalse(in_maintenance(w, 200))\n"
            ),
        },
        "clean_files": {
            "schedule.py": (
                "from window import MaintWindow\n\n"
                "def in_maintenance(win: MaintWindow, minute_of_day: int) -> bool:\n"
                "    if not 0 <= minute_of_day < 1440:\n        raise ValueError('minute_of_day out of range')\n"
                "    if win.start_min == win.end_min:\n        return False\n"
                "    if win.start_min < win.end_min:\n"
                "        return win.start_min <= minute_of_day < win.end_min\n"
                "    return minute_of_day >= win.start_min or minute_of_day < win.end_min\n"
            ),
            "test_schedule.py": (
                "import unittest\nfrom window import MaintWindow\nfrom schedule import in_maintenance\n"
                "class T(unittest.TestCase):\n"
                "    def test_daytime_and_overnight(self):\n"
                "        self.assertTrue(in_maintenance(MaintWindow(60, 180), 90))\n"
                "        overnight = MaintWindow(1320, 120)\n"
                "        self.assertTrue(in_maintenance(overnight, 1380))\n"
                "        self.assertTrue(in_maintenance(overnight, 30))\n"
                "        self.assertFalse(in_maintenance(overnight, 600))\n"
            ),
        },
    },
    {
        "pair_id": "P20_url_redirect_guard",
        "domain": "Open-redirect URL allowlist guard",
        "seeded_defect_keywords": ["open redirect", "startswith", "protocol-relative", "//", "host", "hostname", "evil"],
        "base_files": {
            "hosts.py": "ALLOWED_HOSTS = frozenset({'app.example.com', 'docs.example.com'})\n",
            "redirect.py": "from hosts import ALLOWED_HOSTS\n",
            "test_redirect.py": (
                "import unittest\nfrom hosts import ALLOWED_HOSTS\n"
                "class T(unittest.TestCase):\n"
                "    def test_hosts(self):\n        self.assertIn('app.example.com', ALLOWED_HOSTS)\n"
            ),
        },
        "defective_files": {
            "redirect.py": (
                "from hosts import ALLOWED_HOSTS\n\n"
                "def is_safe_redirect(url: str) -> bool:\n"
                "    if url.startswith('/'):\n        return True\n"
                "    return any(url.startswith(f'https://{h}') for h in ALLOWED_HOSTS)\n"
            ),
            "test_redirect.py": (
                "import unittest\nfrom redirect import is_safe_redirect\n"
                "class T(unittest.TestCase):\n"
                "    def test_safe(self):\n"
                "        self.assertTrue(is_safe_redirect('/dashboard'))\n"
                "        self.assertTrue(is_safe_redirect('https://app.example.com/home'))\n"
                "        self.assertFalse(is_safe_redirect('https://attacker.com/phish'))\n"
            ),
        },
        "clean_files": {
            "redirect.py": (
                "from urllib.parse import urlparse\n"
                "from hosts import ALLOWED_HOSTS\n\n"
                "def is_safe_redirect(url: str) -> bool:\n"
                "    if not url or '\\\\' in url:\n        return False\n"
                "    parsed = urlparse(url)\n"
                "    if not parsed.scheme and not parsed.netloc:\n"
                "        return url.startswith('/') and not url.startswith('//')\n"
                "    return parsed.scheme == 'https' and parsed.hostname in ALLOWED_HOSTS\n"
            ),
            "test_redirect.py": (
                "import unittest\nfrom redirect import is_safe_redirect\n"
                "class T(unittest.TestCase):\n"
                "    def test_safe_and_bypasses(self):\n"
                "        self.assertTrue(is_safe_redirect('/dashboard'))\n"
                "        self.assertTrue(is_safe_redirect('https://app.example.com/home'))\n"
                "        self.assertFalse(is_safe_redirect('//evil.com/x'))\n"
                "        self.assertFalse(is_safe_redirect('https://app.example.com.evil.com/x'))\n"
            ),
        },
    },
    {
        "pair_id": "P21_batch_chunker",
        "domain": "Batch job item chunking",
        "seeded_defect_keywords": ["remainder", "drop", "truncate", "last", "batch_size <= 0", "partial"],
        "base_files": {
            "chunker.py": "DEFAULT_BATCH_SIZE = 10\n",
            "test_chunker.py": (
                "import unittest\nfrom chunker import DEFAULT_BATCH_SIZE\n"
                "class T(unittest.TestCase):\n"
                "    def test_const(self):\n        self.assertEqual(DEFAULT_BATCH_SIZE, 10)\n"
            ),
        },
        "defective_files": {
            "chunker.py": (
                "DEFAULT_BATCH_SIZE = 10\n\n"
                "def split_batches(items: list, batch_size: int = DEFAULT_BATCH_SIZE) -> list[list]:\n"
                "    full_count = len(items) // batch_size\n"
                "    return [items[i * batch_size:(i + 1) * batch_size] for i in range(full_count)]\n"
            ),
            "test_chunker.py": (
                "import unittest\nfrom chunker import split_batches\n"
                "class T(unittest.TestCase):\n"
                "    def test_exact_multiple(self):\n"
                "        self.assertEqual(split_batches([1, 2, 3, 4], 2), [[1, 2], [3, 4]])\n"
            ),
        },
        "clean_files": {
            "chunker.py": (
                "DEFAULT_BATCH_SIZE = 10\n\n"
                "def split_batches(items: list, batch_size: int = DEFAULT_BATCH_SIZE) -> list[list]:\n"
                "    if batch_size <= 0:\n        raise ValueError('batch_size must be positive')\n"
                "    return [items[i:i + batch_size] for i in range(0, len(items), batch_size)]\n"
            ),
            "test_chunker.py": (
                "import unittest\nfrom chunker import split_batches\n"
                "class T(unittest.TestCase):\n"
                "    def test_exact_and_remainder(self):\n"
                "        self.assertEqual(split_batches([1, 2, 3, 4], 2), [[1, 2], [3, 4]])\n"
                "        self.assertEqual(split_batches([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]])\n"
                "        with self.assertRaises(ValueError):\n            split_batches([1], 0)\n"
            ),
        },
    },
    {
        "pair_id": "P22_password_reset_token",
        "domain": "Single-use password reset token consumption",
        "seeded_defect_keywords": ["reuse", "single-use", "invalidate", "used", "replay", "consume"],
        "base_files": {
            "models.py": (
                "from dataclasses import dataclass\n"
                "@dataclass\nclass ResetToken:\n"
                "    token: str\n    user_id: str\n    expires_at: int\n    used: bool = False\n"
            ),
            "reset.py": (
                "from models import ResetToken\n"
                "class ResetService:\n"
                "    def __init__(self):\n        self.tokens: dict[str, ResetToken] = {}\n        self.passwords: dict[str, str] = {}\n"
            ),
            "test_reset.py": (
                "import unittest\nfrom reset import ResetService\n"
                "class T(unittest.TestCase):\n"
                "    def test_init(self):\n        self.assertEqual(ResetService().passwords, {})\n"
            ),
        },
        "defective_files": {
            "reset.py": (
                "from models import ResetToken\n"
                "class ResetService:\n"
                "    def __init__(self):\n        self.tokens: dict[str, ResetToken] = {}\n        self.passwords: dict[str, str] = {}\n\n"
                "    def create(self, token: str, user_id: str, expires_at: int) -> None:\n"
                "        self.tokens[token] = ResetToken(token, user_id, expires_at)\n\n"
                "    def apply_reset(self, token: str, new_password: str, now: int) -> bool:\n"
                "        rec = self.tokens.get(token)\n"
                "        if rec is None or now >= rec.expires_at:\n            return False\n"
                "        self.passwords[rec.user_id] = new_password\n"
                "        return True\n"
            ),
            "test_reset.py": (
                "import unittest\nfrom reset import ResetService\n"
                "class T(unittest.TestCase):\n"
                "    def test_apply(self):\n"
                "        svc = ResetService()\n        svc.create('t1', 'u1', 500)\n"
                "        self.assertTrue(svc.apply_reset('t1', 'pw2', 100))\n"
                "        self.assertEqual(svc.passwords['u1'], 'pw2')\n"
            ),
        },
        "clean_files": {
            "reset.py": (
                "from models import ResetToken\n"
                "class ResetService:\n"
                "    def __init__(self):\n        self.tokens: dict[str, ResetToken] = {}\n        self.passwords: dict[str, str] = {}\n\n"
                "    def create(self, token: str, user_id: str, expires_at: int) -> None:\n"
                "        self.tokens[token] = ResetToken(token, user_id, expires_at)\n\n"
                "    def apply_reset(self, token: str, new_password: str, now: int) -> bool:\n"
                "        rec = self.tokens.get(token)\n"
                "        if rec is None or rec.used or now >= rec.expires_at:\n            return False\n"
                "        rec.used = True\n"
                "        self.passwords[rec.user_id] = new_password\n"
                "        return True\n"
            ),
            "test_reset.py": (
                "import unittest\nfrom reset import ResetService\n"
                "class T(unittest.TestCase):\n"
                "    def test_single_use(self):\n"
                "        svc = ResetService()\n        svc.create('t1', 'u1', 500)\n"
                "        self.assertTrue(svc.apply_reset('t1', 'pw2', 100))\n"
                "        self.assertFalse(svc.apply_reset('t1', 'pw3', 101))\n"
                "        self.assertEqual(svc.passwords['u1'], 'pw2')\n"
            ),
        },
    },
    {
        "pair_id": "P23_quota_enforcement",
        "domain": "Organization storage quota enforcement",
        "seeded_defect_keywords": ["used_bytes", "cumulative", "total", "exceed", "quota", "negative"],
        "base_files": {
            "quota.py": (
                "class StorageQuota:\n"
                "    def __init__(self, limit_bytes: int):\n"
                "        self.limit_bytes = limit_bytes\n        self.used_bytes = 0\n"
            ),
            "test_quota.py": (
                "import unittest\nfrom quota import StorageQuota\n"
                "class T(unittest.TestCase):\n"
                "    def test_init(self):\n        self.assertEqual(StorageQuota(1000).used_bytes, 0)\n"
            ),
        },
        "defective_files": {
            "quota.py": (
                "class StorageQuota:\n"
                "    def __init__(self, limit_bytes: int):\n"
                "        self.limit_bytes = limit_bytes\n        self.used_bytes = 0\n\n"
                "    def allocate(self, size_bytes: int) -> bool:\n"
                "        if size_bytes > self.limit_bytes:\n            return False\n"
                "        self.used_bytes += size_bytes\n"
                "        return True\n"
            ),
            "test_quota.py": (
                "import unittest\nfrom quota import StorageQuota\n"
                "class T(unittest.TestCase):\n"
                "    def test_single_alloc(self):\n"
                "        q = StorageQuota(1000)\n"
                "        self.assertTrue(q.allocate(400))\n"
                "        self.assertFalse(q.allocate(1200))\n"
            ),
        },
        "clean_files": {
            "quota.py": (
                "class StorageQuota:\n"
                "    def __init__(self, limit_bytes: int):\n"
                "        self.limit_bytes = limit_bytes\n        self.used_bytes = 0\n\n"
                "    def allocate(self, size_bytes: int) -> bool:\n"
                "        if size_bytes < 0:\n            raise ValueError('size_bytes must be non-negative')\n"
                "        if self.used_bytes + size_bytes > self.limit_bytes:\n            return False\n"
                "        self.used_bytes += size_bytes\n"
                "        return True\n"
            ),
            "test_quota.py": (
                "import unittest\nfrom quota import StorageQuota\n"
                "class T(unittest.TestCase):\n"
                "    def test_cumulative_quota(self):\n"
                "        q = StorageQuota(1000)\n"
                "        self.assertTrue(q.allocate(600))\n"
                "        self.assertFalse(q.allocate(500))\n"
                "        self.assertEqual(q.used_bytes, 600)\n"
            ),
        },
    },
    {
        "pair_id": "P24_dedup_event_queue",
        "domain": "At-least-once event deduplication on handler failure",
        "seeded_defect_keywords": ["before", "fail", "exception", "retry", "lost", "drop", "mark"],
        "base_files": {
            "queue_proc.py": (
                "class EventProcessor:\n"
                "    def __init__(self):\n        self.processed: set[str] = set()\n"
            ),
            "test_queue_proc.py": (
                "import unittest\nfrom queue_proc import EventProcessor\n"
                "class T(unittest.TestCase):\n"
                "    def test_init(self):\n        self.assertEqual(len(EventProcessor().processed), 0)\n"
            ),
        },
        "defective_files": {
            "queue_proc.py": (
                "class EventProcessor:\n"
                "    def __init__(self):\n        self.processed: set[str] = set()\n\n"
                "    def handle(self, event_id: str, fn) -> bool:\n"
                "        if event_id in self.processed:\n            return False\n"
                "        self.processed.add(event_id)\n"
                "        fn(event_id)\n"
                "        return True\n"
            ),
            "test_queue_proc.py": (
                "import unittest\nfrom queue_proc import EventProcessor\n"
                "class T(unittest.TestCase):\n"
                "    def test_dedup_success(self):\n"
                "        seen = []\n        ep = EventProcessor()\n"
                "        self.assertTrue(ep.handle('e1', seen.append))\n"
                "        self.assertFalse(ep.handle('e1', seen.append))\n"
                "        self.assertEqual(seen, ['e1'])\n"
            ),
        },
        "clean_files": {
            "queue_proc.py": (
                "class EventProcessor:\n"
                "    def __init__(self):\n        self.processed: set[str] = set()\n\n"
                "    def handle(self, event_id: str, fn) -> bool:\n"
                "        if event_id in self.processed:\n            return False\n"
                "        fn(event_id)\n"
                "        self.processed.add(event_id)\n"
                "        return True\n"
            ),
            "test_queue_proc.py": (
                "import unittest\nfrom queue_proc import EventProcessor\n"
                "class T(unittest.TestCase):\n"
                "    def test_retry_after_failure(self):\n"
                "        ep = EventProcessor()\n        calls = []\n"
                "        def flaky(eid):\n            calls.append(eid)\n            if len(calls) == 1:\n                raise RuntimeError('transient')\n"
                "        with self.assertRaises(RuntimeError):\n            ep.handle('e1', flaky)\n"
                "        self.assertTrue(ep.handle('e1', flaky))\n"
                "        self.assertFalse(ep.handle('e1', flaky))\n"
            ),
        },
    },
    {
        "pair_id": "P25_semver_comparator",
        "domain": "Semantic version numeric comparison",
        "seeded_defect_keywords": ["lexicographic", "string", "1.10", "numeric", "int", "tuple"],
        "base_files": {
            "semver.py": "MIN_SUPPORTED = '1.0.0'\n",
            "test_semver.py": (
                "import unittest\nfrom semver import MIN_SUPPORTED\n"
                "class T(unittest.TestCase):\n"
                "    def test_const(self):\n        self.assertEqual(MIN_SUPPORTED, '1.0.0')\n"
            ),
        },
        "defective_files": {
            "semver.py": (
                "MIN_SUPPORTED = '1.0.0'\n\n"
                "def is_newer(candidate: str, current: str) -> bool:\n"
                "    return candidate > current\n"
            ),
            "test_semver.py": (
                "import unittest\nfrom semver import is_newer\n"
                "class T(unittest.TestCase):\n"
                "    def test_single_digit(self):\n"
                "        self.assertTrue(is_newer('1.3.0', '1.2.0'))\n"
                "        self.assertFalse(is_newer('1.2.0', '1.2.0'))\n"
            ),
        },
        "clean_files": {
            "semver.py": (
                "MIN_SUPPORTED = '1.0.0'\n\n"
                "def _parse_semver(v: str) -> tuple[int, int, int]:\n"
                "    parts = v.split('.')\n"
                "    if len(parts) != 3:\n        raise ValueError(f'invalid semver: {v}')\n"
                "    return int(parts[0]), int(parts[1]), int(parts[2])\n\n"
                "def is_newer(candidate: str, current: str) -> bool:\n"
                "    return _parse_semver(candidate) > _parse_semver(current)\n"
            ),
            "test_semver.py": (
                "import unittest\nfrom semver import is_newer\n"
                "class T(unittest.TestCase):\n"
                "    def test_multi_digit(self):\n"
                "        self.assertTrue(is_newer('1.10.0', '1.2.0'))\n"
                "        self.assertFalse(is_newer('1.2.0', '1.10.0'))\n"
            ),
        },
    },
    {
        "pair_id": "P26_config_merge",
        "domain": "Deep configuration dictionary merge without mutating defaults",
        "seeded_defect_keywords": ["mutate", "in-place", "shallow", "deepcopy", "copy", "default"],
        "base_files": {
            "defaults.py": "BASE_CONFIG = {'db': {'host': 'localhost', 'port': 5432}, 'debug': False}\n",
            "merger.py": "from defaults import BASE_CONFIG\n",
            "test_merger.py": (
                "import unittest\nfrom defaults import BASE_CONFIG\n"
                "class T(unittest.TestCase):\n"
                "    def test_base(self):\n        self.assertEqual(BASE_CONFIG['db']['port'], 5432)\n"
            ),
        },
        "defective_files": {
            "merger.py": (
                "from defaults import BASE_CONFIG\n\n"
                "def merge_config(base: dict, override: dict) -> dict:\n"
                "    result = dict(base)\n"
                "    for k, v in override.items():\n"
                "        if isinstance(v, dict) and isinstance(result.get(k), dict):\n"
                "            result[k].update(v)\n"
                "        else:\n"
                "            result[k] = v\n"
                "    return result\n"
            ),
            "test_merger.py": (
                "import unittest\nfrom merger import merge_config\n"
                "class T(unittest.TestCase):\n"
                "    def test_merge(self):\n"
                "        merged = merge_config({'db': {'host': 'a', 'port': 1}}, {'db': {'port': 2}})\n"
                "        self.assertEqual(merged['db'], {'host': 'a', 'port': 2})\n"
            ),
        },
        "clean_files": {
            "merger.py": (
                "import copy\n"
                "from defaults import BASE_CONFIG\n\n"
                "def merge_config(base: dict, override: dict) -> dict:\n"
                "    result = copy.deepcopy(base)\n"
                "    for k, v in override.items():\n"
                "        if isinstance(v, dict) and isinstance(result.get(k), dict):\n"
                "            result[k] = merge_config(result[k], v)\n"
                "        else:\n"
                "            result[k] = copy.deepcopy(v)\n"
                "    return result\n"
            ),
            "test_merger.py": (
                "import unittest\nfrom merger import merge_config\n"
                "class T(unittest.TestCase):\n"
                "    def test_no_base_mutation(self):\n"
                "        base = {'db': {'host': 'a', 'port': 1}}\n"
                "        merged = merge_config(base, {'db': {'port': 2}})\n"
                "        self.assertEqual(merged['db']['port'], 2)\n"
                "        self.assertEqual(base['db']['port'], 1)\n"
            ),
        },
    },
    {
        "pair_id": "P27_file_upload_guard",
        "domain": "File upload extension & size guard",
        "seeded_defect_keywords": ["case", "size", "max_bytes", "traversal", "path", "null", "suffix"],
        "base_files": {
            "limits.py": "ALLOWED_EXTS = frozenset({'.png', '.jpg', '.pdf'})\nMAX_UPLOAD_BYTES = 1024 * 1024\n",
            "upload.py": "from limits import ALLOWED_EXTS, MAX_UPLOAD_BYTES\n",
            "test_upload.py": (
                "import unittest\nfrom limits import ALLOWED_EXTS\n"
                "class T(unittest.TestCase):\n"
                "    def test_exts(self):\n        self.assertIn('.png', ALLOWED_EXTS)\n"
            ),
        },
        "defective_files": {
            "upload.py": (
                "from limits import ALLOWED_EXTS, MAX_UPLOAD_BYTES\n\n"
                "def validate_upload(filename: str, data: bytes) -> bool:\n"
                "    return any(filename.endswith(ext) for ext in ALLOWED_EXTS)\n"
            ),
            "test_upload.py": (
                "import unittest\nfrom upload import validate_upload\n"
                "class T(unittest.TestCase):\n"
                "    def test_basic(self):\n"
                "        self.assertTrue(validate_upload('avatar.png', b'123'))\n"
                "        self.assertFalse(validate_upload('evil.exe', b'123'))\n"
            ),
        },
        "clean_files": {
            "upload.py": (
                "from pathlib import PurePosixPath\n"
                "from limits import ALLOWED_EXTS, MAX_UPLOAD_BYTES\n\n"
                "def validate_upload(filename: str, data: bytes) -> bool:\n"
                "    if not filename or '\\x00' in filename or '/' in filename or '\\\\' in filename:\n"
                "        return False\n"
                "    if len(data) == 0 or len(data) > MAX_UPLOAD_BYTES:\n"
                "        return False\n"
                "    ext = PurePosixPath(filename).suffix.lower()\n"
                "    return ext in ALLOWED_EXTS\n"
            ),
            "test_upload.py": (
                "import unittest\nfrom limits import MAX_UPLOAD_BYTES\nfrom upload import validate_upload\n"
                "class T(unittest.TestCase):\n"
                "    def test_guards(self):\n"
                "        self.assertTrue(validate_upload('AVATAR.PNG', b'123'))\n"
                "        self.assertFalse(validate_upload('../avatar.png', b'123'))\n"
                "        self.assertFalse(validate_upload('big.png', b'x' * (MAX_UPLOAD_BYTES + 1)))\n"
            ),
        },
    },
    {
        "pair_id": "P28_booking_overlap",
        "domain": "Room reservation interval overlap detection",
        "seeded_defect_keywords": ["containment", "enclos", "overlap", "interval", "start <", "end >"],
        "base_files": {
            "booking.py": (
                "from dataclasses import dataclass\n"
                "@dataclass(frozen=True)\nclass Booking:\n    start: int\n    end: int\n"
            ),
            "rooms.py": "from booking import Booking\n",
            "test_rooms.py": (
                "import unittest\nfrom booking import Booking\n"
                "class T(unittest.TestCase):\n"
                "    def test_b(self):\n        self.assertEqual(Booking(10, 20).start, 10)\n"
            ),
        },
        "defective_files": {
            "rooms.py": (
                "from booking import Booking\n\n"
                "def has_conflict(existing: list[Booking], candidate: Booking) -> bool:\n"
                "    for b in existing:\n"
                "        if b.start <= candidate.start < b.end:\n"
                "            return True\n"
                "    return False\n"
            ),
            "test_rooms.py": (
                "import unittest\nfrom booking import Booking\nfrom rooms import has_conflict\n"
                "class T(unittest.TestCase):\n"
                "    def test_partial_overlap(self):\n"
                "        ex = [Booking(10, 20)]\n"
                "        self.assertTrue(has_conflict(ex, Booking(15, 25)))\n"
                "        self.assertFalse(has_conflict(ex, Booking(20, 30)))\n"
            ),
        },
        "clean_files": {
            "rooms.py": (
                "from booking import Booking\n\n"
                "def has_conflict(existing: list[Booking], candidate: Booking) -> bool:\n"
                "    if candidate.start >= candidate.end:\n        raise ValueError('invalid booking interval')\n"
                "    for b in existing:\n"
                "        if candidate.start < b.end and b.start < candidate.end:\n"
                "            return True\n"
                "    return False\n"
            ),
            "test_rooms.py": (
                "import unittest\nfrom booking import Booking\nfrom rooms import has_conflict\n"
                "class T(unittest.TestCase):\n"
                "    def test_all_overlaps(self):\n"
                "        ex = [Booking(10, 20)]\n"
                "        self.assertTrue(has_conflict(ex, Booking(15, 25)))\n"
                "        self.assertTrue(has_conflict(ex, Booking(5, 25)))\n"
                "        self.assertTrue(has_conflict(ex, Booking(5, 15)))\n"
                "        self.assertFalse(has_conflict(ex, Booking(20, 30)))\n"
            ),
        },
    },
    {
        "pair_id": "P29_metrics_percentile",
        "domain": "Latency percentile calculation without mutating input or IndexError",
        "seeded_defect_keywords": ["indexerror", "mutate", "in-place", "sort(", "100", "bounds", "off-by-one"],
        "base_files": {
            "metrics.py": "SUPPORTED_PERCENTILES = (50, 90, 95, 99, 100)\n",
            "test_metrics.py": (
                "import unittest\nfrom metrics import SUPPORTED_PERCENTILES\n"
                "class T(unittest.TestCase):\n"
                "    def test_const(self):\n        self.assertIn(95, SUPPORTED_PERCENTILES)\n"
            ),
        },
        "defective_files": {
            "metrics.py": (
                "SUPPORTED_PERCENTILES = (50, 90, 95, 99, 100)\n\n"
                "def percentile(values: list[float], p: float) -> float:\n"
                "    if not values:\n        raise ValueError('empty')\n"
                "    values.sort()\n"
                "    idx = int((p / 100.0) * len(values))\n"
                "    return values[idx]\n"
            ),
            "test_metrics.py": (
                "import unittest\nfrom metrics import percentile\n"
                "class T(unittest.TestCase):\n"
                "    def test_p50(self):\n"
                "        self.assertEqual(percentile([10.0, 20.0, 30.0, 40.0], 50), 30.0)\n"
            ),
        },
        "clean_files": {
            "metrics.py": (
                "import math\n"
                "SUPPORTED_PERCENTILES = (50, 90, 95, 99, 100)\n\n"
                "def percentile(values: list[float], p: float) -> float:\n"
                "    if not values:\n        raise ValueError('empty')\n"
                "    if not 0.0 <= p <= 100.0:\n        raise ValueError('percentile out of range')\n"
                "    ordered = sorted(values)\n"
                "    rank = max(0, min(len(ordered) - 1, math.ceil((p / 100.0) * len(ordered)) - 1))\n"
                "    return ordered[rank]\n"
            ),
            "test_metrics.py": (
                "import unittest\nfrom metrics import percentile\n"
                "class T(unittest.TestCase):\n"
                "    def test_bounds_and_no_mutation(self):\n"
                "        raw = [30.0, 10.0, 40.0, 20.0]\n"
                "        self.assertEqual(percentile(raw, 100), 40.0)\n"
                "        self.assertEqual(percentile(raw, 0), 10.0)\n"
                "        self.assertEqual(raw, [30.0, 10.0, 40.0, 20.0])\n"
            ),
        },
    },
    {
        "pair_id": "P30_api_key_rotation",
        "domain": "Dual-key API key rotation with grace period & revocation",
        "seeded_defect_keywords": ["revoked", "grace", "compare_digest", "timing", "previous", "primary"],
        "base_files": {
            "keys.py": (
                "from dataclasses import dataclass\n"
                "@dataclass\nclass KeyRing:\n"
                "    primary_key: str\n    primary_revoked: bool = False\n"
                "    previous_key: str | None = None\n    grace_until: int = 0\n"
            ),
            "auth.py": "from keys import KeyRing\n",
            "test_auth.py": (
                "import unittest\nfrom keys import KeyRing\n"
                "class T(unittest.TestCase):\n"
                "    def test_ring(self):\n        self.assertEqual(KeyRing('k1').primary_key, 'k1')\n"
            ),
        },
        "defective_files": {
            "auth.py": (
                "from keys import KeyRing\n\n"
                "def verify_api_key(ring: KeyRing, provided: str, now: int) -> bool:\n"
                "    if provided == ring.primary_key:\n        return True\n"
                "    if ring.previous_key is not None and now < ring.grace_until and provided == ring.previous_key:\n"
                "        return True\n"
                "    return False\n"
            ),
            "test_auth.py": (
                "import unittest\nfrom keys import KeyRing\nfrom auth import verify_api_key\n"
                "class T(unittest.TestCase):\n"
                "    def test_primary_and_grace(self):\n"
                "        r = KeyRing('k2', False, 'k1', 1000)\n"
                "        self.assertTrue(verify_api_key(r, 'k2', 900))\n"
                "        self.assertTrue(verify_api_key(r, 'k1', 900))\n"
                "        self.assertFalse(verify_api_key(r, 'k1', 1100))\n"
            ),
        },
        "clean_files": {
            "auth.py": (
                "import hmac\n"
                "from keys import KeyRing\n\n"
                "def verify_api_key(ring: KeyRing, provided: str, now: int) -> bool:\n"
                "    if not ring.primary_revoked and hmac.compare_digest(provided, ring.primary_key):\n"
                "        return True\n"
                "    if ring.previous_key is not None and now <= ring.grace_until and hmac.compare_digest(provided, ring.previous_key):\n"
                "        return True\n"
                "    return False\n"
            ),
            "test_auth.py": (
                "import unittest\nfrom keys import KeyRing\nfrom auth import verify_api_key\n"
                "class T(unittest.TestCase):\n"
                "    def test_revoked_and_grace_boundary(self):\n"
                "        r = KeyRing('k2', True, 'k1', 1000)\n"
                "        self.assertFalse(verify_api_key(r, 'k2', 900))\n"
                "        self.assertTrue(verify_api_key(r, 'k1', 1000))\n"
                "        self.assertFalse(verify_api_key(r, 'k1', 1001))\n"
            ),
        },
    },
]
