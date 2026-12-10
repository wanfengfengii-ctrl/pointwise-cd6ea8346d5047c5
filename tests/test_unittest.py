"""unittest 包装: 复用冒烟与差异测试, 供标准测试发现运行。

    python3 -B -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import smoke_test, diff_test  # noqa: E402


class SmokeTest(unittest.TestCase):
    def test_smoke(self):
        smoke_test.main()


class DiffTest(unittest.TestCase):
    def test_randomized(self):
        diff_test.main()


if __name__ == "__main__":
    unittest.main()
