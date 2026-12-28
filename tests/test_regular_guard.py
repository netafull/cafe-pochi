"""定番の見張り(regular_guard)の回帰テスト(2026-12-28)。合成フィクスチャだけを使い、本物の data/ には書かない。

1. 記録済みの定番があるカテゴリが公式から丸ごと消えたとき、終了判定が永遠に止まらないこと
   (はじめの日数は止め、他のカテゴリが読めていれば日数を過ぎて通常の終了判定へ進む)。
   消えた品が多すぎるときは、日数を過ぎても消えた品は守ったまま(限定の終了判定だけ再開)。
2. 定番の一覧が取れなかった回に、通知(run_summary → notify.py)に出ること。
"""
import json
import unittest
from unittest import mock

import helpers  # noqa: F401
from helpers import TempData, prod, run_chain
import crawl
import notify
import synth as S
import test_regular as R
import test_saintmarc as SM

D = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-26"]


def sm_pages_without_pasta_regulars():
    pages = SM.category_pages()
    # パスタのページに限定の品だけが残り、記録済みの定番(7008)が丸ごと読めなくなった
    pages["pasta"] = S.saintmarc_category_html([S.saintmarc_item("7099", "テスト限定パスタ", [(None, 990)],
                                                                 limited=True)])
    return pages


class TestCategoryGone(unittest.TestCase):
    def test_saintmarc_vanished_category_ends_after_confirm_days(self):
        with TempData():
            pending: dict = {}
            run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(), "2026-12-20", pending)
            pages = sm_pages_without_pasta_regulars()
            # 1〜2日目: 構造変更の疑いとしてチェーンの終了判定を止める(従来どおり)
            for d in D[:2]:
                _, st = run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(pages), d, pending)
                self.assertFalse(st["saintmarc"]["list_ok"])
                self.assertEqual(prod("saintmarc", "7008")["missed_runs"], 0)
            self.assertEqual(pending["saintmarc"][crawl.REGULAR_GONE_KEY]["categories"]["パスタ"]["days"], 2)
            # 3日目: 他のカテゴリは読めているので、公式がカテゴリを無くしたとみなして終了判定を進める
            _, st = run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(pages), D[2], pending)
            self.assertTrue(st["saintmarc"]["list_ok"])
            self.assertTrue(st["saintmarc"]["regular_gone"]["confirmed"])
            self.assertEqual(prod("saintmarc", "7008")["missed_runs"], 1)
            self.assertEqual(prod("saintmarc", "7002")["status"], "on_sale")  # 読めている定番は無傷
            _, st = run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(pages), D[3], pending)
            self.assertEqual(prod("saintmarc", "7008")["status"], "ended")
            # 終了した後は見張りの記録も消える
            run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(pages), D[4], pending)
            self.assertNotIn(crawl.REGULAR_GONE_KEY, pending["saintmarc"])

    def test_same_day_reruns_do_not_count_twice(self):
        with TempData():
            pending: dict = {}
            run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(), "2026-12-20", pending)
            pages = sm_pages_without_pasta_regulars()
            for _ in range(4):
                _, st = run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(pages), D[0], pending)
            self.assertFalse(st["saintmarc"]["list_ok"])
            self.assertEqual(st["saintmarc"]["regular_gone"]["days"], 1)

    def test_category_back_resets_count(self):
        with TempData():
            pending: dict = {}
            run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(), "2026-12-20", pending)
            pages = sm_pages_without_pasta_regulars()
            for d in D[:2]:
                run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(pages), d, pending)
            _, st = run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(), D[2], pending)  # 戻った
            self.assertTrue(st["saintmarc"]["list_ok"])
            self.assertNotIn(crawl.REGULAR_GONE_KEY, pending["saintmarc"])
            _, st = run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(pages), D[3], pending)  # また消えた: 1日目から
            self.assertFalse(st["saintmarc"]["list_ok"])
            self.assertEqual(st["saintmarc"]["regular_gone"]["days"], 1)
            self.assertEqual(prod("saintmarc", "7008")["status"], "on_sale")

    def test_komeda_uses_the_same_rule(self):
        # 全メニューから大カテゴリ 1-3(フード)の定番が丸ごと消えた。ドリンク(1-2)の3件は読めている(消えたのは4件中1件)
        with TempData():
            pending: dict = {}
            drinks = [R.regular(10, "ブレンドコーヒー"), R.regular(13, "アメリカン"), R.regular(14, "カフェオーレ")]
            all_items = [R.limited(1), *drinks, R.regular(11, "シロノワール", large_type="1-3")]
            run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], all_items), "2026-12-20", pending)
            after = [R.limited(1), *drinks]
            for d in D[:2]:
                _, st = run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], after), d, pending)
                self.assertFalse(st["komeda"]["list_ok"])
            for d in D[2:4]:
                _, st = run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], after), d, pending)
                self.assertTrue(st["komeda"]["list_ok"])
            self.assertEqual(prod("komeda", "11")["status"], "ended")
            self.assertEqual(prod("komeda", "10")["status"], "on_sale")

    def test_too_many_gone_keeps_them_and_resumes_limited_only(self):
        # 記録済みの定番の多く(3件中2件。既定の上限は3割)が消えた: 読み取りの崩れを疑い、日数を過ぎても消えた品は守る
        with TempData():
            pending: dict = {}
            all_items = [R.limited(1), R.limited(2), R.regular(10, "ブレンドコーヒー"),
                         R.regular(11, "シロノワール", large_type="1-3"), R.regular(12, "ミックスサンド", large_type="1-3")]
            run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1), R.limited(2)], all_items), "2026-12-20", pending)
            after = [R.limited(1), R.regular(10, "ブレンドコーヒー")]
            for d in D:
                _, st = run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], after), d, pending)
            g = st["komeda"]["regular_gone"]
            self.assertTrue(g["confirmed"] and g["too_many"])
            self.assertTrue(st["komeda"]["list_ok"])  # 限定の終了判定は再開
            self.assertEqual(prod("komeda", "2")["status"], "ended")
            self.assertEqual(prod("komeda", "11")["status"], "on_sale")
            self.assertEqual(prod("komeda", "12")["status"], "on_sale")
            # 「要判断」の警告が出る
            with TempData() as base:
                crawl.save_run_summary(st)
                summary = notify.read_run_summary(base / "run_summary.json")
            titles = [t for t, _ in notify.build_warnings(summary)]
            self.assertTrue(any("【要判断】コメダ珈琲店の定番のカテゴリ" in t for t in titles), titles)

    def test_ratio_is_configurable(self):
        with TempData(), mock.patch.dict(crawl.CONFIG, {"regular_gone_max_ratio": 1.0, "regular_gone_confirm_days": 1}):
            pending: dict = {}
            all_items = [R.limited(1), R.regular(10, "ブレンドコーヒー"),
                         R.regular(11, "シロノワール", large_type="1-3"), R.regular(12, "ミックスサンド", large_type="1-3")]
            run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], all_items), "2026-12-20", pending)
            after = [R.limited(1), R.regular(10, "ブレンドコーヒー")]
            for d in D[:2]:
                _, st = run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], after), d, pending)
            self.assertEqual(prod("komeda", "11")["status"], "ended")

    def test_vanished_category_is_notified(self):
        with TempData() as base:
            pending: dict = {}
            run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(), "2026-12-20", pending)
            _, st = run_chain(crawl.crawl_saintmarc, SM.saintmarc_site(sm_pages_without_pasta_regulars()), D[0], pending)
            crawl.save_run_summary(st)
            summary = notify.read_run_summary(base / "run_summary.json")
            self.assertEqual(summary["regular_gone"], ["saintmarc"])
            _, body = notify.build_message(summary)
            self.assertIn("定番のカテゴリが丸ごと読めない", body)


class TestRegularFetchFailureNotified(unittest.TestCase):
    def test_komeda_all_menu_failure_is_notified(self):
        with TempData() as base:
            run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], [R.limited(1), R.regular(10)]), "2026-12-20")
            _, st = run_chain(crawl.crawl_komeda,
                              R.komeda_site([R.limited(1)], [], all_resp="<html>error</html>"), D[0])
            self.assertTrue(st["komeda"]["list_ok"])  # 限定の記録・終了判定は続ける(従来どおり)
            self.assertEqual(prod("komeda", "10")["status"], "on_sale")
            self.assertEqual(crawl.collect_problems(st)["regular_failed"], ["komeda"])
            crawl.save_run_summary(st)
            summary = notify.read_run_summary(base / "run_summary.json")
            title, body = notify.build_message(summary)
            self.assertIn("巡回に問題(コメダ珈琲店)", title)
            self.assertIn("コメダ珈琲店: 定番の一覧の取得に失敗", body)
            self.assertTrue(notify.has_problem(summary))

    def test_komeda_failure_without_recorded_regulars_is_notified_too(self):
        with TempData():
            _, st = run_chain(crawl.crawl_komeda,
                              R.komeda_site([R.limited(1)], [], all_resp="<html>error</html>"), "2026-12-20")
            self.assertEqual(crawl.collect_problems(st)["regular_failed"], ["komeda"])

    def test_zero_regulars_read_is_notified(self):
        # 取得は通ったが定番が1件も読めない(構造変更の疑い)
        with TempData():
            run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], [R.limited(1), R.regular(10)]), "2026-12-20")
            _, st = run_chain(crawl.crawl_komeda, R.komeda_site([R.limited(1)], [R.limited(1)]), D[0])
            self.assertTrue(st["komeda"].get("regular_unread"))
            self.assertEqual(crawl.collect_problems(st)["regular_failed"], ["komeda"])

    def test_healthy_regulars_not_notified(self):
        with TempData():
            site = R.komeda_site([R.limited(1)], [R.limited(1), R.regular(10)])
            run_chain(crawl.crawl_komeda, site, "2026-12-20")
            _, st = run_chain(crawl.crawl_komeda, site, D[0])
            self.assertEqual(crawl.collect_problems(st)["regular_failed"], [])
            self.assertEqual(crawl.collect_problems(st)["regular_gone"], [])

    def test_regular_problem_counts_toward_streak(self):
        stats = {"komeda": {"list_ok": True, "regular_list_error": "取得失敗: down"}}
        pending: dict = {}
        crawl.update_health(pending, stats, "2026-12-21")
        self.assertEqual(crawl.update_health(pending, stats, "2026-12-22"), {"komeda": 2})

    def test_budget_skip_is_not_a_failure(self):
        stats = {"starbucks": {"list_ok": True, "regular_pages_skipped": True}}
        self.assertEqual(crawl.collect_problems(stats)["regular_failed"], [])

    def test_blocked_is_not_double_reported(self):
        stats = {"komeda": {"blocked": True, "regular_list_error": "x"}}
        self.assertEqual(crawl.collect_problems(stats)["regular_failed"], [])

    def test_old_run_summary_without_regular_keys(self):
        summary = {"new": {}, "ended": {}, "suspected": {}, "blocked": [], "list_failed": [], "errors": [],
                   "streaks": {}, "detail_failed": {}}
        self.assertIsNone(notify.build_message(summary))
        self.assertEqual(notify.build_warnings(summary), [])


if __name__ == "__main__":
    unittest.main()
