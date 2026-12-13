from __future__ import annotations

from pydantic import BaseModel, Field


class EvalTask(BaseModel):
    task_id: str
    title: str
    problem_statement: str
    files: dict[str, str]
    hidden_tests: dict[str, str]
    target_file: str
    reference_old: str
    reference_new: str
    tags: list[str] = Field(default_factory=list)


BUILTIN_TASKS: list[EvalTask] = [
    EvalTask(
        task_id="pagination_off_by_one",
        title="Fix pagination slice and has_next boundary",
        problem_statement=(
            "In `src/pagination.py`, `paginate(items, page, page_size)` returns wrong items for page >= 2 "
            "and miscomputes `has_next` when `page * page_size == len(items)`. Fix `paginate` so 1-based "
            "paging returns exact slices and accurate `has_next`."
        ),
        files={
            "src/__init__.py": "",
            "src/pagination.py": (
                "def paginate(items: list, page: int, page_size: int) -> dict:\n"
                "    if page < 1 or page_size < 1:\n"
                "        raise ValueError('page and page_size must be >= 1')\n"
                "    start = page * page_size\n"
                "    end = start + page_size\n"
                "    return {\n"
                "        'items': items[start:end],\n"
                "        'page': page,\n"
                "        'has_next': end <= len(items),\n"
                "    }\n"
            ),
        },
        hidden_tests={
            "tests/__init__.py": "",
            "tests/test_eval_pagination.py": (
                "import unittest\n"
                "from src.pagination import paginate\n\n"
                "class TestPagination(unittest.TestCase):\n"
                "    def test_pages(self):\n"
                "        data = [1, 2, 3, 4]\n"
                "        p1 = paginate(data, 1, 2)\n"
                "        self.assertEqual(p1['items'], [1, 2])\n"
                "        self.assertTrue(p1['has_next'])\n"
                "        p2 = paginate(data, 2, 2)\n"
                "        self.assertEqual(p2['items'], [3, 4])\n"
                "        self.assertFalse(p2['has_next'])\n"
            ),
        },
        target_file="src/pagination.py",
        reference_old=(
            "    start = page * page_size\n"
            "    end = start + page_size\n"
            "    return {\n"
            "        'items': items[start:end],\n"
            "        'page': page,\n"
            "        'has_next': end <= len(items),\n"
            "    }"
        ),
        reference_new=(
            "    start = (page - 1) * page_size\n"
            "    end = start + page_size\n"
            "    return {\n"
            "        'items': items[start:end],\n"
            "        'page': page,\n"
            "        'has_next': end < len(items),\n"
            "    }"
        ),
        tags=["logic", "boundary"],
    ),
    EvalTask(
        task_id="invoice_discount_tax",
        title="Apply discount before tax in invoice total",
        problem_statement=(
            "In `src/billing.py`, `calculate_total(subtotal, discount_rate, tax_rate)` currently applies "
            "tax before discount and returns unrounded floats. Discount must be applied to subtotal first, "
            "then tax applied to the discounted amount, rounded to 2 decimal places."
        ),
        files={
            "src/__init__.py": "",
            "src/billing.py": (
                "def calculate_total(subtotal: float, discount_rate: float = 0.0, tax_rate: float = 0.0) -> float:\n"
                "    taxed = subtotal * (1.0 + tax_rate)\n"
                "    return taxed - (subtotal * discount_rate)\n"
            ),
        },
        hidden_tests={
            "tests/__init__.py": "",
            "tests/test_eval_billing.py": (
                "import unittest\n"
                "from src.billing import calculate_total\n\n"
                "class TestBilling(unittest.TestCase):\n"
                "    def test_discount_then_tax(self):\n"
                "        # 100 * (1 - 0.2) = 80; 80 * 1.1 = 88.0\n"
                "        self.assertEqual(calculate_total(100.0, 0.2, 0.1), 88.0)\n"
                "        self.assertEqual(calculate_total(33.33, 0.1, 0.075), 32.25)\n"
            ),
        },
        target_file="src/billing.py",
        reference_old=(
            "    taxed = subtotal * (1.0 + tax_rate)\n"
            "    return taxed - (subtotal * discount_rate)"
        ),
        reference_new=(
            "    discounted = subtotal * (1.0 - discount_rate)\n"
            "    return round(discounted * (1.0 + tax_rate), 2)"
        ),
        tags=["business-logic"],
    ),
    EvalTask(
        task_id="lru_cache_eviction",
        title="Fix LRU cache eviction order on get()",
        problem_statement=(
            "In `src/cache.py`, `LRUCache.get(key)` returns the value but fails to refresh recency, "
            "causing frequently accessed keys to be evicted prematurely. Fix `LRUCache.get`."
        ),
        files={
            "src/__init__.py": "",
            "src/cache.py": (
                "from collections import OrderedDict\n\n"
                "class LRUCache:\n"
                "    def __init__(self, capacity: int) -> None:\n"
                "        self.capacity = capacity\n"
                "        self._data: OrderedDict = OrderedDict()\n\n"
                "    def get(self, key: str):\n"
                "        if key not in self._data:\n"
                "            return None\n"
                "        return self._data[key]\n\n"
                "    def put(self, key: str, value) -> None:\n"
                "        if key in self._data:\n"
                "            self._data.move_to_end(key)\n"
                "        self._data[key] = value\n"
                "        if len(self._data) > self.capacity:\n"
                "            self._data.popitem(last=False)\n"
            ),
        },
        hidden_tests={
            "tests/__init__.py": "",
            "tests/test_eval_cache.py": (
                "import unittest\n"
                "from src.cache import LRUCache\n\n"
                "class TestLRU(unittest.TestCase):\n"
                "    def test_get_refreshes_recency(self):\n"
                "        c = LRUCache(2)\n"
                "        c.put('a', 1)\n"
                "        c.put('b', 2)\n"
                "        self.assertEqual(c.get('a'), 1)\n"
                "        c.put('c', 3)\n"
                "        self.assertIsNone(c.get('b'))\n"
                "        self.assertEqual(c.get('a'), 1)\n"
            ),
        },
        target_file="src/cache.py",
        reference_old=(
            "    def get(self, key: str):\n"
            "        if key not in self._data:\n"
            "            return None\n"
            "        return self._data[key]"
        ),
        reference_new=(
            "    def get(self, key: str):\n"
            "        if key not in self._data:\n"
            "            return None\n"
            "        self._data.move_to_end(key)\n"
            "        return self._data[key]"
        ),
        tags=["data-structure"],
    ),
    EvalTask(
        task_id="deep_merge_mutation",
        title="Prevent deep_merge from mutating input dicts",
        problem_statement=(
            "In `src/config_merge.py`, `deep_merge(base, override)` mutates nested dictionaries in `base` "
            "in place. Fix it so neither `base` nor `override` is mutated."
        ),
        files={
            "src/__init__.py": "",
            "src/config_merge.py": (
                "def deep_merge(base: dict, override: dict) -> dict:\n"
                "    result = dict(base)\n"
                "    for key, value in override.items():\n"
                "        if isinstance(result.get(key), dict) and isinstance(value, dict):\n"
                "            result[key].update(value)\n"
                "        else:\n"
                "            result[key] = value\n"
                "    return result\n"
            ),
        },
        hidden_tests={
            "tests/__init__.py": "",
            "tests/test_eval_merge.py": (
                "import unittest\n"
                "from src.config_merge import deep_merge\n\n"
                "class TestMerge(unittest.TestCase):\n"
                "    def test_no_input_mutation(self):\n"
                "        base = {'db': {'host': 'localhost', 'port': 5432}}\n"
                "        merged = deep_merge(base, {'db': {'port': 6432}})\n"
                "        self.assertEqual(merged['db']['port'], 6432)\n"
                "        self.assertEqual(base['db']['port'], 5432)\n"
            ),
        },
        target_file="src/config_merge.py",
        reference_old=(
            "def deep_merge(base: dict, override: dict) -> dict:\n"
            "    result = dict(base)\n"
            "    for key, value in override.items():\n"
            "        if isinstance(result.get(key), dict) and isinstance(value, dict):\n"
            "            result[key].update(value)\n"
            "        else:\n"
            "            result[key] = value\n"
            "    return result"
        ),
        reference_new=(
            "import copy\n\n"
            "def deep_merge(base: dict, override: dict) -> dict:\n"
            "    result = copy.deepcopy(base)\n"
            "    for key, value in override.items():\n"
            "        if isinstance(result.get(key), dict) and isinstance(value, dict):\n"
            "            result[key] = deep_merge(result[key], value)\n"
            "        else:\n"
            "            result[key] = copy.deepcopy(value)\n"
            "    return result"
        ),
        tags=["immutability"],
    ),
    EvalTask(
        task_id="semver_comparator",
        title="Sort semantic versions numerically instead of lexicographically",
        problem_statement=(
            "In `src/semver.py`, `sort_versions(versions)` sorts strings lexicographically so `'1.10.0'` "
            "comes before `'1.2.0'`. Fix it to sort by integer `(major, minor, patch)` tuples."
        ),
        files={
            "src/__init__.py": "",
            "src/semver.py": (
                "def sort_versions(versions: list[str]) -> list[str]:\n"
                "    return sorted(versions)\n"
            ),
        },
        hidden_tests={
            "tests/__init__.py": "",
            "tests/test_eval_semver.py": (
                "import unittest\n"
                "from src.semver import sort_versions\n\n"
                "class TestSemver(unittest.TestCase):\n"
                "    def test_numeric_sort(self):\n"
                "        self.assertEqual(sort_versions(['1.10.0', '1.2.0', '1.2.10', '1.2.3']), ['1.2.0', '1.2.3', '1.2.10', '1.10.0'])\n"
            ),
        },
        target_file="src/semver.py",
        reference_old="    return sorted(versions)",
        reference_new="    return sorted(versions, key=lambda v: tuple(int(part) for part in v.lstrip('v').split('.')))",
        tags=["parsing"],
    ),
    EvalTask(
        task_id="retry_backoff_cap",
        title="Clamp exponential backoff delay to max_delay",
        problem_statement=(
            "In `src/backoff.py`, `compute_backoff(attempt, base_delay, max_delay)` grows unboundedly "
            "and ignores `max_delay`. Fix it so negative attempts clamp to 0 and returned delay never exceeds `max_delay`."
        ),
        files={
            "src/__init__.py": "",
            "src/backoff.py": (
                "def compute_backoff(attempt: int, base_delay: float = 0.5, max_delay: float = 10.0) -> float:\n"
                "    return base_delay * (2 ** attempt)\n"
            ),
        },
        hidden_tests={
            "tests/__init__.py": "",
            "tests/test_eval_backoff.py": (
                "import unittest\n"
                "from src.backoff import compute_backoff\n\n"
                "class TestBackoff(unittest.TestCase):\n"
                "    def test_clamping(self):\n"
                "        self.assertEqual(compute_backoff(0, 0.5, 10.0), 0.5)\n"
                "        self.assertEqual(compute_backoff(-2, 0.5, 10.0), 0.5)\n"
                "        self.assertEqual(compute_backoff(10, 0.5, 10.0), 10.0)\n"
            ),
        },
        target_file="src/backoff.py",
        reference_old="    return base_delay * (2 ** attempt)",
        reference_new="    safe_attempt = max(0, attempt)\n    return min(max_delay, base_delay * (2 ** safe_attempt))",
        tags=["resilience"],
    ),
]


def load_tasks(*, limit: int | None = None, task_ids: list[str] | None = None) -> list[EvalTask]:
    tasks = list(BUILTIN_TASKS)
    if task_ids:
        wanted = set(task_ids)
        tasks = [task for task in tasks if task.task_id in wanted]
    if limit is not None:
        tasks = tasks[: max(0, limit)]
    return tasks
