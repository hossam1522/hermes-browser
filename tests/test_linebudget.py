import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
LINE_BUDGET = 400


class LineBudgetTest(unittest.TestCase):
    def test_hb_files_within_line_budget(self):
        targets = [ROOT / "hb.py"] + sorted((ROOT / "hb").glob("*.py"))
        self.assertTrue((ROOT / "hb.py").is_file(), "missing root hb.py shim")
        self.assertGreater(len(targets), 1, "no hb/*.py modules found")

        over = []
        for path in targets:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            if lines > LINE_BUDGET:
                over.append(f"{path.relative_to(ROOT)}: {lines} > {LINE_BUDGET}")
        self.assertEqual(over, [], "Files exceed 400-line budget:\n" + "\n".join(over))


if __name__ == "__main__":
    unittest.main()
