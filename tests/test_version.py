import unittest
from pathlib import Path

import cross_review


class VersionTest(unittest.TestCase):
    def test_version_is_set(self):
        manifest = Path(__file__).resolve().parents[1] / 'plugin.yaml'
        self.assertIn(f'version: {cross_review.__version__}', manifest.read_text(encoding='utf-8').splitlines())
        self.assertEqual(cross_review.__version__, "1.1.0")


if __name__ == "__main__":
    unittest.main()
