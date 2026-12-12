"""Package-shape tests for the lazy (PEP 562) re-export surface."""

import subprocess
import sys
import unittest


class LazyInitTest(unittest.TestCase):
    def test_importing_the_package_does_not_import_submodules(self):
        # __init__ must not eagerly import any submodule: `python -m boardhid.rawinput`
        # relies on it (runpy would warn about a double import), and plain
        # `import boardhid` stays cheap.
        code = ("import sys, boardhid"
                "; submodules = [m for m in sys.modules if m.startswith('boardhid.')]"
                "; assert submodules == [], submodules"
                "; print('no submodules imported')")
        result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no submodules imported", result.stdout)

    def test_every_exported_name_resolves(self):
        import boardhid

        self.assertEqual(sorted(boardhid.__all__), sorted(boardhid._exported_from))
        for name in boardhid.__all__:
            self.assertTrue(hasattr(boardhid, name), name)   # lazy __getattr__ resolves it


if __name__ == "__main__":
    unittest.main()
