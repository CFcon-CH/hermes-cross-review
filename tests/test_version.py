import unittest

import cross_review


class VersionTest(unittest.TestCase):
    def test_version_is_set(self):
        self.assertEqual(cross_review.__version__, "1.0.1")


if __name__ == "__main__":
    unittest.main()
