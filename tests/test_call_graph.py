import tempfile
import unittest
from pathlib import Path

from pr_sqa.context.call_graph import CallGraphIndex


class TestCallGraph(unittest.TestCase):
    def test_blast_radius_finds_downstream_callers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "core.py").write_text(
                "def calculate_tax(amount):\n    return amount * 0.2\n",
                encoding="utf-8",
            )
            (root / "checkout.py").write_text(
                "from core import calculate_tax\n\ndef finalize_order(amount):\n    return amount + calculate_tax(amount)\n",
                encoding="utf-8",
            )

            index = CallGraphIndex()
            index.index_repository(root)
            impact = index.analyze_impact(["core.py"], max_depth=2)

            self.assertIn("core.py::calculate_tax", impact.seed_symbols)
            self.assertIn("checkout.py", impact.impacted_files)
            callers = impact.downstream_callers.get("core.py::calculate_tax", [])
            self.assertIn("checkout.py::finalize_order", callers)


if __name__ == "__main__":
    unittest.main()
