import unittest

import cross_review


class VersionTest(unittest.TestCase):
    def test_version_is_set(self):
        self.assertEqual(cross_review.__version__, "0.0.0")


if __name__ == "__main__":
    unittest.main()
