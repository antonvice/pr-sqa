import tempfile
import unittest
from pathlib import Path

from pr_sqa.context.call_graph import CallGraphIndex


class TestCallGraph(unittest.TestCase):
    def test_blast_radius_finds_downstream_callers_and_signatures(self) -> None:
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
            index.index_repository(root, use_cache=False)
            impact = index.analyze_impact(["core.py"], max_depth=2)

            self.assertIn("core.py::calculate_tax", impact.seed_symbols)
            self.assertIn("checkout.py", impact.impacted_files)
            callers = impact.downstream_callers.get("core.py::calculate_tax", [])
            self.assertIn("checkout.py::finalize_order", callers)
            self.assertEqual(
                impact.impacted_signatures.get("checkout.py::finalize_order"),
                "def finalize_order(amount)",
            )

    def test_polyglot_js_and_go_call_graph_and_disk_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "pricing.ts").write_text(
                "export function computeDiscount(price: number) {\n  return price * 0.1;\n}\n",
                encoding="utf-8",
            )
            (root / "cart.ts").write_text(
                "export const checkout = (total: number) => {\n  return computeDiscount(total);\n};\n",
                encoding="utf-8",
            )
            (root / "worker.go").write_text(
                "package main\n\nfunc runJob(id string) {\n  computeDiscount(10)\n}\n",
                encoding="utf-8",
            )
            (root / "lib.rs").write_text(
                "pub fn verify_cart() {\n  computeDiscount(5);\n}\n",
                encoding="utf-8",
            )
            (root / "tests").mkdir()
            (root / "tests" / "test_pricing.py").write_text(
                "def test_ok():\n    pass\n",
                encoding="utf-8",
            )

            first = CallGraphIndex()
            first.index_repository(root, use_cache=True)
            self.assertTrue((root / ".pr-sqa/cache/callgraph_v4.json").exists())

            second = CallGraphIndex()
            second.index_repository(root, use_cache=True)
            impact = second.analyze_impact(["pricing.ts"], max_depth=2)
            self.assertIn("cart.ts", impact.impacted_files)
            self.assertIn("worker.go", impact.impacted_files)
            self.assertIn("lib.rs", impact.impacted_files)
            self.assertIn("tests/test_pricing.py", impact.affected_test_files)


if __name__ == "__main__":
    unittest.main()
