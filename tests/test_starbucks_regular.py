"""スターバックスの定番(2026-12-27から)。カテゴリ別の一覧APIを数ページずつ順番に取る分割取得と、
栄養JSONを使った「まだ載っているか」の判定を、合成フィクスチャで確かめる。"""

import json
import unittest
from unittest import mock

from helpers import FakeSite, TempData, prod, run_chain, SBUX_LIST, SBUX_PRODUCT, SBUX_STORIES
import crawl
import synth as S

D1, D2, D3, D4, D5, D6 = ("2026-12-27", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01")

LIM = "1000000000001"  # 新作一覧(tag=new)の限定の品。カテゴリ一覧にも載る
SEA = "1000000000002"  # 季節のおすすめ(c01)。カテゴリ一覧にも載るが定番にしない


def code(i: int) -> str:
    return f"30000000{i:05d}"


def nut_json(bev: dict, food: dict, reserve_bev: dict | None = None) -> str:
    """{カテゴリID: (カテゴリ名, [商品])} から栄養JSONを作る。"""
    def store(cats, name="regular"):
        return {"kbn_1": {"selling_store_name_ja": name, "categories": {
            cid: {"category_name_ja": cname, "menu_groups": list(prods)} for cid, (cname, prods) in cats.items()}}}
    d = {"STARBUCKS": {"beverage": store(bev), "food": store(food)},
         "RESERVE": {"beverage": store(reserve_bev or {}, "STARBUCKS RESERVE® Cafe"), "food": {}},
         "ROASTERY": {"beverage": {}, "food": {}}, "ONLINE_STORE": {"beverage": {}, "food": {}}}
    return json.dumps(d, ensure_ascii=False)


def cat_pages(items: list[dict]) -> dict[int, str]:
    return S.sbux_list_pages(items)


class World:
    """公式サイトの状態(限定1品・季節1品と、定番の飲料 n_bev 品・フード n_food 品)を持ち、FakeSite を作る。"""

    def __init__(self, n_bev=25, n_food=12):
        self.bev = {code(i): f"テスト定番ドリンク{i}" for i in range(n_bev)}
        self.food = {code(100 + i): f"テスト定番フード{i}" for i in range(n_food)}
        self.tag_new = [S.sbux_item(LIM, "テスト新作ラテ", 600, 700)]
        self.extra_bev_list: list[dict] = []   # カテゴリ一覧にだけある品(グッズ等)
        self.nut_drop: set[str] = set()        # 栄養JSONから消す品
        self.list_drop: set[str] = set()       # カテゴリ一覧から消す品
        self.custom = code(900)                # カスタマイズ(c09)
        self.reserve = code(901)               # リザーブ専用
        self.overrides: dict[str, object] = {}
        self.price: dict[str, int] = {}

    def site(self) -> FakeSite:
        site = FakeSite()
        site.set(f"{SBUX_LIST}/robots.txt", "User-agent: *\nDisallow: /search*")
        site.set(f"{SBUX_PRODUCT}/robots.txt", "User-agent: *\nDisallow:")
        site.set(f"{SBUX_STORIES}/robots.txt", "User-agent: *\nDisallow: /search/")
        for start, js in S.sbux_list_pages(self.tag_new).items():
            site.set(f"{SBUX_LIST}/api/v1/list?tag=new&start={start}", js)
        bev_list = ([S.sbux_item(LIM, "テスト新作ラテ", 600, 700), S.sbux_item(SEA, "テスト季節モカ", 650)]
                    + [S.sbux_item(c, n, self.price.get(c, 450), 600) for c, n in self.bev.items() if c not in self.list_drop]
                    + [S.sbux_item(self.custom, "テストカスタマイズ", 55), S.sbux_item(self.reserve, "テストリザーブ", 900)]
                    + self.extra_bev_list)
        food_list = [S.sbux_item(c, n, 380) for c, n in self.food.items() if c not in self.list_drop]
        for cat, items in (("beverage", bev_list), ("food", food_list)):
            for start, js in cat_pages(items).items():
                site.set(f"{SBUX_LIST}/api/v1/list?category_code={cat}&start={start}", js)
        keep = lambda d: [S.sbux_product(c, n, {"TALL": 150} if c in self.bev else {"STANDARD": 300})  # noqa: E731
                          for c, n in d.items() if c not in self.nut_drop]
        site.set(f"{SBUX_PRODUCT}/allergy/json/nutritions.json", nut_json(
            bev={"c01": ("季節のおすすめ", [S.sbux_product(SEA, "テスト季節モカ", {"TALL": 300})]),
                 "c04": ("エスプレッソ", [S.sbux_product(LIM, "テスト新作ラテ", {"TALL": 200})] + keep(self.bev)),
                 "c09": ("カスタマイズ", [S.sbux_product(self.custom, "テストカスタマイズ", {"TALL": 20})])},
            food={"c03": ("デザート", keep(self.food))},
            reserve_bev={"c12": ("スターバックス リザーブ® エスプレッソ", [S.sbux_product(self.reserve, "テストリザーブ", {"TALL": 100})])}))
        site.set(f"{SBUX_PRODUCT}/allergy/json/allergens.json", S.sbux_allergens_json())
        site.set(f"{SBUX_STORIES}/press/press-releases/feed/", S.wp_feed([]))
        for url, r in self.overrides.items():
            site.set(url, r)
        return site


def sb(site, day):
    return run_chain(crawl.crawl_starbucks, site, day)


def regulars():
    return [p for p in crawl.load_chain_products("starbucks") if p.get("limited_kind") == "定番"]


def state(base):
    return json.loads((base / "starbucks_regular_list.json").read_text(encoding="utf-8"))


class TestSplitFetch(unittest.TestCase):
    def test_pages_per_run_and_cursor_rotation(self):
        w = World(n_bev=25, n_food=12)  # 飲料一覧 29品=3ページ、フード 12品=2ページ
        with TempData() as base, mock.patch.dict(crawl.CONFIG, {"starbucks_regular_pages_per_run": 2}):
            site = w.site()
            _, st = sb(site, D1)
            self.assertEqual(site.count("category_code="), 2)
            self.assertEqual(st["starbucks"]["regular_pages"], 2)
            self.assertEqual(state(base)["cursor"], {"category": "beverage", "start": 20})
            site = w.site()
            sb(site, D2)  # 飲料の3ページ目で一巡、続けてフードの1ページ目
            s = state(base)
            self.assertEqual(s["categories"]["beverage"]["completed_passes"], [D1])
            self.assertEqual(s["cursor"], {"category": "food", "start": 10})
            sb(w.site(), D3)
            s = state(base)
            self.assertEqual(s["categories"]["food"]["completed_passes"], [D2])
            self.assertEqual(s["cursor"], {"category": "beverage", "start": 10})

    def test_budget_leaves_room_for_press_and_never_exceeds_limit(self):
        w = World(n_bev=60, n_food=30)
        reserve = 2 + crawl.CONFIG["starbucks_article_fetch_max"]
        with TempData(), mock.patch.dict(crawl.MAX_REQUESTS, {"starbucks": 6 + reserve}), \
                mock.patch.dict(crawl.CONFIG, {"starbucks_regular_pages_per_run": 8}):
            site = w.site()
            _, st = sb(site, D1)
            # robots 2 + tag=new 1 + 栄養 + アレルゲン = 5 使用済み → 定番の一覧は 1 ページだけ
            self.assertEqual(site.count("category_code="), 1)
            self.assertLessEqual(len(site.calls), 6 + reserve)
        with TempData(), mock.patch.dict(crawl.MAX_REQUESTS, {"starbucks": 5 + reserve}):
            site = w.site()
            _, st = sb(site, D1)
            self.assertEqual(site.count("category_code="), 0)
            self.assertTrue(st["starbucks"]["regular_pages_skipped"])
            self.assertTrue(st["starbucks"]["list_ok"])  # 限定の記録・終了判定は従来どおり

    def test_default_daily_total_stays_well_under_limit(self):
        w = World(n_bev=190, n_food=70)
        with TempData():
            site = w.site()
            sb(site, D1)
            self.assertEqual(site.count("category_code="), crawl.CONFIG["starbucks_regular_pages_per_run"])
            self.assertLessEqual(len(site.calls), crawl.MAX_REQUESTS["starbucks"])

    def test_page_failure_keeps_cursor_and_limited_continue(self):
        w = World()
        w.overrides[f"{SBUX_LIST}/api/v1/list?category_code=beverage&start=10"] = OSError("down")
        with TempData() as base:
            _, st = sb(w.site(), D1)
            self.assertEqual(st["starbucks"]["regular_pages"], 1)
            self.assertIn("regular_list_error", st["starbucks"])
            self.assertEqual(state(base)["cursor"], {"category": "beverage", "start": 10})
            self.assertTrue(st["starbucks"]["list_ok"])
            self.assertEqual(prod("starbucks", LIM)["limited_kind"], "新作")

    def test_block_on_category_page_stops_chain(self):
        w = World()
        w.overrides[f"{SBUX_LIST}/api/v1/list?category_code=beverage&start=0"] = crawl.BlockedError("HTTP 429")
        with TempData():
            site = w.site()
            _, st = sb(site, D1)
            self.assertTrue(st["starbucks"]["blocked"])
            self.assertEqual(crawl.load_chain_products("starbucks"), [])
            self.assertEqual(site.count("press-releases"), 0)  # ブロックの後は何も取らない
            self.assertEqual(crawl.collect_problems(st)["blocked"], ["starbucks"])

    def test_record_regular_false_fetches_nothing_extra(self):
        with TempData(), mock.patch.dict(crawl.CONFIG, {"record_regular": False}):
            site = World().site()
            sb(site, D1)
            self.assertEqual(site.count("category_code="), 0)
            self.assertEqual(regulars(), [])


class TestRegularRecords(unittest.TestCase):
    def test_what_becomes_regular(self):
        w = World(n_bev=5, n_food=3)
        w.extra_bev_list = [S.sbux_item(code(950), "テスト ポットサービス", 3100)]  # 栄養JSONに無い(グッズ)
        with TempData(), mock.patch.dict(crawl.CONFIG, {"starbucks_exclude_names": ["テスト定番ドリンク4"]}):
            site = w.site()
            _, st = sb(site, D1)
            # 一覧(飲料1ページ・フード1ページ)が予算(8ページ)より小さくても、同じ回に取り直さない
            self.assertEqual(site.count("category_code="), 2)
            got = {p["product_id"] for p in regulars()}
            want = {c for c in w.bev if w.bev[c] != "テスト定番ドリンク4"} | set(w.food)
            self.assertEqual(got, want)
            # 限定の品は限定のまま、季節のおすすめ・カスタマイズ・リザーブ専用・グッズは定番にしない
            self.assertEqual(prod("starbucks", LIM)["limited_kind"], "新作")
            self.assertEqual(prod("starbucks", SEA)["limited_kind"], "季節のおすすめ")
            for c in (w.custom, w.reserve, code(950)):
                self.assertIsNone(prod("starbucks", c))
            self.assertEqual(st["starbucks"]["regular_created"], len(want))
            self.assertEqual(st["starbucks"]["new_products"], 2)  # 通知の「新規」に定番を数えない

    def test_regular_record_contents(self):
        w = World(n_bev=2, n_food=1)
        with TempData() as base:
            sb(w.site(), D1)
            p = prod("starbucks", code(0))
            self.assertEqual((p["limited_kind"], p["category"], p["price"], p["price_max"]), ("定番", "エスプレッソ", 450, 600))
            self.assertEqual(p["price_note"], crawl.SBUX_REGULAR_PRICE_NOTE)
            self.assertEqual(p["nutrition"]["kcal"], 150)
            self.assertIsNone(p["launch_date"])
            self.assertEqual(p["launch_search_runs"], 0)  # 定番は発売日を探さない
            self.assertIn("menu.starbucks.co.jp/api/v1/list?category_code=beverage", p["source_list"])
            self.assertEqual(prod("starbucks", code(100))["category"], "デザート")
            for f in (base / "products" / "starbucks").glob("*.json"):
                text = f.read_text(encoding="utf-8")
                for bad in ("image", "description", "caption", ".jpg"):
                    self.assertNotIn(bad, text)
            self.assertNotIn("image", (base / "starbucks_regular_list.json").read_text(encoding="utf-8"))

    def test_creation_cap_and_deferral(self):
        w = World(n_bev=40, n_food=0)
        with TempData(), mock.patch.dict(crawl.CONFIG, {"starbucks_regular_pages_per_run": 5}):
            _, st = sb(w.site(), D1)
            # 上限20から、この回の新規の限定(2件)を引いた18件まで
            self.assertEqual(len(regulars()), 18)
            self.assertGreater(st["starbucks"]["regular_deferred"], 0)

    def test_price_updates_only_from_pages_fetched_that_day(self):
        w = World(n_bev=25, n_food=0)  # 飲料一覧 3ページ
        with TempData(), mock.patch.dict(crawl.CONFIG, {"starbucks_regular_pages_per_run": 1}):
            sb(w.site(), D1)  # 1ページ目(LIM, SEA, ドリンク0〜7)
            c = code(3)
            self.assertEqual(prod("starbucks", c)["price"], 450)
            w.price[c] = 480  # 公式の値上げ
            # 2日目は2ページ目しか取らない。1ページ目の品はまだ載っている扱いで、価格は見ていないので変えない
            sb(w.site(), D2)
            p = prod("starbucks", c)
            self.assertEqual((p["status"], p["last_seen_at"], p["price"], len(p["price_history"])), ("on_sale", D2, 450, 1))
            for d in (D3, D4):  # 飲料3ページ目・フード
                sb(w.site(), d)
            sb(w.site(), D5)  # 1ページ目をまた取った日に、その日の日付で値上げを記録する
            p = prod("starbucks", c)
            self.assertEqual((p["price"], p["price_history"][-1]["date"]), (480, D5))


class TestRegularTracking(unittest.TestCase):
    def test_gone_from_nutrition_json_ends_after_two_days(self):
        w = World(n_bev=3, n_food=0)
        with TempData():
            sb(w.site(), D1)
            c = code(1)
            self.assertEqual(prod("starbucks", c)["status"], "on_sale")
            w.nut_drop.add(c)
            sb(w.site(), D2)
            self.assertEqual(prod("starbucks", c)["status"], "on_sale")
            sb(w.site(), D3)
            p = prod("starbucks", c)
            self.assertEqual((p["status"], p["ended_observed_at"]), ("ended", D3))
            self.assertEqual(prod("starbucks", code(0))["status"], "on_sale")

    def test_gone_from_list_ends_only_after_two_complete_passes(self):
        w = World(n_bev=3, n_food=0)  # 飲料一覧 1ページ・フード 1ページ(空)
        with TempData(), mock.patch.dict(crawl.CONFIG, {"starbucks_regular_pages_per_run": 1}):
            sb(w.site(), D1)  # 飲料の一巡1回目
            c = code(2)
            w.list_drop.add(c)
            sb(w.site(), D2)  # フード
            sb(w.site(), D3)  # 飲料の一巡2回目(c は見えない)。直近2回のうち1回目には見えている
            self.assertEqual(prod("starbucks", c)["status"], "on_sale")
            sb(w.site(), D4)  # フード
            sb(w.site(), D5)  # 飲料の一巡3回目でも見えない → 載っていない扱い(1日目)
            self.assertEqual(prod("starbucks", c)["status"], "on_sale")
            sb(w.site(), D6)
            self.assertEqual(prod("starbucks", c)["status"], "ended")
            self.assertEqual(prod("starbucks", code(0))["status"], "on_sale")

    def test_limited_item_moving_to_regular_menu_switches_without_ending(self):
        w = World(n_bev=3, n_food=0)
        with TempData():
            sb(w.site(), D1)
            self.assertEqual(prod("starbucks", LIM)["limited_kind"], "新作")
            w.tag_new = [S.sbux_item("1000000000009", "テスト次の新作", 500)]
            sb(w.site(), D2)
            p = prod("starbucks", LIM)
            self.assertEqual((p["status"], p["limited_kind"], p["limited_kind_before_regular"]), ("on_sale", "定番", "新作"))
            self.assertEqual(p["category"], "エスプレッソ")
            self.assertEqual(p["regular_since"], D2)

    def test_regulars_unreadable_protects_records(self):
        w = World(n_bev=3, n_food=0)
        with TempData() as base:
            sb(w.site(), D1)
            (base / "starbucks_regular_list.json").write_text("{}", encoding="utf-8")  # 一覧の記憶が無くなった
            for start in (0,):
                w.overrides[f"{SBUX_LIST}/api/v1/list?category_code=beverage&start={start}"] = OSError("down")
            for d in (D2, D3, D4):
                sb(w.site(), d)
            self.assertTrue(all(p["status"] == "on_sale" for p in regulars()))
            self.assertEqual(len(regulars()), 3)


if __name__ == "__main__":
    unittest.main()
