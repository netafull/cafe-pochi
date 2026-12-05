"""壊れたJSONの扱いと原子的な書き込みのテスト。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
import crawl
import generate_site as g
import jsonio
from test_generate_site import item


class TestLoadJson(unittest.TestCase):
    def test_missing_file_returns_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(crawl.load_json(Path(tmp) / "none.json", {"a": 1}), {"a": 1})

    def test_broken_file_raises_with_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "baseline_ids.json"
            p.write_text("{broken", encoding="utf-8")
            with self.assertRaises(jsonio.BrokenJsonError) as cm:
                crawl.load_json(p, {})
            self.assertIn(str(p), str(cm.exception))

    def test_broken_baseline_and_list_state_stop(self):
        with helpers.TempData() as base:
            crawl.BASELINE_PATH.write_text("{broken", encoding="utf-8")
            crawl.LIST_STATE_PATH.write_text("", encoding="utf-8")
            with self.assertRaises(jsonio.BrokenJsonError):
                crawl.baseline_for("starbucks")
            with self.assertRaises(jsonio.BrokenJsonError):
                crawl.save_baseline("komeda", {"1"})  # 壊れたまま上書きして他チェーンの基準を消さない
            self.assertEqual(crawl.BASELINE_PATH.read_text(encoding="utf-8"), "{broken")
            with self.assertRaises(jsonio.BrokenJsonError):
                crawl.ratio_ok("starbucks", 1, "2026-12-05")

    def test_missing_baseline_is_default(self):
        with helpers.TempData():
            self.assertIsNone(crawl.baseline_for("starbucks"))
            crawl.save_baseline("starbucks", {"b", "a"})
            self.assertEqual(crawl.baseline_for("starbucks"), {"a", "b"})

    def test_broken_product_file_stops_chain_loading(self):
        with helpers.TempData():
            d = crawl.PRODUCTS / "starbucks"
            d.mkdir(parents=True)
            (d / "1.json").write_text("{", encoding="utf-8")
            with self.assertRaises(jsonio.BrokenJsonError):
                crawl.load_chain_products("starbucks")


class TestGenerateStopsOnBrokenProduct(unittest.TestCase):
    def test_main_stops_and_keeps_docs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            saved = (g.PRODUCTS, g.DOCS)
            g.PRODUCTS, g.DOCS = tmp / "products", tmp / "docs"
            try:
                (g.PRODUCTS / "starbucks").mkdir(parents=True)
                (g.PRODUCTS / "starbucks/9001.json").write_text(json.dumps(item()), encoding="utf-8")
                (g.PRODUCTS / "starbucks/9002.json").write_text("{broken", encoding="utf-8")
                (g.DOCS / "items").mkdir(parents=True)
                (g.DOCS / "items/starbucks-9002.html").write_text("keep", encoding="utf-8")
                with self.assertRaises(jsonio.BrokenJsonError) as cm:
                    g.main()
                self.assertIn("9002.json", str(cm.exception))
                self.assertTrue((g.DOCS / "items/starbucks-9002.html").exists())  # 掃除されない
            finally:
                g.PRODUCTS, g.DOCS = saved


class TestAtomicWrite(unittest.TestCase):
    def test_roundtrip_and_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "x.json"
            crawl.save_json(p, {"あ": 1}, sort_keys=True)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"あ": 1})
            self.assertEqual([f.name for f in p.parent.iterdir()], ["x.json"])

    def test_failure_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "x.json"
            p.write_text('{"old": true}', encoding="utf-8")
            with mock.patch("jsonio.os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    crawl.save_json(p, {"new": True})
            self.assertEqual(p.read_text(encoding="utf-8"), '{"old": true}')
            self.assertEqual([f.name for f in Path(tmp).iterdir()], ["x.json"])  # 一時ファイルも残さない

    def test_serialization_failure_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "x.json"
            p.write_text('{"old": true}', encoding="utf-8")
            with self.assertRaises(TypeError):
                crawl.save_json(p, {"bad": object()})
            self.assertEqual(p.read_text(encoding="utf-8"), '{"old": true}')


if __name__ == "__main__":
    unittest.main()
