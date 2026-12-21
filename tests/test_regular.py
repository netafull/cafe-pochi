"""定番メニューの記録と表示(2026-12-20から。サンマルクカフェ・コメダ珈琲店)のテスト。
合成フィクスチャだけを使い、本物の data/ docs/ には書かない。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
from helpers import FakeSite, TempData, run_chain, prod
import crawl
import generate_site as g
import parsers
import synth as S

KOMEDA = "https://eu.komeda.co.jp"
ALL_URL = f"{KOMEDA}/v1/hp/menu?brand_type=1"
REC_URL = f"{KOMEDA}/v1/hp/menu?brand_type=1&category=903"


def limited(i, name=None):
    return {"id": str(i), "name": name or f"季節{i}", "price": "530～590円", "limited": True}


def regular(i, name=None, **kw):
    return {"id": str(i), "name": name or f"定番{i}", "price": "480～540円", "limited": False,
            "recommendation": False, "large_type": "1-2", **kw}


def komeda_site(rec, all_items, all_resp=None):
    site = FakeSite()
    site.set(REC_URL, S.komeda_menu_json(rec))
    site.set(ALL_URL, all_resp if all_resp is not None else S.komeda_menu_json(all_items))
    site.set(f"{KOMEDA}/v1/hp/notice?limit=20&type=2&offset=0", S.komeda_notices_json([]))
    for it in rec + all_items:
        site.set(f"{KOMEDA}/v1/hp/menu-allergy/{it['id']}", S.komeda_allergy_json("250"))
    return site


def km(site, day):
    return run_chain(crawl.crawl_komeda, site, day)


def kinds(chain):
    return {p["product_id"]: (p["limited_kind"], p["status"]) for p in crawl.load_chain_products(chain)}


class TestKomedaRegular(unittest.TestCase):
    def all_items(self):
        return [limited(1), limited(2),
                regular(10, "ブレンドコーヒー"),
                regular(11, "シロノワール", large_type="1-3"),
                regular(12, "シロノワール（デザートセット）", setmenu=True),
                regular(13, "オリジナルブレンド［豆］", large_type="1-5"),
                regular(14, "隠し", hidden=True),
                regular(15, "ローブパンのみ（モーニング）", price="0円"),
                limited(16, "おすすめに無い季節品")]

    def test_records_regulars_from_the_all_menu(self):
        with TempData():
            site = komeda_site([limited(1), limited(2)], self.all_items())
            _, st = km(site, "2026-12-20")
            self.assertEqual(kinds("komeda"), {"1": ("季節限定", "on_sale"), "2": ("季節限定", "on_sale"),
                                               "10": ("定番", "on_sale"), "11": ("定番", "on_sale")})
            self.assertEqual(st["komeda"]["new_products"], 2)
            self.assertEqual(st["komeda"]["regular_created"], 2)
            p = prod("komeda", "10")
            self.assertEqual((p["category"], p["price"], p["price_max"]), ("ドリンク", 480, 540))
            self.assertIsNone(p["launch_date"])
            self.assertEqual(p["source_list"], ["eu.komeda.co.jp/v1/hp/menu?brand_type=1"])
            self.assertEqual(site.calls.count(ALL_URL), 1)  # 全メニューは1日1本

    def test_regular_kcal_is_fetched_within_its_own_budget(self):
        items = [limited(1)] + [regular(100 + i) for i in range(5)]
        with TempData(), mock.patch.dict(crawl.CONFIG, {"regular_detail_max_per_run_by_chain": {"komeda": 2}}):
            site = komeda_site([limited(1)], items)
            km(site, "2026-12-20")
            got = [pid for pid, _ in kinds("komeda").items() if (prod("komeda", pid) or {}).get("nutrition")]
            self.assertEqual(sorted(got), ["1", "100", "101"])  # 限定は従来どおり、定番は2件まで
            km(site, "2026-12-21")
            got = [pid for pid in kinds("komeda") if prod("komeda", pid).get("nutrition")]
            self.assertEqual(len(got), 5)
            self.assertEqual(prod("komeda", "100")["nutrition"], {"kcal": 250.0})

    def test_regular_details_are_not_rechecked(self):
        with TempData(), mock.patch.dict(crawl.CONFIG, {"regular_detail_max_per_run_by_chain": {"komeda": 5}}):
            site = komeda_site([limited(1)], [limited(1), regular(10)])
            km(site, "2026-12-20")
            n = site.count("menu-allergy/10")
            km(site, "2026-12-30")  # 再確認の日数を過ぎても、定番の詳細は取り直さない
            self.assertEqual(site.count("menu-allergy/10"), n)

    def test_all_menu_failure_protects_recorded_regulars(self):
        with TempData():
            km(komeda_site([limited(1), limited(2)], self.all_items()), "2026-12-20")
            for d in ("2026-12-21", "2026-12-22"):
                _, st = km(komeda_site([limited(1)], [], all_resp="<html>error</html>"), d)
            self.assertEqual(prod("komeda", "10")["status"], "on_sale")
            self.assertEqual(prod("komeda", "2")["status"], "ended")  # 限定の終了判定は続ける

    def test_recommended_regular_goes_back_to_limited_and_back(self):
        with TempData():
            km(komeda_site([limited(1)], [limited(1), regular(10)]), "2026-12-20")
            # 定番だった品が季節限定としておすすめに載った
            km(komeda_site([limited(1), limited(10, "定番10")], [limited(1), limited(10, "定番10")]), "2026-12-21")
            self.assertEqual(prod("komeda", "10")["limited_kind"], "季節限定")
            # 1 がおすすめから外れて通常メニューに残った
            km(komeda_site([limited(10, "定番10")], [regular(1, "季節1"), limited(10, "定番10")]), "2026-12-22")
            p = prod("komeda", "1")
            self.assertEqual((p["limited_kind"], p["regular_since"], p["limited_kind_before_regular"]),
                             ("定番", "2026-12-22", "季節限定"))

    def test_regulars_do_not_trip_the_burst_guard_and_are_capped(self):
        with TempData():
            km(komeda_site([limited(1), limited(2)], [limited(1), limited(2)]), "2026-12-19")
            many = [limited(1), limited(2)] + [regular(100 + i) for i in range(60)]
            pending, st = km(komeda_site([limited(1), limited(2)], many), "2026-12-20")
            self.assertTrue(st["komeda"]["list_ok"])
            self.assertNotIn(crawl.BURST_KEY, pending.get("komeda", {}))
            self.assertEqual(st["komeda"]["regular_created"], 20)
            self.assertEqual(st["komeda"]["regular_deferred"], 40)

    def test_parser_filter(self):
        menu = parsers.parse_komeda_menu(S.komeda_menu_json(self.all_items()))
        self.assertEqual([it["id"] for it in parsers.komeda_regulars(menu)], ["10", "11"])


def item(**kw):
    base = {
        "chain": "saintmarc", "product_id": "100", "name": "チョコクロ", "category": "ベーカリー",
        "price": 250, "price_max": None, "price_note": None, "price_variants": None, "launch_date": None,
        "planned_end_text": None, "listed_at": None, "nutrition": None, "limited_kind": "定番",
        "official_url": "https://www.saint-marc-hd.com/", "stores_note": "店舗により価格が異なる場合があります",
        "first_seen_at": "2026-12-20T07:00:00+09:00", "last_seen_at": "2026-12-20",
        "status": "on_sale", "ended_observed_at": None,
        "price_history": [{"date": "2026-12-20", "price": 250, "price_max": None}],
    }
    base.update(kw)
    return base


class TestDisplay(unittest.TestCase):
    def build(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp = Path(tmp.name)
        saved = (g.PRODUCTS, g.DOCS)
        g.PRODUCTS, g.DOCS = tmp / "products", tmp / "docs"
        self.addCleanup(lambda: setattr(g, "PRODUCTS", saved[0]) or setattr(g, "DOCS", saved[1]))
        (g.PRODUCTS / "saintmarc").mkdir(parents=True)
        recs = [item(),
                item(product_id="101", name="ブレンドコーヒー", category="ドリンク"),
                item(product_id="102", name="元限定のパイ", launch_date="2026-11-01", regular_since="2026-12-20",
                     limited_kind_before_regular="期間限定"),
                item(product_id="200", name="テスト季節のチョコクロ", limited_kind="期間限定",
                     launch_date="2026-12-01", first_seen_at="2026-12-01T07:00:00+09:00")]
        for r in recs:
            (g.PRODUCTS / "saintmarc" / f"{r['product_id']}.json").write_text(json.dumps(r), encoding="utf-8")
        g.main()
        return g.DOCS

    def test_regulars_only_on_chain_page_item_pages_search_and_sitemap(self):
        d = self.build()
        read = lambda rel: (d / rel).read_text(encoding="utf-8")
        top = read("index.html")
        self.assertIn("テスト季節のチョコクロ", top)
        self.assertNotIn("ブレンドコーヒー", top)
        chain = read("chains/saintmarc/index.html")
        self.assertIn("定番メニュー（3品）", chain)
        self.assertIn("ベーカリー（2品）", chain)
        self.assertIn("ドリンク（1品）", chain)
        self.assertLess(chain.index("テスト季節のチョコクロ"), chain.index('id="regular"'))
        self.assertTrue((d / "items/saintmarc-101.html").exists())
        self.assertIn("saintmarc-101.html", read("sitemap.xml"))
        self.assertIn("ブレンドコーヒー", read("search-index.json"))
        self.assertNotIn("ブレンドコーヒー", read("archive/index.html"))
        # 季節限定の商品ページの「同じ時期の…」に定番を混ぜない
        self.assertNotIn("ブレンドコーヒー", read("items/saintmarc-200.html"))

    def test_regular_item_page(self):
        h = g.render_item_page(item(product_id="102", name="元限定のパイ", launch_date="2026-11-01"))
        self.assertIn("2026-12-20（記録開始日）〜 販売中", h)
        self.assertIn("定番メニューとして記録しています", h)
        self.assertNotIn("いつまで", h.split("<table class='facts'>")[1].split("</table>")[0])
        self.assertIn("<span>定番</span>", h)

    def test_regular_section_empty(self):
        self.assertEqual(g.render_regular_section({"slug": "x"}, []), "")


if __name__ == "__main__":
    unittest.main()
