"""定番メニュー: ドトール・エクセルシオール・タリーズ(2026-12-27から)。

カテゴリ一覧に限定・定番の区別が無いので「公式の登録日・掲載日から180日以上たっても載っている品」を定番とみなし、
価格は詳細ページを1回8件までの分割で後追いする。合成フィクスチャ(構造だけ。名前・数値は創作)で確かめる。"""

import unittest

import helpers  # noqa: F401
from helpers import FakeSite, TempData, prod, run_chain, DOUTOR, DOUTOR_ALLERGY, TULLYS
import crawl
import parsers
import synth as S

D1, D2, D3, D4 = "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"
DCATS = ["hotdrink", "icedrink", "milano", "hotdog", "hotsandwich", "toast", "morning", "sweets"]
ECATS = ["hotdrink", "icedrink", "panini", "rice", "pasta", "soup", "morning", "sweets", "alcohol"]

OLD_BLEND = "20110907153810"    # 登録 2011年(定番)
OLD_COCOA = "2099"              # 古い形式の短いID(定番)
OLD_CREPE = "20140818181442"    # 登録 2014年。季節のおすすめにも並ぶ定番
YOUNG_SEASON = "20261201161915"  # 季節のおすすめの限定(登録が新しい)
YOUNG_CARD = "20261204120000"   # 季節のおすすめに無い・登録が新しい(待つ)
YOUNG_LIMITED = "20261009160520"  # 限定として記録済み・季節のおすすめから外れてカード一覧に残る
OLD_MORNING = "20221004000000"  # モーニングだけに載る(定番として読まない)
OLD_TOAST = "20110912000001"
OLD_DOG = "20110912000002"
FILLER = "20261220000000"       # 空のカテゴリを埋める新しい品(0件のページは構造変更の疑いになるため)


def seed(chain: str, pid: str, name: str, kind: str, today: str = "2026-11-03", price: int = 560) -> None:
    p = crawl.base_product(chain, pid, name, f"{today}T07:00:00+09:00", today)
    p["limited_kind"] = kind
    crawl.set_initial_price(p, price, None, today)
    crawl.save_product(chain, p)


def doutor_site(season_items=None, cards=None, fail=(), details=None):
    site = FakeSite({f"{DOUTOR}/robots.txt": "<html><body>not robots</body></html>",
                     f"{DOUTOR_ALLERGY}/robots.txt": "User-agent: *\nAllow: /"})
    season_items = season_items if season_items is not None else [
        ("テストドバイムース", "¥600"), ("テストミルクレープ", "¥440")]
    site.set(f"{DOUTOR}/dcs/menu/season.html",
             S.doutor_season_html([[S.doutor_item(n, p) for n, p in season_items]]))
    cards = cards if cards is not None else {
        "hotdrink": [(OLD_BLEND, "テストブレンド", False), (OLD_COCOA, "テストココア", False),
                     (YOUNG_CARD, "テストカフェインレス", False)],
        "sweets": [(YOUNG_SEASON, "テストドバイムース", False), (OLD_CREPE, "テストミルクレープ", False),
                   (YOUNG_LIMITED, "テストチョコミルクレープ", False)],
        "morning": [(OLD_MORNING, "テストモーニングA", False)],
        "toast": [(OLD_TOAST, "テストトースト", False)],
        "hotdog": [(OLD_DOG, "テストドック", False)],
    }
    for c in DCATS:
        url = f"{DOUTOR}/dcs/menu/list/{c}.html"
        site.set(url, OSError("down") if c in fail else
                 S.doutor_cards_html(cards.get(c) or [(FILLER, "テスト新しい品", False)]))
    details = details if details is not None else {
        OLD_BLEND: (("S", "¥ 300"), ("M", "¥ 350"), ("L", "¥ 400")),
        OLD_COCOA: (("S", "¥ 380"),),
        OLD_TOAST: ((None, "¥ 250"),),
        OLD_DOG: ((None, "¥ 270"),),
        OLD_CREPE: ((None, "¥ 440"),),
    }
    for cid, prices in details.items():
        site.set(f"{DOUTOR}/dcs/menu/detail/{cid}.html", S.doutor_detail_sizes_html("x", prices))
    base = f"{DOUTOR_ALLERGY}/allergy_check/doutor_coffee_shop"
    site.set(f"{base}/search/?menu_category=2-1-", S.doutor_allergy_list_html([("11001001", "テストブレンド")]))
    site.set(f"{base}/search/?menu_category=2-2-", S.doutor_allergy_list_html([]))
    site.set(f"{base}/search/?menu_category=2-3-", S.doutor_allergy_list_html([("11003079", "テストドバイムース")]))
    site.set(f"{base}/item/detail/11001001/", S.doutor_allergy_detail_html("テストブレンド", circle=(), tabs=[("S", 10), ("M", 14)]))
    site.set(f"{base}/item/detail/11003079/", S.doutor_allergy_detail_html("テストドバイムース", circle=("卵",), tabs=[(None, 327)]))
    return site


def dt(site, day, pending=None):
    return run_chain(crawl.crawl_doutor, site, day, pending)


def kinds(chain):
    return {p["name"]: p["limited_kind"] for p in crawl.load_chain_products(chain)}


class CountingSite(FakeSite):
    """リクエスト数を数える偽の取得器(クローラの Getter と同じく counts を持つ)。"""

    def __init__(self, base: FakeSite, start: int = 0, chain: str = "doutor"):
        super().__init__(base.routes)
        self.counts = {chain: start}

    def __call__(self, chain, url):
        self.counts[chain] = self.counts.get(chain, 0) + 1
        return super().__call__(chain, url)


class TestParsers(unittest.TestCase):
    def test_card_date(self):
        self.assertEqual(str(parsers.doutor_card_date("20140818181442")), "2014-08-18")
        self.assertIsNone(parsers.doutor_card_date("2099"))            # 古い形式
        self.assertIsNone(parsers.doutor_card_date("20200000000000"))  # 日付として読めない

    def test_doutor_detail_sizes(self):
        d = parsers.parse_doutor_detail_sizes(S.doutor_detail_sizes_html("テストブレンド"))
        self.assertEqual([(p["label"], p["price"]) for p in d["prices"]], [("S", 300), ("M", 350)])

    def test_tullys_category_sections(self):
        html = S.tullys_category_html("ドリンク", [
            ("コーヒー／エスプレッソ", [("/menu/drink/coffee/cafe_latte.html", "テストラテ", "2023-11-29 01:00:00")]),
            ("その他", [("/menu/drink/other_d/milk.html", "テストミルク", "2020-09-29 10:00:00")])])
        got = parsers.parse_tullys_category(html)
        self.assertEqual([(g["name"], g["section"], g["listed_at"]) for g in got],
                         [("テストラテ", "コーヒー／エスプレッソ", "2023-11-29"), ("テストミルク", "その他（ドリンク）", "2020-09-29")])
        sweets = parsers.parse_tullys_category(S.tullys_category_html("スイーツ", [(None, [("/menu/sweets/c.html", "テストケーキ", "2025-10-03 10:00:00")])]))
        self.assertEqual(sweets[0]["section"], "スイーツ")  # 見出しの無いページはページの h1


class TestDoutorRegular(unittest.TestCase):
    def test_first_run_scope(self):
        with TempData():
            _, st = dt(doutor_site(), D1)
            k = kinds("doutor")
            self.assertEqual(k["テストドバイムース"], "季節のおすすめ")   # 登録の新しい季節のおすすめは限定のまま
            self.assertEqual(k["テストミルクレープ"], "定番")            # 登録の古い品は季節のおすすめに並んでいても定番
            for name in ("テストブレンド", "テストココア", "テストトースト", "テストドック"):
                self.assertEqual(k[name], "定番")
            self.assertNotIn("テストカフェインレス", k)   # 登録から180日たっていない品は待つ
            self.assertNotIn("テストモーニングA", k)      # モーニングだけの品は定番として読まない
            self.assertNotIn("テストチョコミルクレープ", k)  # 記録の無い新しいカードは待つ
            self.assertEqual(st["doutor"]["regular_waiting"], 3)  # カフェインレス・チョコミルクレープ・空きを埋めた品
            self.assertEqual(st["doutor"]["limited_seen"], 1)
            self.assertEqual(st["doutor"]["new_products"], 1)  # 定番は「新規」の通知に数えない

    def test_regular_fields(self):
        with TempData():
            dt(doutor_site(), D1)
            p = prod("doutor", OLD_BLEND)
            self.assertEqual(p["category"], "ホットドリンク")
            self.assertEqual(p["price"], 300)
            self.assertEqual(p["price_variants"], [{"label": "S", "price": 300}, {"label": "M", "price": 350}, {"label": "L", "price": 400}])
            self.assertEqual(p["price_checked_at"], D1)
            self.assertEqual(p["nutrition"]["kcal"], 10)  # アレルギーサイトの名前照合(限定と同じ仕組み)
            self.assertEqual(p["official_url"], f"{DOUTOR}/dcs/menu/detail/{OLD_BLEND}.html")
            self.assertEqual(p["source_list"], ["www.doutor.co.jp/dcs/menu/list/hotdrink.html"])
            self.assertIsNone(p["launch_date"])
            self.assertEqual(prod("doutor", OLD_COCOA)["id_kind"], "detail")
            crepe = prod("doutor", OLD_CREPE)
            self.assertEqual(crepe["price"], 440)  # 季節のおすすめのページの価格
            self.assertEqual(crepe["category"], "デザート")
            for q in crawl.load_chain_products("doutor"):
                for key in ("description", "image_url", "photo_url", "lead"):
                    self.assertNotIn(key, q)

    def test_season_regular_needs_no_price_detail(self):
        site = doutor_site()
        with TempData():
            dt(site, D1)
            self.assertEqual(site.count(f"/dcs/menu/detail/{OLD_CREPE}.html"), 0)

    def test_recorded_limited(self):
        with TempData():
            seed("doutor", OLD_CREPE, "テストミルクレープ", "季節のおすすめ", price=440)
            seed("doutor", YOUNG_LIMITED, "テストチョコミルクレープ", "季節のおすすめ")
            # ミルクレープは季節のおすすめから外れ、カード一覧にだけ残る
            site = doutor_site(season_items=[("テストドバイムース", "¥600")])
            _, st = dt(site, D1)
            crepe = prod("doutor", OLD_CREPE)
            self.assertEqual(crepe["limited_kind"], "定番")                     # 登録の古い限定の記録は定番に切り替える
            self.assertEqual(crepe["limited_kind_before_regular"], "季節のおすすめ")
            self.assertEqual(len(crepe["price_history"]), 1)                    # 同じ価格なら履歴は増えない
            self.assertEqual(st["doutor"]["switched_to_regular"], 1)
            young = prod("doutor", YOUNG_LIMITED)
            self.assertEqual(young["limited_kind"], "季節のおすすめ")            # 登録の新しい限定は今までどおり
            for d in (D2, D3):
                dt(site, d)
            self.assertEqual(prod("doutor", YOUNG_LIMITED)["status"], "on_sale")  # カード一覧に居る間は終了しない

    def test_regular_back_on_season_page_with_young_id_goes_limited(self):
        with TempData():
            seed("doutor", YOUNG_SEASON, "テストドバイムース", "定番")
            dt(doutor_site(), D1)
            self.assertEqual(prod("doutor", YOUNG_SEASON)["limited_kind"], "季節のおすすめ")

    def test_new_regular_cap_and_next_day(self):
        many = {"hotdrink": [(f"2011090715{i:04d}", f"テスト定番{i}", False) for i in range(12)]}
        details = {f"2011090715{i:04d}": ((None, f"¥ {300 + i}"),) for i in range(12)}
        with TempData():
            _, st = dt(doutor_site(season_items=[("テストドバイムース", "¥600")],
                                   cards={**many, "sweets": [(YOUNG_SEASON, "テストドバイムース", False)]}, details=details), D1)
            # 1回に作る定番は 8件 − その回の新規の限定(1件) = 7件
            self.assertEqual(st["doutor"]["regular_created"], 7)
            self.assertEqual(st["doutor"]["regular_deferred"], 5)
            _, st2 = dt(doutor_site(season_items=[("テストドバイムース", "¥600")],
                                    cards={**many, "sweets": [(YOUNG_SEASON, "テストドバイムース", False)]}, details=details), D2)
            self.assertEqual(st2["doutor"]["regular_created"], 5)
            self.assertEqual(sum(1 for p in crawl.load_chain_products("doutor") if p["limited_kind"] == "定番"), 12)
            self.assertTrue(all(p["price"] is not None for p in crawl.load_chain_products("doutor")))

    def test_detail_budget_respects_request_limit(self):
        with TempData():
            # 限定の取得(一覧10・アレルギー5)を終えた時点で残り3にして、定番の詳細が上限で止まることを見る
            site = CountingSite(doutor_site(), start=crawl.MAX_REQUESTS["doutor"] - 18)
            _, st = dt(site, D1)
            self.assertLessEqual(site.counts["doutor"], crawl.MAX_REQUESTS["doutor"])
            self.assertGreater(st["doutor"].get("regular_detail_deferred", 0), 0)
            self.assertEqual(st["doutor"]["failed"], 0)  # 上限の手前で止めて、取得失敗にしない
            self.assertTrue(st["doutor"]["list_ok"])

    def test_price_recheck_after_14_days(self):
        with TempData():
            dt(doutor_site(), D1)
            changed = doutor_site(details={OLD_BLEND: (("S", "¥ 320"), ("M", "¥ 370"))})
            dt(changed, D2)
            self.assertEqual(prod("doutor", OLD_BLEND)["price"], 300)  # 14日たつまでは取り直さない
            self.assertEqual(changed.count(f"/dcs/menu/detail/{OLD_BLEND}.html"), 0)
            dt(changed, "2027-01-11")
            p = prod("doutor", OLD_BLEND)
            self.assertEqual(p["price"], 320)
            self.assertEqual([h["price"] for h in p["price_history"]], [300, 320])

    def test_waiting_card_becomes_regular_after_180_days(self):
        with TempData():
            dt(doutor_site(), D1)
            self.assertIsNone(prod("doutor", YOUNG_CARD))
            dt(doutor_site(details={YOUNG_CARD: ((None, "¥ 330"),)}), "2027-06-02")  # 2026-12-04 + 180日
            self.assertEqual(prod("doutor", YOUNG_CARD)["limited_kind"], "定番")

    def test_end_when_gone_from_cards_and_not_on_failure(self):
        with TempData():
            dt(doutor_site(), D1)
            cards = {"hotdrink": [(OLD_COCOA, "テストココア", False)],
                     "sweets": [(YOUNG_SEASON, "テストドバイムース", False), (OLD_CREPE, "テストミルクレープ", False)],
                     "toast": [(OLD_TOAST, "テストトースト", False)], "hotdog": [(OLD_DOG, "テストドック", False)]}
            failing = doutor_site(cards=cards, fail=("toast",))
            for d in (D2, D3):
                dt(failing, d)
            self.assertEqual(prod("doutor", OLD_BLEND)["status"], "on_sale")  # 一覧が1ページでも欠けた回は数えない
            gone = doutor_site(cards=cards)
            dt(gone, D3)
            self.assertEqual(prod("doutor", OLD_BLEND)["status"], "on_sale")
            dt(gone, D4)
            self.assertEqual(prod("doutor", OLD_BLEND)["status"], "ended")    # 別の日に2回見つからなければ終了
            self.assertEqual(prod("doutor", OLD_COCOA)["status"], "on_sale")

    def test_record_regular_false_keeps_old_behavior(self):
        site = doutor_site()
        with TempData():
            saved = crawl.CONFIG.get("record_regular")
            crawl.CONFIG["record_regular"] = False
            try:
                dt(site, D1)
            finally:
                crawl.CONFIG["record_regular"] = saved
            self.assertEqual(kinds("doutor"), {"テストドバイムース": "季節のおすすめ", "テストミルクレープ": "季節のおすすめ"})
            self.assertEqual(site.count("/dcs/menu/list/"), 8)    # 一覧の取得は増えない
            self.assertEqual(site.count("/dcs/menu/detail/"), 0)  # 定番の詳細は取らない


def excelsior_site():
    site = FakeSite({f"{DOUTOR}/robots.txt": "<html><body>not robots</body></html>",
                     f"{DOUTOR_ALLERGY}/robots.txt": "User-agent: *\nAllow: /"})
    site.set(f"{DOUTOR}/exc/menu/recommend.html", S.excelsior_season_html([
        [S.excelsior_item("テストチャイ", (("R", "¥670"),)), S.excelsior_item("テストNYチーズケーキ", ((None, "¥560"),))]]))
    cards = {"hotdrink": [("20261102153600", "テストチャイ", False), ("20111201000001", "テストカフェラテ", False)],
             "sweets": [("20130625000000", "テストNYチーズケーキ", False)],
             "soup": [("20260928000000", "テストスープ", False)],
             "morning": [("20111202000000", "テストクロックムッシュ", False)]}
    for c in ECATS:
        site.set(f"{DOUTOR}/exc/menu/list/{c}.html", S.excelsior_cards_html(cards.get(c) or [(FILLER, "テスト新しい品", False)]))
    site.set(f"{DOUTOR}/exc/menu/detail/20111201000001.html", S.excelsior_detail_html("テストカフェラテ", (("R", "¥ 470"), ("L", "¥ 530"))))
    base = f"{DOUTOR_ALLERGY}/allergy_check/excelsior_caffe"
    for c in ("2-1-", "2-2-", "2-3-"):
        site.set(f"{base}/search/?menu_category={c}", S.excelsior_allergy_list_html([]))
    return site


class TestExcelsiorRegular(unittest.TestCase):
    def test_scope_and_prices(self):
        with TempData():
            _, st = run_chain(crawl.crawl_excelsior, excelsior_site(), D1)
            k = kinds("excelsior")
            self.assertEqual(k, {"テストチャイ": "季節のおすすめ", "テストNYチーズケーキ": "定番", "テストカフェラテ": "定番"})
            latte = prod("excelsior", "20111201000001")
            self.assertEqual((latte["price"], latte["category"]), (470, "ホットドリンク"))
            self.assertEqual(latte["price_variants"], [{"label": "R", "price": 470}, {"label": "L", "price": 530}])
            self.assertEqual(prod("excelsior", "20130625000000")["category"], "ケーキ")
            self.assertEqual(st["excelsior"]["regular_waiting"], 2)  # テストスープ(登録 2026-09-28)・空きを埋めた品
            self.assertTrue(st["excelsior"]["list_ok"])


TL_LINEUP = f"{TULLYS}/menu/seasonal_lineup/"
T_LATTE = "/menu/drink/coffee/cafe_latte.html"
T_AU_LAIT = "/menu/drink/coffee/25cafe_au_lait.html"
T_SEASON = "/menu/drink/coffee/27test_matcha.html"
T_ENDED = "/menu/drink/coffee/26h_irish_latte.html"
T_SAND = "/menu/food/sandwich/egg_salad_s24.html"
T_CAKE = "/menu/sweets/chocolate_cake.html"


def tullys_site(drink=None, food=None, sweets=None, lineup=None, details=None, fail=()):
    site = FakeSite({f"{TULLYS}/robots.txt": "User-Agent: Googlebot\nSitemap: https://www.tullys.co.jp/sitemap.xml"})
    lineup = lineup if lineup is not None else [(T_SEASON, "テスト抹茶ラテ", "2026-12-26 16:34:14")]
    site.set(TL_LINEUP, S.tullys_lineup_html(lineup))
    drink = drink if drink is not None else [
        (T_SEASON, "テスト抹茶ラテ", "2026-12-26 16:34:14"), (T_ENDED, "テストアイリッシュラテ", "2026-11-06 10:02:47"),
        (T_LATTE, "テストカフェラテ", "2023-11-29 01:00:00"), (T_AU_LAIT, "テストカフェオレ", "2023-11-30 11:11:45")]
    food = food if food is not None else [(T_SAND, "テストタマゴサンド", "2026-10-11 10:00:00")]
    sweets = sweets if sweets is not None else [(T_CAKE, "テストチョコケーキ", "2025-10-03 10:00:00")]
    pages = {"/menu/drink/": S.tullys_category_html("ドリンク", [("コーヒー／エスプレッソ", drink)]),
             "/menu/food/": S.tullys_category_html("フード", [("サンドイッチ", food)]),
             "/menu/sweets/": S.tullys_category_html("スイーツ", [(None, sweets)])}
    for path, html in pages.items():
        site.set(TULLYS + path, OSError("down") if path in fail else html)
    details = details if details is not None else {}
    defaults = {T_SEASON: ("テスト抹茶ラテ", (("Short", 520), ("Tall", 590))),
                T_LATTE: ("テストカフェラテ", (("Short", 400), ("Tall", 450))),
                T_AU_LAIT: ("テストカフェオレ", (("Short", 380),)),
                T_CAKE: ("テストチョコケーキ", (("1個", 520),))}
    for path, (name, prices) in {**defaults, **details}.items():
        site.set(TULLYS + path, S.tullys_detail_html(name, prices=prices))
    site.set(f"{TULLYS}/company/pressrelease/2026_index.html", S.tullys_press_html([]))
    return site


def tl(site, day):
    return run_chain(crawl.crawl_tullys, site, day)


class TestTullysRegular(unittest.TestCase):
    def test_scope(self):
        with TempData():
            seed("tullys", "drink-coffee-26h_irish_latte", "テストアイリッシュラテ", "季節の新商品")
            ended = prod("tullys", "drink-coffee-26h_irish_latte")
            ended.update(status="ended", ended_observed_at="2026-12-05")
            crawl.save_product("tullys", ended)
            _, st = tl(tullys_site(), D1)
            k = kinds("tullys")
            self.assertEqual(k["テスト抹茶ラテ"], "季節の新商品")   # 季節の新商品は限定を優先
            self.assertEqual(k["テストカフェラテ"], "定番")
            self.assertEqual(k["テストカフェオレ"], "定番")
            self.assertEqual(k["テストチョコケーキ"], "定番")
            self.assertNotIn("テストタマゴサンド", k)                # 掲載から180日たっていない品は待つ
            self.assertEqual(st["tullys"]["regular_waiting"], 1)
            # 季節の新商品から外れて終了した限定は、カテゴリページに残っていても再登場にしない(限定の動きは今までどおり)
            self.assertEqual(prod("tullys", "drink-coffee-26h_irish_latte")["status"], "ended")
            self.assertEqual(st["tullys"]["limited_seen"], 1)
            self.assertEqual(st["tullys"]["list_requests"], 6)  # robots・一覧・カテゴリ3本・プレス

    def test_regular_fields(self):
        with TempData():
            tl(tullys_site(), D1)
            p = prod("tullys", "drink-coffee-cafe_latte")
            self.assertEqual((p["price"], p["price_max"]), (400, 450))
            self.assertEqual(p["category"], "コーヒー／エスプレッソ")
            self.assertEqual(p["nutrition"]["kcal"], 250)
            self.assertEqual(p["tullys_path"], T_LATTE)
            self.assertIsNone(p["listed_at"])  # 公式の掲載日は判定にだけ使う
            self.assertEqual(p["source_list"], ["www.tullys.co.jp/menu/drink/"])
            self.assertEqual(prod("tullys", "sweets-chocolate_cake")["category"], "スイーツ")

    def test_detail_cap_and_recheck(self):
        drink = [(f"/menu/drink/coffee/t{i}.html", f"テスト定番{i}", "2020-01-01 10:00:00") for i in range(11)]
        details = {f"/menu/drink/coffee/t{i}.html": (f"テスト定番{i}", (("Tall", 400 + i),)) for i in range(11)}
        filler_f = [("/menu/food/pastry/new.html", "テスト新しいパン", "2026-12-20 10:00:00")]
        filler_s = [("/menu/sweets/new.html", "テスト新しいケーキ", "2026-12-20 10:00:00")]
        with TempData():
            site = tullys_site(drink=drink, food=filler_f, sweets=filler_s, lineup=[(T_SEASON, "テスト抹茶ラテ", "2026-12-26 16:34:14")],
                               details=details)
            # 季節の新商品(1件)はカテゴリページに無くても限定として記録される。定番は 8 − 1 = 7件
            _, st = tl(site, D1)
            self.assertEqual(st["tullys"]["regular_created"], 7)
            self.assertEqual(site.count("/menu/drink/coffee/t"), 7)
            _, st2 = tl(site, D2)
            self.assertEqual(st2["tullys"]["regular_created"], 4)
            self.assertEqual(site.count("/menu/drink/coffee/t"), 11)  # 取得済みの品は14日たつまで取り直さない

    def test_category_failure_protects_regulars(self):
        with TempData():
            tl(tullys_site(), D1)
            bad = tullys_site(fail=("/menu/food/",), drink=[(T_SEASON, "テスト抹茶ラテ", "2026-12-26 16:34:14")])
            for d in (D2, D3):
                _, st = tl(bad, d)
            self.assertEqual(prod("tullys", "drink-coffee-cafe_latte")["status"], "on_sale")
            self.assertTrue(st["tullys"]["list_ok"])  # 限定の終了判定は続ける
            gone = tullys_site(drink=[(T_SEASON, "テスト抹茶ラテ", "2026-12-26 16:34:14"), (T_AU_LAIT, "テストカフェオレ", "2023-11-30 11:11:45")])
            tl(gone, D3)
            tl(gone, D4)
            self.assertEqual(prod("tullys", "drink-coffee-cafe_latte")["status"], "ended")

    def test_slug_change_is_carried_over(self):
        new_path = "/menu/drink/coffee/26cafe_au_lait.html"
        with TempData():
            tl(tullys_site(), D1)
            renamed = tullys_site(drink=[(T_SEASON, "テスト抹茶ラテ", "2026-12-26 16:34:14"), (T_LATTE, "テストカフェラテ", "2023-11-29 01:00:00"),
                                         (new_path, "テストカフェオレ", "2027-01-05 10:00:00")],
                                  details={new_path: ("テストカフェオレ", (("Short", 390),))})
            dt_day = "2027-01-05"
            tl(renamed, dt_day)
            self.assertIsNone(prod("tullys", "drink-coffee-26cafe_au_lait"))  # 新しいIDの別の記録は作らない
            p = prod("tullys", "drink-coffee-25cafe_au_lait")
            self.assertEqual(p["status"], "on_sale")
            self.assertEqual(p["tullys_path"], new_path)
            self.assertEqual(p["official_url"], TULLYS + new_path)
            self.assertEqual(p["path_changes"], [{"date": dt_day, "from": T_AU_LAIT, "to": new_path}])

    def test_blocked_category_stops_chain(self):
        with TempData():
            site = tullys_site()
            site.set(f"{TULLYS}/menu/food/", helpers.BlockedError("HTTP 403"))
            _, st = tl(site, D1)
            self.assertTrue(st["tullys"]["blocked"])
            self.assertEqual(crawl.load_chain_products("tullys"), [])


if __name__ == "__main__":
    unittest.main()
