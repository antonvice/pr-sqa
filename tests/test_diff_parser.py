import unittest

from pr_sqa.context.diff_parser import parse_unified_diff

SAMPLE_DIFF = """diff --git a/src/service.py b/src/service.py
index 1111111..2222222 100644
--- a/src/service.py
+++ b/src/service.py
@@ -10,3 +10,5 @@ def compute_total(items):
-    return sum(items)
+    if not items:
+        return 0
+    return sum(items)
"""


class TestDiffParser(unittest.TestCase):
    def test_parse_unified_diff_counts_lines_and_symbols(self) -> None:
        bundle = parse_unified_diff(SAMPLE_DIFF, base_ref="main", head_ref="feat")
        self.assertEqual(len(bundle.files), 1)
        f = bundle.files[0]
        self.assertEqual(f.path, "src/service.py")
        self.assertEqual(f.status, "modified")
        self.assertEqual(f.added_lines, 3)
        self.assertEqual(f.removed_lines, 1)
        self.assertIn("def compute_total(items):", f.changed_symbols)
        self.assertEqual(bundle.total_changed_lines, 4)


if __name__ == "__main__":
    unittest.main()
