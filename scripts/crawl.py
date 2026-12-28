#!/usr/bin/env python3
"""スターバックス・タリーズ・コメダ珈琲店・ドトールコーヒーショップの季節限定・新作メニューを巡回し、
data/products/{starbucks|tullys|komeda|doutor}/{id}.json に1商品1ファイルで蓄積する。

このサイトの核は「販売状況の追跡」。公式サイトは販売が終わると商品を消すので、
一覧に居た商品が消えたら終了とみなして記録を残す(ファストフードポチと同じ設計)。

・既存ファイルは丸ごと上書きしない(初回取得が正)。更新するのは last_seen_at / status /
  price_history 等の追跡用の項目と、まだ空の栄養成分・アレルゲン・発売日だけ。
・**初回から、その時点で季節限定・新作として載っている商品を全部記録する**(ファストフードポチの
  baseline方式=既存品は記録しない、とは違う)。baseline_ids.json は「初回に見えた記録対象のID」を持ち、
  2回目以降の歯止め(新規が急に大量に出たら構造変更とみなして保留)の判定にだけ使う。
・終了判定は「そのチェーンの一覧取得が全部成功した回」だけ行い、さらに「連続2回(別の日)
  見つからなかった」ときに初めて status=ended にする。
・取得失敗はチェーン単位で隔離し(data/pending.json)、他のチェーンへ波及させない。
・ブロック(403・チャレンジ)されたらUA偽装などに切り替えず、止まって報告する。
・4社とも規約が複製・転載・引用を禁じているため、保存するのは事実(商品名・価格・日付・
  栄養成分・アレルゲン)だけ。説明文・画像は読み取りもしない。
"""

from __future__ import annotations

import datetime
import json
import re
import sys
import time
import unicodedata
import urllib.robotparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import parsers  # noqa: E402
from fetch import BlockedError, NotFoundError, fetch  # noqa: E402
from jsonio import load_json, save_json, write_text_atomic  # noqa: E402,F401

CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
DATA = ROOT / "data"
PRODUCTS = DATA / "products"
PENDING_PATH = DATA / "pending.json"
BASELINE_PATH = DATA / "baseline_ids.json"
RUN_SUMMARY = DATA / "run_summary.json"
LIST_STATE_PATH = DATA / "list_state.json"  # チェーンごとの前回の記録対象の件数(急減の検知用)
JST = datetime.timezone(datetime.timedelta(hours=9))

UA = CONFIG.get("user_agent", "CafePochi/1.0 (+https://cafe.netaful.jp/)")
INTERVALS = CONFIG.get("request_interval_seconds", {})
MAX_REQUESTS = CONFIG.get("max_requests_per_run", {})
MIN_INTERVAL = 1.0  # どのチェーンも1秒未満にはしない
# 連続何回(別の日)見つからなければ終了扱いにするか
MISSES_TO_END = 2
# 詳細(栄養・価格)を取り直す間隔(日)と、1回の実行で取り直す最大件数
RECHECK_DAYS = int(CONFIG.get("recheck_days", 7))
RECHECK_MAX = int(CONFIG.get("recheck_max_per_run", 6))
# 記録対象の件数が前回の半分未満になったら、3日続くまで「一覧が壊れた」とみなして終了判定をしない
RATIO_MIN = 0.5
# 前回2件以上なら判定する(タリーズ4件・ドトール7件のような小さい一覧でも、4→1のような欠け取得を止める)。
# 本当の入れ替えなら3日遅れで反映されるだけ。
RATIO_MIN_PREV = 2
RATIO_ACCEPT_DAYS = 3


def now_iso() -> str:
    return datetime.datetime.now(JST).isoformat(timespec="seconds")


def today_jst() -> str:
    return datetime.datetime.now(JST).date().isoformat()


# ---------------------------------------------------------------------------
# 保存まわり
# ---------------------------------------------------------------------------

def product_path(chain: str, product_id: str) -> Path:
    return PRODUCTS / chain / f"{product_id}.json"


def save_product(chain: str, product: dict) -> None:
    save_json(product_path(chain, product["product_id"]), product)


def load_product(chain: str, product_id: str) -> dict | None:
    return load_json(product_path(chain, product_id), None)


def load_chain_products(chain: str) -> list[dict]:
    out = []
    d = PRODUCTS / chain
    if d.is_dir():
        for f in sorted(d.glob("*.json")):
            p = load_json(f, None)
            if p:
                out.append(p)
    return out


class Throttle:
    """チェーンごとに最後のリクエスト時刻を覚え、間隔を守って待つ。"""

    def __init__(self):
        self.last: dict[str, float] = {}

    def wait(self, chain: str) -> None:
        interval = max(INTERVALS.get(chain, 2), MIN_INTERVAL)
        last = self.last.get(chain)
        if last is not None:
            elapsed = time.monotonic() - last
            if elapsed < interval:
                time.sleep(interval - elapsed)
        self.last[chain] = time.monotonic()


class Getter:
    """リクエスト数の上限つきの取得器。テストでは差し替える。素のUA(config の user_agent)で取る。"""

    def __init__(self):
        self.throttle = Throttle()
        self.counts: dict[str, int] = {}

    def __call__(self, chain: str, url: str) -> str:
        limit = MAX_REQUESTS.get(chain)
        if limit is not None and self.counts.get(chain, 0) >= limit:
            raise RuntimeError(f"{chain}: 1回の実行あたりのリクエスト上限({limit})に達しました")
        self.throttle.wait(chain)
        self.counts[chain] = self.counts.get(chain, 0) + 1
        return fetch(url, UA)


# ---------------------------------------------------------------------------
# 販売状況の追跡(チェーン共通)
# ---------------------------------------------------------------------------

def record_price(product: dict, price: int | None, price_max: int | None, today: str, relaunch: bool = False) -> bool:
    """価格(と上限)が前回の記録と違えば price_history に追記する。変わったら True。"""
    if price is None:
        return False
    pmax = price_max if (price_max is not None and price_max != price) else None
    hist = product.setdefault("price_history", [])
    last = hist[-1] if hist else None
    if last is not None and last.get("price") == price and last.get("price_max") == pmax:
        return False
    entry = {"date": today, "price": price}
    if pmax is not None:
        entry["price_max"] = pmax
    if relaunch:
        entry["relaunch"] = True
    if last is not None and last.get("date") == today:
        hist[-1] = entry  # 同じ日の再実行は上書き
    else:
        hist.append(entry)
    product["price"] = price
    product["price_max"] = pmax
    return True


def start_new_season(product: dict, old_ended: str | None) -> None:
    """終了後に同じIDが一覧へ戻ってきた(季節商品の再登場)。昨季の期間を seasons に残し、
    今季の発売日は未確定に戻す(昨季の日付を今季として出さない)。"""
    product.setdefault("seasons", []).append({
        "launch_date": product.get("launch_date"),
        "observed_start": season_ref_for_end(product),
        "ended_observed_at": old_ended,
        "news_url": product.get("news_url"),
        "news_title": product.get("news_title"),
    })
    product["launch_date"] = None
    product["launch_date_source"] = None
    for k in ("news_url", "news_title", "news_date"):
        product[k] = None
    product["launch_search_runs"] = 0


def season_ref_for_end(product: dict) -> str:
    """終わった季の観測の起点日(再登場前の relaunches 末尾、無ければ初回に見つけた日)。"""
    rel = product.get("relaunches") or []
    if rel and rel[-1].get("reappeared_at"):
        return rel[-1]["reappeared_at"]
    return (product.get("first_seen_at") or "")[:10]


def touch_seen(product: dict, entry_price: int | None, entry_price_max: int | None, today: str) -> bool:
    """一覧に居た既存商品の追跡項目を更新する。変更があれば True。

    ・last_seen_at を更新、status=on_sale、見失った回数をリセット
    ・終了後に再登場したら on_sale に戻し、relaunches / seasons に記録
    ・一覧の価格が前回と違えば price_history に追記
    """
    relaunched = False
    if product.get("status") == "ended":
        old_ended = product.get("ended_observed_at")
        start_new_season(product, old_ended)
        product.setdefault("relaunches", []).append({
            "ended_observed_at": old_ended,
            "reappeared_at": today,
        })
        product["status"] = "on_sale"
        product["ended_observed_at"] = None
        relaunched = True
    elif product.get("status") != "on_sale":
        product["status"] = "on_sale"
    if product.get("missed_runs"):
        product["missed_runs"] = 0
        product["last_miss_date"] = None
    product["last_seen_at"] = today  # 日付だけ(同じ日に複数回実行してもgitの差分が増えないように)
    record_price(product, entry_price, entry_price_max, today, relaunch=relaunched)
    return relaunched


def apply_missing(chain: str, seen_ids: set[str], today: str, stats: dict) -> None:
    """一覧取得が全部成功した回にだけ呼ぶ。一覧に居なかった販売中の商品を数え、
    連続 MISSES_TO_END 回(別の日)見つからなければ status=ended にする。"""
    for p in load_chain_products(chain):
        if p["product_id"] in seen_ids:
            continue
        if p.get("status") != "on_sale":
            continue
        if p.get("last_miss_date") == today:
            continue  # 同じ日に何度実行しても1回と数える
        p["missed_runs"] = int(p.get("missed_runs") or 0) + 1
        p["last_miss_date"] = today
        if p["missed_runs"] >= MISSES_TO_END:
            p["status"] = "ended"
            p["ended_observed_at"] = today
            stats["ended"] = stats.get("ended", 0) + 1
        save_product(chain, p)


def new_stats() -> dict:
    return {"list_requests": 0, "detail_requests": 0, "new_products": 0, "ended": 0,
            "failed": 0, "blocked": False, "list_ok": False, "limited_seen": 0}


def baseline_for(chain: str) -> set[str] | None:
    data = load_json(BASELINE_PATH, {})
    ids = data.get(chain)
    return set(ids) if ids is not None else None


def save_baseline(chain: str, ids: set[str]) -> None:
    data = load_json(BASELINE_PATH, {})
    data[chain] = sorted(ids)
    save_json(BASELINE_PATH, data)


def ratio_ok(chain: str, n: int, today: str) -> bool:
    """記録対象の件数が前回の半分未満に急減したら、3日続くまで終了判定をしない(取得の不具合の疑い)。
    季節の入れ替わりで本当に減ったなら、3日目に受け入れて基準を更新する。"""
    state = load_json(LIST_STATE_PATH, {})
    cur = state.get(chain) or {}
    prev = int(cur.get("count") or 0)
    if prev >= RATIO_MIN_PREV and n < prev * RATIO_MIN:
        low = dict(cur.get("low") or {})
        if low.get("date") != today:
            low = {"date": today, "days": int(low.get("days") or 0) + 1, "count": n}
        state[chain] = {**cur, "low": low}
        if low["days"] < RATIO_ACCEPT_DAYS:
            save_json(LIST_STATE_PATH, state, sort_keys=True)
            print(f"[WARNING] {chain}: 記録対象が{n}件(前回{prev}件)に急減。{low['days']}日目なので終了判定はしない",
                  file=sys.stderr)
            return False
    state[chain] = {"count": n, "checked_at": today}
    save_json(LIST_STATE_PATH, state, sort_keys=True)
    return True


# ---------------------------------------------------------------------------
# 歯止め: 1回で「新規候補」が極端に多いときは、公式のページ構造・ID体系の変更とみなして記録しない
# ---------------------------------------------------------------------------
# 2026-10-13 に松屋(ファストフードポチ)が商品URLの日付を一斉に更新し、定番メニューまで37件が
# 「新規」になった事故から入れた仕組み。新規候補(baselineにも既存レコードにも無い項目)が
# max(new_burst_min[チェーン別], 一覧の項目数×new_burst_ratio)を超えたら、その回はそのチェーンの
# 新規を記録せず、終了判定もしない。
# **初回(baselineがまだ無い)は対象外**(カフェポチは初回に季節商品を全部記録する)。
# 保留は翌日以降に候補が閾値以下に戻れば自然に再開する。3日連続で保留なら通知が「要判断」に変わる。
# 季節の入れ替えで一度に新作が10品以上出ることがある(スターバックスのホリデー)ため、
# 閾値はファストフードポチより高め(config の new_burst_min / new_burst_ratio / new_burst_min_by_chain)。

BURST_KEY = "_suspected_restructure"
BURST_ESCALATE_DAYS = 3


def burst_threshold(chain: str, list_size: int) -> int:
    lo = int((CONFIG.get("new_burst_min_by_chain") or {}).get(chain, CONFIG.get("new_burst_min", 15)))
    ratio = float(CONFIG.get("new_burst_ratio", 0.6))
    return max(lo, int(list_size * ratio))


def burst_filter(chain: str, items: dict, baseline: set[str] | None, pending: dict, stats: dict,
                 today: str) -> dict:
    """items({商品ID: 一覧の項目})を受け取り、歯止めが働かなければそのまま返す。
    働いたら、既存レコードのある項目だけを返し(最終確認日の更新だけは続ける)、
    stats[chain]["list_ok"]=False(baseline作成・終了判定を止める)と、保留の記録を残す。"""
    st = stats[chain]
    chain_pending = pending.setdefault(chain, {})
    if baseline is None:  # 初回は対象外
        chain_pending.pop(BURST_KEY, None)
        return items
    # 定番(2026-12-20から)は新規候補に数えない(1回に作る件数に上限があり、初回導入で数百件が新規になるため)。
    # 閾値の基準になる一覧の件数も、限定の品だけで数える(定番を含めると閾値が上がり、限定のID体系の変更で止まらない)
    candidates = [pid for pid, e in items.items()
                  if not e.get("regular") and pid not in baseline and load_product(chain, pid) is None]
    limit = burst_threshold(chain, sum(1 for e in items.values() if not e.get("regular")))
    if len(candidates) <= limit:
        chain_pending.pop(BURST_KEY, None)
        return items
    prev = chain_pending.get(BURST_KEY) or {}
    if prev.get("date") == today:
        days = int(prev.get("consecutive_days") or 1)
    else:
        days = int(prev.get("consecutive_days") or 0) + 1
    chain_pending[BURST_KEY] = {
        "reason": "suspected_restructure", "count": len(candidates), "threshold": limit,
        "list_size": len(items), "date": today, "consecutive_days": days,
        "first_date": prev.get("first_date") or today,
        "sample": sorted(candidates)[:5],
    }
    st["suspected_restructure"] = {"count": len(candidates), "threshold": limit, "consecutive_days": days}
    st["list_ok"] = False
    msg = (f"[WARNING] {chain}: 新規候補が一度に{len(candidates)}件(閾値{limit}件・一覧{len(items)}件)。"
           "公式のサイト構造変更の疑い。この回は新規を記録せず、終了判定も行わない")
    if days >= BURST_ESCALATE_DAYS:
        msg += f" [{days}日連続で保留中。運営者の判断が必要]"
    print(msg, file=sys.stderr)
    return {pid: e for pid, e in items.items() if load_product(chain, pid) is not None}


# ---------------------------------------------------------------------------
# 定番メニュー(2026-12-20から。ファミレスポチ・ファストフードポチ・回転寿司ポチと同じ方針)
# ---------------------------------------------------------------------------
# 期間限定・フェアに加えて、同じ取得データにある通常メニュー(定番)も記録する。目的は価格・カロリーの変遷を残すこと。
#  ・区別は limited_kind="定番"。一覧の項目では entry["regular"]=True。開始日(launch_date)・終了予定は付けない。
#  ・追加のリクエストは無い(限定の品を拾っている一覧・JSONの残りを読むだけ)。
#  ・歯止め(burst_filter)の新規候補には数えない。代わりに、1回の巡回で新しく作る定番は
#    regular_max_new_per_run(チェーン別は regular_max_new_per_run_by_chain)からその回の新規の限定件数を
#    引いた分までにし、残りは翌日以降に回す(初回導入で数百件を一度に作らない)。
#  ・同じIDが限定と定番の両方にあれば限定を優先する。記録済みの限定の品が定番として載っていたら
#    (フェアが終わって通常メニューに残った)、同じレコードのまま種別を定番に切り替える。
#    1回で切り替わる件数が regular_switch_max_per_run を超えたら、判定の崩れ(画像名の規則の変更等)を疑って
#    その回は切り替えない(販売中の扱いは続ける)。逆に定番が限定として載ったら限定に戻す。
#  ・定番が1件も読めなかった回は、記録済みの定番を終了判定から外して守る。記録済み・販売中の定番がある
#    カテゴリが丸ごと読めなかった回は、構造変更の疑いとして終了判定をしない(ファミレスポチの 2026-12-06 の対応と同じ)。
#    2026-12-28から、消えたカテゴリは regular_gone_confirm_days 日で受け入れて終了判定を進める(詳細は regular_guard)。
#    どちらも通知に出す(collect_problems の regular_failed / regular_gone)。
#  ・config の record_regular を false にすると、新しい定番の記録は止まる(記録済みの定番の追跡は続く)。
REGULAR_KIND = "定番"


def is_regular_record(product: dict) -> bool:
    return product.get("limited_kind") == REGULAR_KIND


def regular_enabled() -> bool:
    return bool(CONFIG.get("record_regular", True))


def regular_cap(chain: str, new_limited: int) -> int:
    per = (CONFIG.get("regular_max_new_per_run_by_chain") or {}).get(chain, CONFIG.get("regular_max_new_per_run", 20))
    return max(0, int(per) - new_limited)


def on_sale_regulars(chain: str) -> list[dict]:
    return [p for p in load_chain_products(chain) if is_regular_record(p) and p.get("status") == "on_sale"]


def add_regulars(chain: str, entries: dict[str, dict], regulars: list[dict], st: dict) -> None:
    """定番の項目(entry["regular"]=True、pid・category 付き)を entries に足す。限定と同じIDは限定を優先し、
    定番どうしの重複は先の項目を採る。記録の無い定番は、上限(regular_cap)までだけ足す。"""
    new_limited = sum(1 for pid in entries if load_product(chain, pid) is None)
    cap = regular_cap(chain, new_limited)
    made = 0
    seen: set[str] = set()
    for e in regulars:
        pid = e["pid"]
        if pid in entries or pid in seen:
            continue
        seen.add(pid)
        if load_product(chain, pid) is None:
            if not regular_enabled():
                continue
            made += 1
            if made > cap:
                st["regular_deferred"] = st.get("regular_deferred", 0) + 1
                continue
        entries[pid] = e
    if st.get("regular_deferred"):
        print(f"[info] {chain}: 新しい定番{made}件のうち{st['regular_deferred']}件は上限({cap}件)を超えたので翌日以降に回す",
              file=sys.stderr)


REGULAR_GONE_KEY = "_regular_gone"


def regular_gone_confirm_days() -> int:
    return int(CONFIG.get("regular_gone_confirm_days", 3))


def regular_gone_max_ratio() -> float:
    return float(CONFIG.get("regular_gone_max_ratio", 0.3))


def regular_guard(chain: str, regulars: list[dict], entries: dict[str, dict],
                  run: "Run | None" = None) -> tuple[bool, set[str]]:
    """定番の読み取りの見張り。(終了判定をしてよいか, 終了判定で「まだ載っている」とみなすID) を返す。
    ・定番が1件も読めなかった: 記録済みの定番を守る(限定の終了判定は続ける)。通知用に st["regular_unread"]
    ・記録済み・販売中の定番があるカテゴリが丸ごと読めず、その品が他のカテゴリ・限定にも無い(カテゴリの消失):
      はじめの regular_gone_confirm_days 日(別の日で数える)は、構造変更の疑いとしてチェーンの終了判定をしない。
      日数を過ぎても他のカテゴリの定番は読めている(=取得は正常)なら、公式がカテゴリを本当に無くしたとみなし、
      そのカテゴリの定番も通常の終了判定(MISSES_TO_END 回)に進める(2026-12-28。以前は消えたカテゴリがある限り
      終了判定が永遠に止まっていた)。ただし消えた定番が記録済み・販売中の定番の regular_gone_max_ratio を超えるときは
      読み取りの崩れを疑い、日数を過ぎても消えた品は守ったまま(限定の終了判定だけ再開し、要判断として通知する)。
      日数は run.pending[chain][REGULAR_GONE_KEY] に持つ(run が無い呼び出しは従来どおり毎回止める)。"""
    st = run.st if run is not None else {}
    chain_pending = run.pending.setdefault(chain, {}) if run is not None else {}
    recorded = on_sale_regulars(chain)
    if not recorded:
        chain_pending.pop(REGULAR_GONE_KEY, None)
        return True, set()
    if not regulars:
        # 取得の予算が無くて取らなかった回(スターバックス)は失敗ではない
        if not st.get("regular_pages_skipped"):
            st["regular_unread"] = True
        print(f"[warn] {chain}: 定番が1件も読めない(この回は定番の終了判定をしない)", file=sys.stderr)
        return True, {p["product_id"] for p in recorded}
    read_cats = {e.get("category") or "" for e in regulars}
    read_pids = {e["pid"] for e in regulars} | set(entries)
    missing = [p for p in recorded
               if (p.get("category") or "") not in read_cats and p["product_id"] not in read_pids]
    gone = sorted({p.get("category") or "" for p in missing})
    if not gone:
        chain_pending.pop(REGULAR_GONE_KEY, None)
        return True, set()
    if run is None:
        print(f"[warn] {chain}: 記録済みの定番があるカテゴリが読めない({'・'.join(gone)})(構造変更の疑い。"
              "この回は終了判定をしない)", file=sys.stderr)
        return False, set()
    today = run.today
    prev = chain_pending.get(REGULAR_GONE_KEY) or {}
    cats: dict[str, dict] = {}
    for c in gone:  # 読めるようになったカテゴリは数え直し(記録から落とす)
        v = dict((prev.get("categories") or {}).get(c) or {})
        if v.get("last_date") != today:
            v = {"first_date": v.get("first_date") or today, "last_date": today, "days": int(v.get("days") or 0) + 1}
        cats[c] = v
    days = min(v["days"] for v in cats.values())
    gone_pids = {p["product_id"] for p in missing}
    too_many = len(gone_pids) > len(recorded) * regular_gone_max_ratio()
    confirmed = days >= regular_gone_confirm_days()
    chain_pending[REGULAR_GONE_KEY] = {"categories": cats, "count": len(gone_pids), "recorded": len(recorded)}
    st["regular_gone"] = {"categories": gone, "count": len(gone_pids), "recorded": len(recorded),
                          "days": days, "confirmed": confirmed, "too_many": too_many}
    label = "・".join(gone)
    if not confirmed:
        print(f"[warn] {chain}: 記録済みの定番があるカテゴリが読めない({label})(構造変更の疑い。"
              f"{days}日目なので、この回は終了判定をしない)", file=sys.stderr)
        return False, set()
    if too_many:
        print(f"[WARNING] {chain}: 定番のカテゴリが読めない({label})が{days}日続いている。消えた定番が"
              f"{len(gone_pids)}件(記録済み{len(recorded)}件)と多く、読み取りの崩れの疑いがあるので、その品は守ったまま"
              "限定の終了判定だけ続ける[運営者の判断が必要]", file=sys.stderr)
        return True, gone_pids
    print(f"[info] {chain}: 定番のカテゴリが読めない({label})が{days}日続き、他のカテゴリは読めているので、"
          "公式がカテゴリを無くしたとみなして終了判定を進める", file=sys.stderr)
    return True, set()


def _recorded_regular(chain: str, pid: str) -> bool:
    p = load_product(chain, pid)
    return p is not None and is_regular_record(p)


def make_regular(product: dict, today: str) -> None:
    """記録済みの限定の品を定番に切り替える(フェアが終わって通常メニューに残った)。発売日などの値は消さずに残す
    (表示では定番の開始日として出さない)。終了予定はもう当てはまらないので消す。"""
    product["regular_since"] = today
    product["limited_kind_before_regular"] = product.get("limited_kind")
    product["limited_kind"] = REGULAR_KIND
    product["planned_end_text"] = None
    if product.get("period"):
        product["period"] = None


def make_limited(product: dict, kind: str) -> None:
    """定番として記録した品が限定として載った。種別を限定に戻す。"""
    product["limited_kind"] = kind
    product.pop("regular_since", None)


# --- 詳細ページの後追いが要るチェーン(ドトール・エクセルシオール・タリーズ。2026-12-27から) ---
# カテゴリ一覧には限定・定番の区別が無い(季節の品も、季節のおすすめ・季節の新商品から外れたあと一覧に残る)。
# そこで「公式の登録日・掲載日から regular_min_listed_days(180)日以上たっても載っている品」を定番とみなす。
# 登録日はドトール・エクセルシオールが商品ID(14桁の日時)、タリーズがカテゴリページの data-new(公式の掲載日時)。
# 日数に届かない品は記録せずに待つ(季節の品を定番として記録しないため)。限定として記録済みの品は、
# 日数に届くまで今までどおり限定のまま扱う。価格は詳細ページにしかないので、1回に詳細を取る定番の件数は
# regular_detail_max_per_run_by_chain までにし、リクエスト上限の残りが足りなければ翌日に回す。

def regular_min_days() -> int:
    return int(CONFIG.get("regular_min_listed_days", 180))


def regular_old_enough(since: datetime.date | str | None, today: str, unknown: bool) -> bool:
    """公式の登録日・掲載日から regular_min_listed_days 日以上たったか。日付が分からなければ unknown を返す。"""
    if since is None:
        return unknown
    try:
        d = since if isinstance(since, datetime.date) else datetime.date.fromisoformat(str(since)[:10])
        return (datetime.date.fromisoformat(today) - d).days >= regular_min_days()
    except ValueError:
        return unknown


def regular_price_due(product: dict, today: str) -> bool:
    """定番の価格を詳細ページで取り直す時期か(まだ無い・regular_price_recheck_days 日以上たった)。"""
    last = product.get("price_checked_at")
    if product.get("price") is None or not last:
        return True
    try:
        days = (datetime.date.fromisoformat(today) - datetime.date.fromisoformat(last)).days
    except ValueError:
        return True
    return days >= int(CONFIG.get("regular_price_recheck_days", 14))


def regular_order(chain: str, regulars: list[dict]) -> list[dict]:
    """詳細の後追いの順番: 記録の無い品(新規)→記録済みで価格の確認が古い品。並べ替えは安定(同じ条件なら一覧の順)。"""
    def key(e):
        p = load_product(chain, e["pid"])
        if p is None:
            return (0, "")
        return (1, str(p.get("price_checked_at") or ""))
    return sorted(regulars, key=key)


def requests_left(getter, chain: str) -> int | None:
    """この回のリクエスト上限の残り。上限・取得数が分からない取得器(テストの偽物)は None(制限なし)。"""
    limit = MAX_REQUESTS.get(chain)
    counts = getattr(getter, "counts", None)
    if limit is None or not isinstance(counts, dict):
        return None
    return int(limit) - counts.get(chain, 0)


class RegularDetailBudget:
    """1回の巡回で詳細ページを取る定番の件数(regular_detail_max_per_run_by_chain)と、リクエスト上限の残りの見張り。"""

    def __init__(self, getter, chain: str, st: dict):
        self.getter, self.chain, self.st = getter, chain, st
        self.left = int((CONFIG.get("regular_detail_max_per_run_by_chain") or {}).get(chain, 0))

    def take(self, need_requests: int) -> bool:
        rest = requests_left(self.getter, self.chain)
        if self.left <= 0 or (rest is not None and rest < need_requests):
            self.st["regular_detail_deferred"] = self.st.get("regular_detail_deferred", 0) + 1
            return False
        self.left -= 1
        return True


def dfam_card_old(card_id: str | None, today: str) -> bool:
    """ドトール・エクセルシオールのカードが、公式の登録(商品IDの日時)から定番とみなす日数を過ぎているか。
    日時の形でない古い形式のID(4〜8桁。ココア・ロイヤルミルクティー等の昔からの品)は過ぎている扱い。"""
    if not card_id:
        return False
    return regular_old_enough(parsers.doutor_card_date(card_id), today, unknown=True)


def dfam_card_regulars(chain: str, cards: dict[str, dict], taken: set[str], labels: dict[str, str],
                       skip_cats: set[str], official_url, today: str, st: dict) -> list[dict]:
    """カテゴリ一覧のカードのうち、定番として読む品(季節のおすすめ・NEW印に無い、登録から日数を過ぎた品)。
    限定として記録済みの品は、日数を過ぎるまで今までどおり限定(終了判定は present_extra で守られる)。
    モーニング等(skip_cats)だけに載る品は、時間帯の限定のセットなので定番として読まない(サンマルクカフェと同じ)。"""
    out = []
    waiting = 0
    for cid, c in cards.items():
        if cid in taken or c.get("is_new"):
            continue
        cats = [x for x in c["cats"] if x not in skip_cats]
        if not cats:
            continue
        rec = load_product(chain, cid)
        old = dfam_card_old(cid, today)
        if rec is not None and not is_regular_record(rec):
            if not old:
                continue
        elif rec is None and not old:
            waiting += 1
            continue
        out.append({"pid": cid, "name": c["name"], "price": None, "price_max": None, "from": False, "prices": [],
                    "reservation": None, "card_id": cid, "kind": REGULAR_KIND, "official_url": official_url(cid),
                    "category": labels.get(cats[0]), "cats": cats, "regular": True})
    if waiting:
        st["regular_waiting"] = st.get("regular_waiting", 0) + waiting
    return out


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------

class Robots:
    """ホストごとに robots.txt を1回だけ取る。404・HTML(robots.txtが無いサイトが返すページ)は全許可。
    取得に失敗したときも全許可として続行する(警告のみ)。403等のブロックは BlockedError。"""

    def __init__(self, getter, chain: str, stats_st: dict):
        self.getter = getter
        self.chain = chain
        self.st = stats_st
        self.parsers: dict[str, urllib.robotparser.RobotFileParser] = {}

    def allowed(self, base: str, path: str) -> bool:
        rp = self.parsers.get(base)
        if rp is None:
            text = None
            try:
                text = self.getter(self.chain, base + "/robots.txt")
                self.st["list_requests"] += 1
            except NotFoundError:
                self.st["list_requests"] += 1
            except BlockedError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[warn] {self.chain} {base}/robots.txt 取得失敗(全許可として続行): {e}", file=sys.stderr)
            if text and re.search(r"<\s*html", text[:500], re.I):
                text = None  # robots.txtの代わりにHTMLを返すサイト
            rp = urllib.robotparser.RobotFileParser()
            rp.parse((text or "User-agent: *\nAllow: /").splitlines())
            self.parsers[base] = rp
        return rp.can_fetch(UA, base + path)


# ---------------------------------------------------------------------------
# 共通の巡回の流れ
# ---------------------------------------------------------------------------

class Run:
    """1チェーンの1回の巡回の状態と、共通の後処理(記録・追跡・終了判定)。"""

    def __init__(self, chain: str, pending: dict, stats: dict, today: str | None):
        self.chain = chain
        # 日付を指定した実行(テスト)では、初回観測の時刻もその日にそろえる
        self.now = now_iso() if today is None else f"{today}T07:00:00+09:00"
        self.today = today or today_jst()
        self.pending = pending
        self.pending.setdefault(chain, {})
        stats.setdefault(chain, new_stats())
        self.stats = stats
        self.st = stats[chain]

    def block(self, where: str, e: Exception) -> None:
        self.st["blocked"] = True
        print(f"[blocked] {self.chain} {where}: {e}", file=sys.stderr)

    def fail_detail(self, pid: str, url: str, reason: str) -> None:
        self.st["failed"] += 1
        self.pending[self.chain][pid] = {"url": url, "reason": reason, "checked_at": self.now}

    def finish(self, entries: dict[str, dict], list_ok: bool, build, refresh=None, enrich=None,
               present_extra: set[str] | None = None, limited_kind: str | None = None) -> None:
        """entries({商品ID: 一覧の項目})を記録する。定番の項目は entry["regular"]=True(add_regulars で足す)。

        build(entry) -> 新規レコード(ネットワークに触らない。一覧の情報だけで作る)
        refresh(existing, entry) -> 既存レコードに一覧の最新の項目を反映(純粋な更新。変更があれば True)
        enrich(product, entry, is_new) -> 詳細の取得で栄養などを埋める(ネットワークに触れてよい。変更があれば True)
        present_extra: 記録対象ではないが「公式サイトにまだ載っている」ことを示すID(終了判定に足す)
        limited_kind: 定番として記録した品が限定として載ったときに戻す種別(チェーンの限定の種別)
        """
        chain, st, today = self.chain, self.st, self.today
        # 限定の品が1件も無い回は、従来どおり一覧が壊れた疑いとして終了判定をしない(定番だけでは信用しない)
        n_limited = sum(1 for e in entries.values() if not e.get("regular"))
        st["list_ok"] = bool(list_ok and n_limited)
        st["limited_seen"] = n_limited
        st["regular_seen"] = len(entries) - n_limited
        # 急減の見張りは限定の件数で見る(これまでの list_state と同じ基準。定番の読み取りの崩れは regular_guard が見る)
        if st["list_ok"] and not ratio_ok(chain, n_limited, today):
            st["list_ok"] = False
        baseline = baseline_for(chain)
        entries = burst_filter(chain, entries, baseline, self.pending, self.stats, today)
        # 限定→定番の切り替えが一度に多すぎる回は、判定の崩れを疑って切り替えない
        switching = [pid for pid, e in entries.items()
                     if e.get("regular") and (p := load_product(chain, pid)) is not None and not is_regular_record(p)]
        switch_max = int(CONFIG.get("regular_switch_max_per_run", 10))
        hold_switch = len(switching) > switch_max
        if hold_switch:
            st["regular_switch_held"] = len(switching)
            print(f"[WARNING] {chain}: 限定として記録した{len(switching)}件が一度に定番として載った(上限{switch_max}件)。"
                  "判定の崩れの疑いがあるので、この回は種別を切り替えない", file=sys.stderr)
        for pid, e in entries.items():
            existing = load_product(chain, pid)
            is_new = existing is None
            if is_new:
                product = build(e)
                key = "regular_created" if e.get("regular") else "new_products"  # 定番は「新規」の通知に数えない
                st[key] = st.get(key, 0) + 1
                changed = True
            else:
                product = existing
                relaunched = touch_seen(product, e.get("price"), e.get("price_max"), today)
                if relaunched:
                    st["relaunched"] = st.get("relaunched", 0) + 1
                if e.get("regular") and not is_regular_record(product):
                    if hold_switch:
                        e = {**e, "regular": False, "switch_held": True}
                    else:
                        make_regular(product, today)
                        st["switched_to_regular"] = st.get("switched_to_regular", 0) + 1
                elif not e.get("regular") and is_regular_record(product) and limited_kind:
                    make_limited(product, limited_kind)
                # 切り替えを見送った回は、種別も中身も今の記録のまま(最終確認日・価格の追跡だけ)
                if refresh and not e.get("switch_held"):
                    refresh(product, e)
                changed = True
            if enrich is not None and not st["blocked"] and not e.get("switch_held"):
                try:
                    enrich(product, e, is_new)
                except BlockedError as ex:
                    self.block(f"detail {pid}", ex)
                except NotFoundError as ex:
                    self.fail_detail(pid, e.get("official_url") or "", f"404: {ex}")
                except Exception as ex:  # noqa: BLE001
                    self.fail_detail(pid, e.get("official_url") or "", f"fetch_error: {ex}")
                else:
                    self.pending[chain].pop(pid, None)
            if changed:
                save_product(chain, product)
            if st["blocked"]:
                break
        if st["list_ok"] and not st["blocked"]:
            if baseline is None:
                save_baseline(chain, set(entries))
            apply_missing(chain, set(entries) | (present_extra or set()), today, st)


# ---------------------------------------------------------------------------
# 商品レコードの共通部分
# ---------------------------------------------------------------------------

def base_product(chain: str, pid: str, name: str, now: str, today: str) -> dict:
    """全チェーン共通のレコードの骨格。**説明文・画像は持たない**(規約対策)。"""
    return {
        "chain": chain,
        "product_id": pid,
        "name": name,
        "category": None,
        "price": None,
        "price_max": None,
        "price_note": None,
        "price_variants": None,
        "launch_date": None,
        "launch_date_source": None,
        "news_title": None,
        "news_url": None,
        "news_date": None,
        "listed_at": None,
        "planned_end_text": None,
        "nutrition": None,
        "nutrition_variants": None,
        "nutrition_note": None,
        "nutrition_source": None,
        "allergens": None,
        "allergen_source": None,
        "allergen_note": None,
        "limited_kind": None,
        "stores_note": None,
        "official_url": None,
        "first_seen_at": now,
        "last_seen_at": today,
        "status": "on_sale",
        "ended_observed_at": None,
        "missed_runs": 0,
        "price_history": [],
        "launch_search_runs": 0,
    }


def set_initial_price(product: dict, price: int | None, price_max: int | None, today: str) -> None:
    product["price_history"] = []
    product["price"] = None
    product["price_max"] = None
    record_price(product, price, price_max, today)


def nutrition_kcal(nut: dict | None) -> float | None:
    return (nut or {}).get("kcal")


def apply_nutrition(product: dict, variants: list[dict] | None, rep: dict | None, today: str) -> bool:
    """栄養を入れる。まだ空なら入れ、値が変わっていれば入れ替えて nutrition_changes に残す。変更があれば True。"""
    if not rep:
        return False
    new_nut = rep["nutrition"]
    new_vars = variants if variants and len(variants) > 1 else None
    old = product.get("nutrition")
    if old == new_nut and product.get("nutrition_variants") == new_vars and product.get("nutrition_label") == rep.get("label"):
        return False
    if old is not None and (old != new_nut):
        product.setdefault("nutrition_changes", []).append(
            {"date": today, "from_kcal": nutrition_kcal(old), "to_kcal": nutrition_kcal(new_nut)})
    product["nutrition"] = new_nut
    product["nutrition_variants"] = new_vars
    product["nutrition_label"] = rep.get("label")  # 代表の値がどのサイズ・条件のものか(Tall など)
    return True


def apply_allergens(product: dict, allergens: dict | None, today: str) -> bool:
    if allergens is None or product.get("allergens") == allergens:
        return False
    if product.get("allergens") is not None:
        product.setdefault("allergen_changes", []).append({"date": today})
    product["allergens"] = allergens
    return True


def due_for_recheck(product: dict, today: str) -> bool:
    """詳細を取り直す時期か(RECHECK_DAYS日以上たった、または一度も取れていない)。"""
    last = product.get("detail_checked_at")
    if not last:
        return True
    try:
        return (datetime.date.fromisoformat(today) - datetime.date.fromisoformat(last)).days >= RECHECK_DAYS
    except ValueError:
        return True


# ---- 発売日の照合(見出し・お知らせ・プレスリリース) -----------------------------

LAUNCH_WINDOW_BEFORE_DAYS = 120
LAUNCH_WINDOW_AFTER_DAYS = 14
LAUNCH_SEARCH_RUNS_MAX = 3  # 本文の取得まで使う探索は、新しい商品について最大この回数


def launch_name_keys(name: str) -> list[str]:
    """発売日の照合に使う、商品名の正規化キー(全体と、末尾の（単品）（ホット）・先頭の【店舗限定】を除いたもの)。
    短すぎるキー(4文字以下)は誤爆するので使わない。"""
    keys = []
    variants = [name,
                re.sub(r"[（(][^）)]*[）)]\s*$", "", name),
                re.sub(r"^【[^】]*】", "", name),
                re.sub(r"ミニサイズ", "", re.sub(r"[（(][^）)]*[）)]\s*$", "", name))]
    for v in variants:
        k = parsers.normalize_name(v)
        if len(k) >= 5 and k not in keys:
            keys.append(k)
    return keys


def raw_name_variants(name: str) -> list[str]:
    """本文の中で商品名を探すための、NFKC化した商品名の候補(全体・末尾の括弧なし・先頭の【】なし)。"""
    n = unicodedata.normalize("NFKC", name)
    out = []
    for v in (n, re.sub(r"[(][^)]*[)]\s*$", "", n), re.sub(r"^\[[^\]]*\]", "", re.sub(r"^【[^】]*】", "", n))):
        v = v.strip()
        if len(v) >= 4 and v not in out:
            out.append(v)
    return out


def competitor_keys(name: str, all_names: list[str]) -> list[str]:
    """同じチェーンの他の商品のうち、この商品の名前(正規化)を丸ごと含む、より長い名前のキー。
    「ジョイフルメドレー ティー」が「ジョイフルメドレー ティー ラテ」の記事に誤って結びつくのを防ぐために使う。"""
    mine = launch_name_keys(name)
    out: list[str] = []
    for other in all_names:
        if other == name:
            continue
        for ok in launch_name_keys(other):
            if any(m in ok and m != ok for m in mine) and ok not in out:
                out.append(ok)
    return out


def count_standalone(hay: str, key: str, competitors: list[str]) -> int:
    """hay の中の key の出現数から、より長い別商品の名前の中での出現を引いた数。"""
    n = hay.count(key)
    for c in competitors:
        if key in c:
            n -= hay.count(c) * c.count(key)
    return n


def find_launch(name: str, sources: list[dict], ref: str, all_names: list[str] | None = None) -> dict | None:
    """sources=[{title, text, date, url}] から、商品名が出てくる記事を探し、その発売日を返す。

    date が ref の前 LAUNCH_WINDOW_BEFORE_DAYS 日〜後 LAUNCH_WINDOW_AFTER_DAYS 日の記事だけを対象にする。
    発売日は記事の見出しから、無ければ本文の(商品名の近く→先頭の)「M月D日より」から取る。見つからなければ None。"""
    keys = launch_name_keys(name)
    if not keys or not ref:
        return None
    try:
        ref_d = datetime.date.fromisoformat(ref)
    except ValueError:
        return None
    comp = competitor_keys(name, all_names or [])
    lo = ref_d - datetime.timedelta(days=LAUNCH_WINDOW_BEFORE_DAYS)
    hi = ref_d + datetime.timedelta(days=LAUNCH_WINDOW_AFTER_DAYS)
    for s in sources:
        try:
            d = datetime.date.fromisoformat(s.get("date") or "")
        except ValueError:
            continue
        if not (lo <= d <= hi):
            continue
        title_n = parsers.normalize_name(s.get("title"))
        text = s.get("text") or ""
        text_n = parsers.normalize_name(text)
        in_title = any(count_standalone(title_n, k, comp) > 0 for k in keys)
        in_text = any(count_standalone(text_n, k, comp) > 0 for k in keys)
        if not (in_title or in_text):
            continue
        launch = parsers.launch_date_from_text(s.get("title"), d) if in_title else None
        via = "title"
        if launch is None and text:
            via = "body"
            # 商品名の近くの日付を優先し、無ければ本文の最初の発売日
            text_k = unicodedata.normalize("NFKC", text)
            dates = parsers.launch_dates_in_text(text_k, d)
            for v in raw_name_variants(name):
                pos = text_k.find(v)
                if pos >= 0 and dates:
                    near = min(dates, key=lambda x: abs(x[0] - pos))
                    if abs(near[0] - pos) <= 60:
                        launch = near[1]
                    break
            if launch is None and dates:
                launch = dates[0][1]
        if launch:
            return {"launch_date": launch, "title": s.get("title"), "url": s.get("url"), "date": s.get("date"), "via": via}
    return None


def apply_launch(product: dict, hit: dict, source: str) -> None:
    """発売日を入れる。商品名が見出しに無く本文でだけ見つかった記事は「_body」を付けて区別する
    (1本の記事が複数の商品を扱う・成分名として商品名が出る、などで商品ごとの発売日とずれることがあるため)。"""
    product["launch_date"] = hit["launch_date"]
    product["launch_date_source"] = source + ("_body" if hit.get("via") == "body" else "")
    product["news_title"] = hit["title"]
    product["news_url"] = hit["url"]
    product["news_date"] = hit["date"]


def launch_ref(product: dict) -> str:
    return product.get("listed_at") or (product.get("first_seen_at") or "")[:10]


def needs_launch(product: dict) -> bool:
    return product.get("launch_date") is None and product.get("status") != "ended"


# ---------------------------------------------------------------------------
# スターバックス
# ---------------------------------------------------------------------------

SBUX_LIST_BASE = "https://menu.starbucks.co.jp"
SBUX_PRODUCT_BASE = "https://product.starbucks.co.jp"
SBUX_STORIES_BASE = "https://stories.starbucks.co.jp"
SBUX_NUTRITION_URL = "https://product.starbucks.co.jp/allergy/nutrient/"
SBUX_ALLERGEN_URL = "https://product.starbucks.co.jp/allergy/allergen/"
SBUX_PAGE_SIZE = 10
SBUX_MAX_PAGES = 30
SBUX_MILK_NOTE = "ミルクは標準(ミルク変更なし。ミルクを使わない商品はそのまま)の値です。ミルクの変更やカスタマイズで変わります。詳しくは公式サイトでご確認ください"


def sbux_strip_paren(name: str) -> str:
    return re.sub(r"[（(](ホット|アイス|HOT|ICED?)[）)]\s*$", "", name).strip()


def sbux_build_targets(list_items: list[dict], nut: dict[str, dict]) -> dict[str, dict]:
    """記録対象 {商品コード: 項目} を決める。

    (a) 新作一覧(tag=new)にあって、栄養JSON(= 飲食物)にもある商品。グッズ・豆・ギフトは栄養JSONに無いので入らない。
    (b) 栄養JSONの STARBUCKS「季節のおすすめ」(c01)の商品のうち、(a)に入らなかったもの
        (新作一覧に載っていないホット/アイスの片方など)。価格は新作一覧に同じ名前(ホット/アイス表記を除く)が
        あればそこから、無ければ価格なし(null)。is_menu_product が false で価格も分からないものは入れない。"""
    by_norm: dict[str, dict] = {}
    for it in list_items:
        by_norm.setdefault(parsers.normalize_name(it["name"]), it)
    targets: dict[str, dict] = {}
    for it in list_items:
        n = nut.get(it["code"])
        if n:
            targets[it["code"]] = {"code": it["code"], "name": it["name"], "list": it, "nut": n}
    for code, n in nut.items():
        if code in targets or not (n["seasonal"] and n["top"] == "STARBUCKS" and n["store"] == "regular"):
            continue
        key = parsers.normalize_name(n["name"])
        li = by_norm.get(key) or by_norm.get(parsers.normalize_name(sbux_strip_paren(n["name"])))
        if li is None and not n["is_menu_product"]:
            continue
        targets[code] = {"code": code, "name": n["name"] if li is None else (li["name"] if key in by_norm else n["name"]),
                         "list": li, "nut": n}
    return targets


def sbux_entry(t: dict) -> dict:
    li, n = t["list"], t["nut"]
    price, pmax = (li["price_min"], li["price_max"]) if li else (None, None)
    if li and price is None:
        price, pmax = li["price"], li["price"]
    return {
        "pid": t["code"], "code": t["code"], "name": t["name"], "price": price, "price_max": pmax,
        "purchase_methods": li["purchase_methods"] if li else [], "certain_stores": bool(li and li["certain_stores"]),
        "nut": n, "official_url": f"{SBUX_LIST_BASE}/{t['code']}",
    }


def sbux_stores_note(e: dict) -> str | None:
    labels = [parsers.SBUX_PURCHASE_LABEL.get(p, p) for p in e["purchase_methods"]]
    if not labels:
        return None
    note = "・".join(labels)
    if e["certain_stores"]:
        note += "(一部店舗のみ)"
    return note


# 定番(2026-12-27から): カテゴリ別の一覧API(category_code=beverage / food。10件ずつ、飲料約200・フード約70で約29本)を、
# 1回の巡回で数本ずつ順番に取る(分割取得)。続きの位置と「いつ一覧で見たか」は data/starbucks_regular_list.json に持つ。
#  ・定番として読むのは、栄養JSONの STARBUCKS 通常店舗(regular)にあって、季節のおすすめ(c01)・カスタマイズ(c09)でない品。
#    グッズ(ポットサービス等)は栄養JSONに無いので入らない。リザーブ・ロースタリー・ティー&カフェ専用の品も入れない。
#  ・新しい定番を作る・価格を更新するのは、その回に取ったページに載っていた品だけ(価格の記録日を実際に見た日にするため)。
#  ・記録済みの定番が「まだ載っている」とみなすのは、栄養JSONにあって、かつ直近2回の一巡(完了したもの)の中で
#    一覧に見えた品。ページ送りの途中で並びがずれて1回見落としても、終了にしない。
#  ・1回に取るページ数は starbucks_regular_pages_per_run まで、かつリクエスト上限(max_requests_per_run)から
#    使用済みとプレスリリース用の取り置き(robots・RSS・本文の上限)を引いた残りまで。既存の巡回を圧迫しない。
SBUX_REGULAR_CATEGORIES = ("beverage", "food")
SBUX_REGULAR_EXCLUDE_CATEGORY_IDS = {"c01", "c09"}  # 季節のおすすめ(限定側で扱う)・カスタマイズ(商品ではない)
SBUX_REGULAR_PRICE_NOTE = "公式サイトのメニュー一覧の表示(税込)。サイズや店内飲食・持ち帰りで異なります"


def sbux_regular_state_path() -> Path:
    return DATA / "starbucks_regular_list.json"


def sbux_regular_qualifies(n: dict) -> bool:
    """栄養JSONの商品が、定番として読む範囲(STARBUCKS の通常店舗・季節のおすすめ/カスタマイズ以外)か。"""
    return (n.get("top") == "STARBUCKS" and n.get("store") == "regular" and not n.get("seasonal")
            and n.get("category_id") not in SBUX_REGULAR_EXCLUDE_CATEGORY_IDS)


def sbux_regular_budget(getter, chain: str, st: dict) -> int:
    """この回に定番の一覧を何ページ取ってよいか。"""
    per = int(CONFIG.get("starbucks_regular_pages_per_run", 8))
    limit = MAX_REQUESTS.get(chain)
    if limit is None:
        return max(0, per)
    counts = getattr(getter, "counts", None)
    used = counts.get(chain, 0) if isinstance(counts, dict) else st["list_requests"] + st["detail_requests"]
    reserve = 2 + int(CONFIG.get("starbucks_article_fetch_max", 4))  # stories の robots・RSS・記事本文
    return max(0, min(per, int(limit) - used - reserve))


def sbux_regular_fetch(getter, chain: str, st: dict, state: dict, today: str) -> list[dict]:
    """定番の一覧を予算の範囲で続きから取り、state を進める。取れた項目(category_code 付き)を返す。
    ブロックは BlockedError のまま上げる。取得失敗・構造変更はその回の取得をやめる(続きの位置は進めない)。"""
    pages = sbux_regular_budget(getter, chain, st)
    st["regular_pages"] = 0
    if pages <= 0:
        st["regular_pages_skipped"] = True
        print("[info] starbucks: リクエスト上限の残りが無いので、この回は定番の一覧を取らない", file=sys.stderr)
        return []
    cats = state.setdefault("categories", {})
    cursor = state.setdefault("cursor", {"category": SBUX_REGULAR_CATEGORIES[0], "start": 0})
    if cursor.get("category") not in SBUX_REGULAR_CATEGORIES:
        cursor.update(category=SBUX_REGULAR_CATEGORIES[0], start=0)
    got: list[dict] = []
    done_this_run: set[str] = set()
    for _ in range(pages):
        cat_code = cursor["category"]
        start = int(cursor.get("start") or 0)
        if cat_code in done_this_run:
            break  # 一覧が予算より小さいとき、同じ回に同じページを取り直さない
        cat = cats.setdefault(cat_code, {})
        if start == 0 or not cat.get("pass_started"):
            cat["pass_started"] = today  # 一巡の始まり(先頭のページを取り直す日も、その日を始まりにする)
        try:
            page = parsers.parse_sbux_list(getter(chain, f"{SBUX_LIST_BASE}/api/v1/list?category_code={cat_code}&start={start}"))
            st["list_requests"] += 1
        except BlockedError:
            raise
        except Exception as e:  # noqa: BLE001  取得失敗・構造変更。続きは翌日
            print(f"[warn] starbucks 定番の一覧 {cat_code} start={start}: {e}", file=sys.stderr)
            st["regular_list_error"] = f"{cat_code} start={start}: {e}"
            break
        st["regular_pages"] += 1
        cat["count"] = page["count"]
        got.extend({**it, "category_code": cat_code} for it in page["items"])
        start += SBUX_PAGE_SIZE
        if not page["items"] or start >= page["count"]:
            # 一巡が終わった。完了した一巡の開始日を直近2回分だけ残し、次のカテゴリへ
            done = list(cat.get("completed_passes") or []) + [cat.get("pass_started") or today]
            cat["completed_passes"] = done[-2:]
            cat["pass_started"] = None
            done_this_run.add(cat_code)
            nxt = SBUX_REGULAR_CATEGORIES[(SBUX_REGULAR_CATEGORIES.index(cat_code) + 1) % len(SBUX_REGULAR_CATEGORIES)]
            cursor.update(category=nxt, start=0)
        else:
            cursor["start"] = start
    seen = state.setdefault("items", {})
    for it in got:
        seen[it["code"]] = {"name": it["name"], "category_code": it["category_code"], "seen_at": today}
    # 直近2回の一巡のどちらにも見えなかった品は、もう一覧に居ない(覚えておく必要もない)
    for code in [c for c, v in seen.items() if not sbux_regular_listed(state, c)]:
        seen.pop(code)
    return got


def sbux_regular_listed(state: dict, code: str) -> bool:
    """定番の一覧に「まだ載っている」とみなせるか。完了した一巡が2回そろうまでは、一度でも見えていれば載っている扱い。"""
    v = (state.get("items") or {}).get(code)
    if not v:
        return False
    passes = ((state.get("categories") or {}).get(v.get("category_code")) or {}).get("completed_passes") or []
    if len(passes) < 2:
        return True
    return str(v.get("seen_at") or "") >= str(passes[-2])


class PressSources:
    """発売日の照合に使う記事の一覧。必要になるまで取らない(遅延取得)。取得に失敗したら空のまま続行。"""

    def __init__(self, loader):
        self.loader = loader
        self.items: list[dict] | None = None

    def get(self) -> list[dict]:
        if self.items is None:
            try:
                self.items = self.loader()
            except BlockedError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 発売日の照合元の取得に失敗(発売日なしで続行): {e}", file=sys.stderr)
                self.items = []
        return self.items


def crawl_starbucks(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    chain = "starbucks"
    run = Run(chain, pending, stats, today)
    st, today, now = run.st, run.today, run.now
    robots = Robots(getter, chain, st)
    try:
        if not robots.allowed(SBUX_LIST_BASE, "/api/v1/list") or not robots.allowed(SBUX_PRODUCT_BASE, "/allergy/json/nutritions.json"):
            print("[skip] starbucks: robots.txtでDisallow", file=sys.stderr)
            return
        # 新作一覧: count 件になるまで10件ずつ
        items: list[dict] = []
        total = None
        complete = True
        start = 0
        for _ in range(SBUX_MAX_PAGES):
            try:
                page = parsers.parse_sbux_list(getter(chain, f"{SBUX_LIST_BASE}/api/v1/list?tag=new&start={start}"))
                st["list_requests"] += 1
            except BlockedError:
                raise
            except Exception as e:  # noqa: BLE001  取得失敗・構造変更
                print(f"[warn] starbucks 新作一覧 start={start}: {e}", file=sys.stderr)
                complete = False
                break
            total = page["count"]
            items.extend(page["items"])
            start += SBUX_PAGE_SIZE
            if not page["items"] or len(items) >= total:
                break
        else:
            complete = False
        if not items or (total is not None and len(items) < total):
            complete = False
        if not items:
            return  # 一覧が取れない回は何も更新しない(list_ok=False のまま)
        # 栄養JSONが記録対象の定義(飲食物かどうか)なので、読めなければこの回は記録しない
        try:
            nut = parsers.parse_sbux_nutrition(getter(chain, f"{SBUX_PRODUCT_BASE}/allergy/json/nutritions.json"))
            st["list_requests"] += 1
        except BlockedError:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[warn] starbucks 栄養JSON: {e}", file=sys.stderr)
            return
        allergens: dict[str, dict] = {}
        try:
            allergens = parsers.parse_sbux_allergens(getter(chain, f"{SBUX_PRODUCT_BASE}/allergy/json/allergens.json"))
            st["list_requests"] += 1
        except BlockedError:
            raise
        except Exception as e:  # noqa: BLE001  アレルゲンだけ取れなくても記録は続ける(次回以降に埋める)
            print(f"[warn] starbucks アレルゲンJSON: {e}", file=sys.stderr)
            st["failed"] += 1
        # 定番の一覧(分割取得)。限定の記録に要る取得が済んでから、残りの予算で取る
        reg_state = load_json(sbux_regular_state_path(), {})
        reg_today = sbux_regular_fetch(getter, chain, st, reg_state, today) if regular_enabled() or on_sale_regulars(chain) else []
    except BlockedError as e:
        run.block("list", e)
        return
    save_json(sbux_regular_state_path(), reg_state, sort_keys=True)

    targets = sbux_build_targets(items, nut)
    # 新作一覧に載ることがある定番(日替わりの豆など)は、運営者の指定で記録しない(config の starbucks_exclude_names)
    excluded = set(CONFIG.get("starbucks_exclude_names") or [])
    targets = {code: t for code, t in targets.items() if sbux_entry(t)["name"] not in excluded}
    entries = {code: sbux_entry(t) for code, t in targets.items()}
    all_names = [e["name"] for e in entries.values()]

    # 定番: その回に取ったページの品(価格つき・新規の候補)を先に、続いて記録済みでまだ載っている品(価格なし。追跡だけ)
    regulars: list[dict] = []
    picked: set[str] = set()
    for it in reg_today:
        n = nut.get(it["code"])
        if it["code"] in picked or not n or not sbux_regular_qualifies(n) or it["name"] in excluded:
            continue
        picked.add(it["code"])
        price, pmax = it["price_min"], it["price_max"]
        if price is None:
            price, pmax = it["price"], it["price"]
        regulars.append({
            "pid": it["code"], "code": it["code"], "name": it["name"], "price": price, "price_max": pmax,
            "purchase_methods": it["purchase_methods"], "certain_stores": it["certain_stores"], "nut": n,
            "category": n["category"], "list_category": it["category_code"],
            "official_url": f"{SBUX_LIST_BASE}/{it['code']}", "regular": True,
        })
    # 販売中の限定の品で、新作一覧・季節のおすすめから外れて定番の一覧に居るもの(entries に無い)も、ここで定番として拾う
    # (ページを取る日まで待つと、その間に「終了→再登場」になってしまうため)
    for p in load_chain_products(chain):
        code = p["product_id"]
        if p.get("status") != "on_sale" or code in entries:
            continue
        n = nut.get(code)
        if code in picked or not n or not sbux_regular_qualifies(n) or not sbux_regular_listed(reg_state, code):
            continue
        picked.add(code)
        regulars.append({
            "pid": code, "code": code, "name": p["name"], "price": None, "price_max": None,
            "purchase_methods": [], "certain_stores": False, "nut": n, "category": n["category"],
            "official_url": f"{SBUX_LIST_BASE}/{code}", "regular": True,
        })
    complete_reg, protect = regular_guard(chain, regulars, entries, run)
    add_regulars(chain, entries, regulars, st)

    def feed_loader():
        feed = parsers.parse_wp_feed(getter(chain, f"{SBUX_STORIES_BASE}/press/press-releases/feed/"))
        st["list_requests"] += 1
        return [{"title": f["title"], "text": f["summary"], "date": f["date"], "url": f["link"]} for f in feed]

    press = PressSources(feed_loader)
    body_budget = {"left": int(CONFIG.get("starbucks_article_fetch_max", 4))}
    bodies: dict[str, str] = {}

    def fetch_bodies(sources: list[dict]) -> list[dict]:
        """見出しに発売日の語がある新しい記事の本文を、上限つきで取る(記事ごとに1回。この実行の中だけで持つ)。"""
        out = []
        for s in sources:
            if not parsers.launch_date_from_text(s["title"], datetime.date.fromisoformat(s["date"])) and not re.search(r"発売|登場|販売", s["title"]):
                continue
            if s["url"] in bodies:
                if bodies[s["url"]]:
                    out.append({**s, "text": bodies[s["url"]]})
                continue
            if body_budget["left"] <= 0:
                continue
            if not robots.allowed(SBUX_STORIES_BASE, "/press/"):
                break
            body_budget["left"] -= 1
            try:
                text = parsers.strip_html(getter(chain, s["url"]))
                st["detail_requests"] += 1
            except BlockedError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[warn] starbucks プレス本文 {s['url']}: {e}", file=sys.stderr)
                bodies[s["url"]] = ""  # 失敗した記事も、この実行の中では取り直さない
                continue
            bodies[s["url"]] = text
            out.append({**s, "text": text})
        return out

    def build(e):
        n = e["nut"]
        p = base_product(chain, e["pid"], e["name"], now, today)
        if e.get("regular"):
            p["category"] = e["category"]
            p["limited_kind"] = REGULAR_KIND
            p["price_note"] = SBUX_REGULAR_PRICE_NOTE if e["price"] is not None else None
        else:
            p["category"] = "ビバレッジ" if n["kind"] == "beverage" else "フード"
            p["limited_kind"] = "季節のおすすめ" if n["seasonal"] else "新作"
            p["price_note"] = "公式サイトの新作一覧の表示(税込)。サイズや店内飲食・持ち帰りで異なります" if e["price"] is not None else None
        set_initial_price(p, e["price"], e["price_max"], today)
        p["stores_note"] = sbux_stores_note(e)
        p["official_url"] = e["official_url"]
        p["nutrition_source"] = {"label": "スターバックス 栄養成分情報", "url": SBUX_NUTRITION_URL}
        p["allergen_source"] = {"label": "スターバックス アレルゲン情報", "url": SBUX_ALLERGEN_URL}
        if n["kind"] == "beverage":
            p["nutrition_note"] = SBUX_MILK_NOTE
            p["allergen_note"] = "ミルクは標準(ミルク変更なし)の場合の情報です"
        p["source_list"] = [f"menu.starbucks.co.jp/api/v1/list?category_code={e['list_category']}" if e.get("regular")
                            else "menu.starbucks.co.jp/api/v1/list?tag=new",
                            "product.starbucks.co.jp/allergy/json/nutritions.json"]
        return p

    def refresh(p, e):
        p["stores_note"] = sbux_stores_note(e) or p.get("stores_note")
        if e.get("regular"):
            # 定番は栄養JSONのカテゴリ(コーヒー・エスプレッソ・デザート…)で分ける。限定から切り替わった品もここで合わせる
            if e.get("category") and p.get("category") != e["category"]:
                p["category"] = e["category"]
            if e.get("price") is not None and p.get("price_note") != SBUX_REGULAR_PRICE_NOTE:
                p["price_note"] = SBUX_REGULAR_PRICE_NOTE
            return
        if p.get("limited_kind_before_regular") is not None:  # 定番から限定に戻った品は、限定の分け方に戻す
            p["category"] = "ビバレッジ" if e["nut"]["kind"] == "beverage" else "フード"
        if e["nut"]["seasonal"] and p.get("limited_kind") == "新作":
            p["limited_kind"] = "季節のおすすめ"

    def enrich(p, e, is_new):
        variants = parsers.sbux_nutrition_variants(e["nut"])
        rep = parsers.sbux_representative(variants)
        apply_nutrition(p, variants, rep, today)
        al = allergens.get(e["code"])
        if al is not None:
            apply_allergens(p, {"contains": al["contains"], "partial": []}, today)
        if is_regular_record(p):
            return  # 定番は発売日の照合をしない(栄養・アレルゲンは毎日の栄養JSONから。追加の取得は無い)
        if needs_launch(p) and (is_new or int(p.get("launch_search_runs") or 0) < LAUNCH_SEARCH_RUNS_MAX):
            ref = launch_ref(p)
            hit = find_launch(p["name"], press.get(), ref, all_names)
            if hit is None and int(p.get("launch_search_runs") or 0) < LAUNCH_SEARCH_RUNS_MAX:
                hit = find_launch(p["name"], fetch_bodies(press.get()), ref, all_names)
                p["launch_search_runs"] = int(p.get("launch_search_runs") or 0) + 1
            if hit:
                apply_launch(p, hit, "press_release")

    run.finish(entries, complete and complete_reg, build, refresh, enrich, present_extra=protect, limited_kind="新作")


# ---------------------------------------------------------------------------
# タリーズコーヒー
# ---------------------------------------------------------------------------

TULLYS_BASE = parsers.TULLYS_BASE
TULLYS_NUTRITION_NOTE = "公式サイトの表示。HOT/COLD・サイズごとのエネルギー(kcal)のみ公表されています"
TULLYS_ALLERGEN_NOTE = "公式ページの「特定原材料 8品目」の表示です。「特定原材料に準ずるもの20品目」は公式サイトでご確認ください"


def tullys_pid(path: str) -> str:
    """/menu/drink/coffee/26pumpkin_pudding_latte.html -> drink-coffee-26pumpkin_pudding_latte"""
    p = re.sub(r"^/menu/", "", path)
    p = re.sub(r"\.html$", "", p)
    return re.sub(r"[^A-Za-z0-9_\-]+", "-", p).strip("-")


def tullys_pick_primary_energy(energy: list[dict]) -> dict | None:
    for e in energy:
        if "Tall" in e["label"] and "HOT" in e["label"]:
            return e
    for e in energy:
        if "Tall" in e["label"]:
            return e
    return energy[0] if energy else None


def crawl_tullys(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    chain = "tullys"
    run = Run(chain, pending, stats, today)
    st, today, now = run.st, run.today, run.now
    robots = Robots(getter, chain, st)
    prefixes = tuple(CONFIG.get("tullys_record_prefixes") or ["/menu/drink/", "/menu/food/", "/menu/sweets/"])
    try:
        if not robots.allowed(TULLYS_BASE, parsers.TULLYS_LINEUP_PATH):
            print("[skip] tullys: robots.txtでDisallow", file=sys.stderr)
            return
        page = getter(chain, TULLYS_BASE + parsers.TULLYS_LINEUP_PATH)
        st["list_requests"] += 1
    except BlockedError as e:
        run.block("list", e)
        return
    except Exception as e:  # noqa: BLE001
        print(f"[warn] tullys 一覧取得失敗: {e}", file=sys.stderr)
        return
    lineup = parsers.parse_tullys_lineup(page)
    if not lineup:
        print("[warn] tullys 一覧: 商品が0件(構造変更の疑い)", file=sys.stderr)
        return
    entries: dict[str, dict] = {}
    skipped = []
    all_names = [it["name"] for it in lineup]
    for it in lineup:
        if not it["path"].startswith(prefixes):
            skipped.append(it["name"])  # 豆・グッズ・ハニー/グロッサリー等(栄養が無い非飲食物は記録しない)
            continue
        pid = tullys_pid(it["path"])
        entries[pid] = {"pid": pid, "path": it["path"], "name": it["name"], "listed_at": it["listed_at"],
                        "official_url": TULLYS_BASE + it["path"], "price": None, "price_max": None}
    st["skipped_non_food"] = skipped

    # 定番(2026-12-27から): カテゴリ別ページ(ドリンク・フード・スイーツの3本)。1本でも読めない回は定番を読まない
    # (記録済みの定番は終了判定から外す。限定の記録・終了判定は今までどおり続ける)
    regulars: list[dict] = []
    if regular_enabled() or on_sale_regulars(chain):
        cat_items: list[dict] = []
        cat_ok = True
        try:
            for path in CONFIG.get("tullys_category_paths") or parsers.TULLYS_CATEGORY_PATHS:
                if not robots.allowed(TULLYS_BASE, path):
                    cat_ok = False
                    continue
                try:
                    got = parsers.parse_tullys_category(getter(chain, TULLYS_BASE + path))
                    st["list_requests"] += 1
                except BlockedError:
                    raise
                except Exception as e:  # noqa: BLE001
                    print(f"[warn] tullys 定番のカテゴリ {path} 取得失敗(この回は定番を読まない): {e}", file=sys.stderr)
                    cat_ok = False
                    continue
                if not got:
                    print(f"[warn] tullys 定番のカテゴリ {path}: 商品が0件(構造変更の疑い。この回は定番を読まない)", file=sys.stderr)
                    cat_ok = False
                    continue
                cat_items.extend(got)
        except BlockedError as e:
            run.block("list(category)", e)
            return
        if cat_ok:
            regulars = tullys_regulars(chain, cat_items, entries, prefixes, today, st)
        else:
            st["regular_list_error"] = True
    complete_reg, protect = regular_guard(chain, regulars, entries, run)
    add_regulars(chain, entries, regular_order(chain, regulars), st)
    reg_budget = RegularDetailBudget(getter, chain, st)

    def press_loader():
        out = []
        years = {today[:4]}
        years |= {str(int(today[:4]) - 1)} if today[5:7] in ("01", "02") else set()
        for y in sorted(years, reverse=True):
            if not robots.allowed(TULLYS_BASE, f"/company/pressrelease/{y}_index.html"):
                continue
            try:
                html = getter(chain, f"{TULLYS_BASE}/company/pressrelease/{y}_index.html")
            except NotFoundError:
                continue
            st["list_requests"] += 1
            out += [{"title": r["title"], "text": "", "date": r["date"], "url": TULLYS_BASE + r["path"]}
                    for r in parsers.parse_tullys_press(html)]
        return out

    press = PressSources(press_loader)
    recheck_left = {"n": RECHECK_MAX}

    def build(e):
        p = base_product(chain, e["pid"], e["name"], now, today)
        p["category"] = {"drink": "ドリンク", "food": "フード", "sweets": "スイーツ"}.get(e["pid"].split("-", 1)[0], None)
        p["listed_at"] = e["listed_at"]
        p["limited_kind"] = "季節の新商品"
        p["official_url"] = e["official_url"]
        p["stores_note"] = "店舗により取り扱いや価格が異なる場合があります"
        p["nutrition_source"] = {"label": "タリーズコーヒー 商品情報", "url": e["official_url"]}
        p["allergen_source"] = {"label": "タリーズコーヒー 商品情報", "url": e["official_url"]}
        p["source_list"] = ["www.tullys.co.jp/menu/seasonal_lineup/"]
        if e.get("regular"):
            # 定番はカテゴリページの見出し(コーヒー／エスプレッソ・サンドイッチ…)で分ける。
            # 公式の掲載日(data-new)は定番かどうかの判定にだけ使い、記録しない(表示は記録開始日)
            p["category"] = e.get("category") or p["category"]
            p["listed_at"] = None
            p["limited_kind"] = REGULAR_KIND
            p["tullys_path"] = e["path"]
            p["source_list"] = ["www.tullys.co.jp" + e["page"]]
        return p

    def refresh(p, e):
        if e.get("regular"):
            if e.get("category") and p.get("category") != e["category"]:
                p["category"] = e["category"]
            if p.get("tullys_path") != e["path"]:
                # 年の接頭辞の付け替えなどで公式のURLが変わった定番(名前で同じ記録に引き継いだ)
                if p.get("tullys_path") or e.get("carried"):
                    p.setdefault("path_changes", []).append({"date": today, "from": p.get("tullys_path") or "", "to": e["path"]})
                p["tullys_path"] = e["path"]
                p["official_url"] = e["official_url"]
                p["nutrition_source"] = {"label": "タリーズコーヒー 商品情報", "url": e["official_url"]}
                p["allergen_source"] = {"label": "タリーズコーヒー 商品情報", "url": e["official_url"]}
            return
        if e.get("listed_at") and not p.get("listed_at"):
            p["listed_at"] = e["listed_at"]

    def enrich(p, e, is_new):
        if is_regular_record(p):
            # 定番: 詳細ページ(価格・kcal・アレルゲン)は新規と regular_price_recheck_days ごと。別枠の上限まで。発売日は探さない
            if not regular_price_due(p, today) or not reg_budget.take(1):
                return
            tullys_detail(p, e, p.get("price") is None and not p.get("price_history"))
            p["price_checked_at"] = today
            return
        if needs_launch(p) and (is_new or int(p.get("launch_search_runs") or 0) < LAUNCH_SEARCH_RUNS_MAX):
            hit = find_launch(p["name"], press.get(), launch_ref(p), all_names)
            if hit:
                apply_launch(p, hit, "press_release")
            else:
                p["launch_search_runs"] = int(p.get("launch_search_runs") or 0) + 1
        if not is_new:
            if not due_for_recheck(p, today) or recheck_left["n"] <= 0:
                return
            recheck_left["n"] -= 1
        tullys_detail(p, e, is_new)

    def tullys_detail(p, e, is_new):
        if not robots.allowed(TULLYS_BASE, e["path"]):
            return
        html = getter(chain, TULLYS_BASE + e["path"])
        st["detail_requests"] += 1
        d = parsers.parse_tullys_detail(html)
        if d is None:
            raise ValueError("詳細ページの構造が想定と違う")
        p["detail_checked_at"] = today
        prices = d["prices"]
        if prices:
            lo = min(x["price"] for x in prices)
            hi = max(x["price"] for x in prices)
            p["price_variants"] = [{"label": x["label"], "price": x["price"]} for x in prices] if len(prices) > 1 else None
            p["price_note"] = "税込。店内飲食・テイクアウトは同一価格(公式の表記)。店舗により異なる場合があります"
            if is_new:
                set_initial_price(p, lo, hi, today)
            else:
                record_price(p, lo, hi, today)
        energy = d["energy"]
        if energy:
            variants = [{"label": x["label"] or None, "nutrition": {"kcal": x["kcal"]}} for x in energy]
            rep = tullys_pick_primary_energy(energy)
            rep_v = {"label": rep["label"], "nutrition": {"kcal": rep["kcal"]}}
            apply_nutrition(p, variants, rep_v, today)
            p["nutrition_note"] = TULLYS_NUTRITION_NOTE
        if d["allergens"] is not None:
            apply_allergens(p, {"contains": d["allergens"]["contains"], "partial": [],
                                "none_listed": d["allergens"]["none_listed"]}, today)
            p["allergen_note"] = TULLYS_ALLERGEN_NOTE

    run.finish(entries, complete_reg, build, refresh, enrich, present_extra=protect, limited_kind="季節の新商品")


def tullys_regulars(chain: str, cat_items: list[dict], entries: dict[str, dict], prefixes: tuple, today: str,
                    st: dict) -> list[dict]:
    """カテゴリ別ページの品のうち、定番として読むもの。
    ・季節の新商品(entries)にある品は限定を優先する。豆・グッズ(prefixes の外)は読まない
    ・公式の掲載日(data-new)から日数を過ぎた品が定番。過ぎていない品は記録せずに待つ。
      限定として記録済みの品は、日数を過ぎるまで今までどおり(季節の新商品から外れたら終了)
    ・公式のURL(年の接頭辞つきのslug)が変わった定番は、同じ大分類(drink/food/sweets)・同じ名前で、元のURLが
      今日のページに無い記録済みの定番が1件だけあれば、その記録に引き継ぐ(日数を待たない)"""
    paths_today = {it["path"] for it in cat_items}
    orphans: dict[tuple[str, str], list[str]] = {}
    for p in load_chain_products(chain):
        if is_regular_record(p) and p.get("tullys_path") and p["tullys_path"] not in paths_today:
            key = (p["product_id"].split("-", 1)[0], parsers.normalize_name(p["name"]))
            orphans.setdefault(key, []).append(p["product_id"])
    out: list[dict] = []
    seen: set[str] = set()
    waiting = 0
    for it in cat_items:
        if not it["path"].startswith(prefixes):
            continue
        pid = tullys_pid(it["path"])
        if pid in entries or pid in seen:
            continue
        seen.add(pid)
        rec = load_product(chain, pid)
        old = regular_old_enough(it.get("listed_at"), today, unknown=False)
        carried = None
        if rec is None:
            cands = orphans.get((pid.split("-", 1)[0], parsers.normalize_name(it["name"]))) or []
            if len(cands) == 1 and cands[0] not in entries and cands[0] not in seen:
                carried = cands[0]
        if carried:
            seen.add(carried)
            pid = carried
        elif rec is not None and not is_regular_record(rec):
            if not old:
                continue
        elif rec is None and not old:
            waiting += 1
            continue
        page = "/" + "/".join(it["path"].strip("/").split("/")[:2]) + "/"
        out.append({"pid": pid, "path": it["path"], "name": it["name"], "listed_at": it.get("listed_at"),
                    "official_url": TULLYS_BASE + it["path"], "price": None, "price_max": None,
                    "category": it.get("section"), "page": page, "carried": bool(carried), "regular": True})
    if waiting:
        st["regular_waiting"] = st.get("regular_waiting", 0) + waiting
    return out


# ---------------------------------------------------------------------------
# コメダ珈琲店
# ---------------------------------------------------------------------------

KOMEDA_BASE = parsers.KOMEDA_BASE
KOMEDA_NOTICE_PATH = "/v1/hp/notice?limit=20&type=2&offset=0"
KOMEDA_PRICE_NOTE = "税込。店舗により価格が異なるため、公式の全国の価格帯(最小〜最大)を表示しています"


def crawl_komeda(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    """コメダ: 一覧は内部API(おすすめ category=903)。構造が変わったら「構造変更の疑い」として list_failed 扱いにし、
    終了判定をしない(レスポンスは dict {"constant","menus"}。list だけ・menus 無しは ValueError)。"""
    chain = "komeda"
    run = Run(chain, pending, stats, today)
    st, today, now = run.st, run.today, run.now
    robots = Robots(getter, chain, st)
    try:
        if not robots.allowed(KOMEDA_BASE, "/v1/hp/menu"):
            print("[skip] komeda: robots.txtでDisallow", file=sys.stderr)
            return
        page = getter(chain, KOMEDA_BASE + parsers.KOMEDA_MENU_URL_PATH)
        st["list_requests"] += 1
    except BlockedError as e:
        run.block("list", e)
        return
    except Exception as e:  # noqa: BLE001
        print(f"[warn] komeda 一覧取得失敗: {e}", file=sys.stderr)
        return
    try:
        menu = parsers.parse_komeda_menu(page)
    except (ValueError, json.JSONDecodeError) as e:
        print(f"[warn] komeda 一覧の構造が想定と違う(構造変更の疑い): {e}", file=sys.stderr)
        return
    entries: dict[str, dict] = {}
    all_names = [it["name"] for it in menu["items"]]
    for it in menu["items"]:
        if it["is_hidden"]:
            continue
        entries[it["id"]] = {
            "pid": it["id"], "name": it["name"], "price": it["price_min"], "price_max": it["price_max"],
            "category": menu["categories"].get(it["large_type"]),
            "kind": "季節限定" if it["is_limited_time"] else "おすすめ",
            "official_url": parsers.KOMEDA_PUBLIC_URL, "is_setmenu": it["is_setmenu"],
        }

    # 定番(2026-12-20から): 全メニューのAPI(1日1本の追加)から、期間限定・セット・物販以外の品。
    # 取れなかった回は定番を読めなかった扱い(記録済みの定番は終了判定から外す)
    regulars: list[dict] = []
    try:
        all_menu = parsers.parse_komeda_menu(getter(chain, KOMEDA_BASE + parsers.KOMEDA_ALL_MENU_URL_PATH))
        st["list_requests"] += 1
        for it in parsers.komeda_regulars(all_menu):
            regulars.append({
                "pid": it["id"], "name": it["name"], "price": it["price_min"], "price_max": it["price_max"],
                "category": all_menu["categories"].get(it["large_type"]), "kind": REGULAR_KIND,
                "official_url": parsers.KOMEDA_PUBLIC_URL, "is_setmenu": False, "regular": True,
            })
    except BlockedError as e:
        run.block("list(all)", e)
        return
    except (ValueError, json.JSONDecodeError) as e:
        print(f"[warn] komeda 全メニューの構造が想定と違う(構造変更の疑い。定番は読まない): {e}", file=sys.stderr)
        st["regular_list_error"] = f"構造変更の疑い: {e}"
        regulars = []
    except Exception as e:  # noqa: BLE001
        print(f"[warn] komeda 全メニューの取得失敗(定番は読まない): {e}", file=sys.stderr)
        st["regular_list_error"] = f"取得失敗: {e}"
        regulars = []
    complete, protect = regular_guard(chain, regulars, entries, run)
    add_regulars(chain, entries, regulars, st)

    def notice_loader():
        out = parsers.parse_komeda_notices(getter(chain, KOMEDA_BASE + KOMEDA_NOTICE_PATH))
        st["list_requests"] += 1
        return [{"title": n["title"], "text": n["text"], "date": n["date"], "url": parsers.KOMEDA_NEWS_URL} for n in out]

    press = PressSources(notice_loader)
    recheck_left = {"n": RECHECK_MAX}
    # 定番のカロリーは商品ごとのAPIで後追いする。1回に取る件数は限定とは別枠の上限まで(残りは翌日以降)
    regular_detail_left = {"n": int((CONFIG.get("regular_detail_max_per_run_by_chain") or {}).get(chain, 0))}

    def build(e):
        p = base_product(chain, e["pid"], e["name"], now, today)
        p["category"] = e["category"]
        p["limited_kind"] = e["kind"]
        p["price_note"] = KOMEDA_PRICE_NOTE if e["price"] is not None else None
        set_initial_price(p, e["price"], e["price_max"], today)
        p["official_url"] = e["official_url"]
        p["stores_note"] = "店舗により取り扱いや販売時期が異なります"
        p["nutrition_source"] = {"label": "コメダ珈琲店 メニュー", "url": parsers.KOMEDA_PUBLIC_URL}
        p["allergen_source"] = {"label": "コメダ珈琲店 メニュー", "url": parsers.KOMEDA_PUBLIC_URL}
        p["source_list"] = ["eu.komeda.co.jp" + (parsers.KOMEDA_ALL_MENU_URL_PATH if e.get("regular")
                                                  else parsers.KOMEDA_MENU_URL_PATH)]
        return p

    def refresh(p, e):
        if e.get("category") and p.get("category") != e["category"]:
            p["category"] = e["category"]
        if (not e.get("regular") and p.get("limited_kind_before_regular") is not None
                and not is_regular_record(p) and p.get("limited_kind") != e["kind"]):
            p["limited_kind"] = e["kind"]  # 定番から戻った品は、おすすめの種別(季節限定/おすすめ)に合わせる

    def enrich(p, e, is_new):
        if is_regular_record(p):
            # 定番は発売日の照合をしない。カロリーはまだ取っていない品だけ、別枠の上限まで取る(定期の再確認はしない)
            if p.get("detail_checked_at") or regular_detail_left["n"] <= 0:
                return
            regular_detail_left["n"] -= 1
            komeda_detail(p, e)
            return
        if needs_launch(p) and (is_new or int(p.get("launch_search_runs") or 0) < LAUNCH_SEARCH_RUNS_MAX):
            sources = press.get()
            hit = find_launch(p["name"], sources, launch_ref(p), all_names)
            if hit:
                apply_launch(p, hit, "official_news")
                # お知らせ本文に終了予定の文(「…頃までの販売予定ですが、…なくなり
                # 次第終了となります」)があれば、その文言を planned_end_text に入れる
                src = next((s for s in sources if s.get("title") == hit.get("title")
                            and s.get("date") == hit.get("date")), None)
                if src:
                    end = parsers.komeda_planned_end(src.get("text"))
                    if end:
                        p["planned_end_text"] = end
            else:
                p["launch_search_runs"] = int(p.get("launch_search_runs") or 0) + 1
        if not is_new:
            if not due_for_recheck(p, today) or recheck_left["n"] <= 0:
                return
            recheck_left["n"] -= 1
        komeda_detail(p, e)

    def komeda_detail(p, e):
        text = getter(chain, f"{KOMEDA_BASE}/v1/hp/menu-allergy/{e['pid']}")
        st["detail_requests"] += 1
        try:
            d = parsers.parse_komeda_allergy(text)
        except (ValueError, json.JSONDecodeError) as ex:
            raise ValueError(f"アレルギーAPIの構造が想定と違う: {ex}")
        p["detail_checked_at"] = today
        if d["kcal"] is not None:
            apply_nutrition(p, None, {"label": None, "nutrition": {"kcal": d["kcal"]}}, today)
            p["nutrition_note"] = "公式サイトで公表されているのはカロリー(kcal)のみです"
        apply_allergens(p, {"contains": d["contains"], "partial": []}, today)
        p["allergen_note"] = d["note"]

    run.finish(entries, complete, build, refresh, enrich, present_extra=protect, limited_kind="季節限定")


# ---------------------------------------------------------------------------
# ドトールコーヒーショップ
# ---------------------------------------------------------------------------

DOUTOR_BASE = parsers.DOUTOR_BASE
DOUTOR_ALLERGY_BASE = parsers.DOUTOR_ALLERGY_BASE
DOUTOR_ALLERGY_TOP = "https://allergy.doutor.co.jp/allergy_check/doutor_coffee_shop/"
DOUTOR_NUTRITION_NOTE = "1食当たりの値(公式の表記)。商品や店舗ごとで異なる場合があります"
DOUTOR_PRICE_FROM_NOTE = "「～」の付く価格は最低価格(組み合わせにより異なります)"


def doutor_official_url(card_id: str | None) -> str:
    if card_id:
        return f"{DOUTOR_BASE}/dcs/menu/detail/{card_id}.html"
    return DOUTOR_BASE + parsers.DOUTOR_SEASON_PATH


def doutor_price_pair(prices: list[dict]) -> tuple[int | None, int | None, bool]:
    """(代表価格, 上限, 「～」付きか)。代表は「販売価格」→先頭。上限は他の価格との最大(宅配価格など)。"""
    if not prices:
        return None, None, False
    primary = next((p for p in prices if p["label"] == "販売価格"), prices[0])
    return primary["price"], None, bool(primary.get("from"))


def crawl_doutor(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    chain = "doutor"
    run = Run(chain, pending, stats, today)
    st, today, now = run.st, run.today, run.now
    robots = Robots(getter, chain, st)
    goods_words = CONFIG.get("doutor_goods_words") or ["コーヒー豆", "ドリップ", "パック入"]
    all_ok = True
    try:
        if not robots.allowed(DOUTOR_BASE, parsers.DOUTOR_SEASON_PATH):
            print("[skip] doutor: robots.txtでDisallow", file=sys.stderr)
            return
        season = None
        try:
            season = parsers.parse_doutor_season(getter(chain, DOUTOR_BASE + parsers.DOUTOR_SEASON_PATH), goods_words)
            st["list_requests"] += 1
        except BlockedError:
            raise
        except (ValueError, NotFoundError) as e:
            print(f"[warn] doutor 季節のおすすめ(構造変更の疑い): {e}", file=sys.stderr)
            all_ok = False
        except Exception as e:  # noqa: BLE001
            print(f"[warn] doutor 季節のおすすめ取得失敗: {e}", file=sys.stderr)
            all_ok = False
        cards: dict[str, dict] = {}
        for cat in CONFIG.get("doutor_categories") or parsers.DOUTOR_CATEGORIES:
            path = f"/dcs/menu/list/{cat}.html"
            if not robots.allowed(DOUTOR_BASE, path):
                all_ok = False
                continue
            try:
                got = parsers.parse_doutor_cards(getter(chain, DOUTOR_BASE + path))
                st["list_requests"] += 1
            except BlockedError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[warn] doutor カテゴリ {cat} 取得失敗: {e}", file=sys.stderr)
                all_ok = False
                continue
            if not got:
                print(f"[warn] doutor カテゴリ {cat}: カードが0件(構造変更の疑い)", file=sys.stderr)
                all_ok = False
                continue
            for c in got:
                prev = cards.get(c["id"])
                if prev is None:
                    cards[c["id"]] = {**c, "cats": [cat]}
                else:
                    prev["is_new"] = prev["is_new"] or c["is_new"]
                    prev["cats"].append(cat)
    except BlockedError as e:
        run.block("list", e)
        return
    if season is None and not cards:
        return

    # 季節のおすすめ(season)の各商品を、カテゴリ一覧のカード(詳細URLの14桁ID)と名前で結びつける
    card_keys = {cid: parsers.doutor_name_keys(c["name"]) for cid, c in cards.items()}
    existing_all = load_chain_products(chain)
    name_ids = {parsers.normalize_name(p["name"]): p["product_id"] for p in existing_all
                if p["product_id"].startswith("sx-")}
    entries: dict[str, dict] = {}
    season_regulars: list[dict] = []
    matched_cards: set[str] = set()
    skipped_goods = list((season or {}).get("skipped") or [])
    labels = parsers.DOUTOR_CATEGORY_LABELS
    reg_active = regular_enabled() or bool(on_sale_regulars(chain))
    for it in (season or {}).get("items", []):
        keys = parsers.doutor_name_keys(it["name"])
        card_id = next((cid for cid, ks in card_keys.items() if ks & keys and cid not in matched_cards), None)
        norm = parsers.normalize_name(it["name"])
        if card_id:
            pid = name_ids.get(norm) or card_id  # 以前に名前で作ったIDの記録があれば、そのIDを使い続ける
            matched_cards.add(card_id)
        else:
            pid = name_ids.get(norm) or parsers.stable_id("sx", it["name"])
        price, pmax, from_flag = doutor_price_pair(it["prices"])
        e = {
            "pid": pid, "name": it["name"], "price": price, "price_max": pmax, "from": from_flag,
            "prices": it["prices"], "reservation": it.get("reservation"), "card_id": card_id,
            "kind": "季節のおすすめ", "official_url": doutor_official_url(card_id),
        }
        # 定番(2026-12-27から): 季節のおすすめのページには定番(ミルクレープ等)も並ぶ。公式の登録から日数を過ぎた品は
        # 季節のおすすめに載っていても定番として扱う(価格はこのページの表示を使う)
        if reg_active and card_id and not e.get("reservation") and dfam_card_old(card_id, today):
            cats = list(cards[card_id]["cats"])
            season_regulars.append({**e, "kind": REGULAR_KIND, "regular": True, "cats": cats,
                                    "category": labels.get(cats[0]) if cats else None})
            continue
        entries[pid] = e
    # カテゴリ一覧でNEW印の付いた商品のうち、季節のおすすめに載っていないもの
    for cid, c in cards.items():
        if c["is_new"] and cid not in matched_cards and cid not in entries:
            entries[cid] = {"pid": cid, "name": c["name"], "price": None, "price_max": None, "from": False,
                            "prices": [], "reservation": None, "card_id": cid, "kind": "新商品（NEW）",
                            "official_url": doutor_official_url(cid), "need_price": True}
    present_extra = set(cards) | {pid for pid, e in entries.items()} | {e["pid"] for e in season_regulars}
    st["skipped_goods"] = skipped_goods

    # 定番(2026-12-27から): 季節のおすすめの定番と、カテゴリ一覧のカード(登録から日数を過ぎた品)
    regulars: list[dict] = []
    if reg_active:
        skip = set(CONFIG.get("doutor_regular_skip_categories") or ["morning"])
        regulars = season_regulars + dfam_card_regulars(
            chain, cards, matched_cards | set(entries) | {e["pid"] for e in season_regulars}, labels, skip,
            doutor_official_url, today, st)
    complete_reg, protect = regular_guard(chain, regulars, entries, run)
    add_regulars(chain, entries, regular_order(chain, regulars), st)
    reg_budget = RegularDetailBudget(getter, chain, st)

    allergy_lists: dict[str, list[dict]] = {}
    recheck_left = {"n": RECHECK_MAX}

    def load_allergy_lists() -> bool:
        if allergy_lists:
            return True
        if not robots.allowed(DOUTOR_ALLERGY_BASE, "/allergy_check/"):
            return False
        for cat in parsers.DOUTOR_ALLERGY_CATEGORIES:
            url = DOUTOR_ALLERGY_BASE + parsers.DOUTOR_ALLERGY_LIST_PATH.format(cat=cat)
            lst = parsers.parse_doutor_allergy_list(getter(chain, url))
            st["detail_requests"] += 1
            allergy_lists[cat] = lst
        return True

    def allergy_candidates(name: str) -> list[dict]:
        """名前が一致するアレルギー側の商品(完全一致を優先、無ければ「アイス」「ホット」の接頭辞つきを最大2件)。"""
        keys = parsers.doutor_name_keys(name)
        exact, prefixed = [], []
        for lst in allergy_lists.values():
            for a in lst:
                ak = parsers.doutor_name_keys(a["name"])
                if ak & keys:
                    exact.append(a)
                    continue
                m = re.match(r"^(アイス|ホット)(.+)$", parsers.clean_text(a["name"]))
                if m and parsers.doutor_name_keys(m.group(2)) & keys:
                    prefixed.append({**a, "prefix": m.group(1)})
        return (exact or prefixed)[:2]

    def build(e):
        p = base_product(chain, e["pid"], e["name"], now, today)
        p["limited_kind"] = e["kind"]
        p["official_url"] = e["official_url"]
        p["id_kind"] = "detail" if re.fullmatch(r"\d{14}", e["pid"]) else "name"
        p["stores_note"] = "店舗により取り扱いや価格が異なる場合があります"
        apply_doutor_prices(p, e, True)
        p["nutrition_source"] = {"label": "ドトール アレルギー・栄養成分情報", "url": DOUTOR_ALLERGY_TOP}
        p["allergen_source"] = {"label": "ドトール アレルギー・栄養成分情報", "url": DOUTOR_ALLERGY_TOP}
        p["source_list"] = ["www.doutor.co.jp/dcs/menu/season.html"] + ([f"www.doutor.co.jp/dcs/menu/list/{c}.html" for c in (cards.get(e["card_id"]) or {}).get("cats", [])] if e.get("card_id") else [])
        if e.get("regular"):
            p["category"] = e.get("category")
            if e.get("card_id") and e["pid"] == e["card_id"]:
                p["id_kind"] = "detail"  # 古い形式の短いIDもカードの詳細URLのID
            if e.get("price") is None:  # カードだけの定番は季節のおすすめのページを出典にしない
                p["source_list"] = [f"www.doutor.co.jp/dcs/menu/list/{c}.html" for c in e.get("cats") or []]
        return p

    def apply_doutor_prices(p, e, initial: bool) -> None:
        prices = e["prices"]
        if e["price"] is not None:
            labelled = [{"label": (x["label"] if x["label"] not in (None, "価格") else "店内飲食"), "price": x["price"]}
                        for x in prices]
            p["price_variants"] = labelled if len(labelled) > 1 else None
            p["price_note"] = DOUTOR_PRICE_FROM_NOTE if e["from"] else None
            p["price_from"] = bool(e["from"])
            if initial:
                set_initial_price(p, e["price"], e["price_max"], today)
        if e.get("reservation"):
            p["reservation"] = e["reservation"]
            rec = [pp["value"] for r in e["reservation"] for pp in r["periods"] if "お渡し" in pp["label"]]
            if rec:
                p["planned_end_text"] = "お渡し期間：" + rec[0]

    def refresh(p, e):
        if e.get("card_id") and p.get("id_kind") == "name" and not p.get("detail_id"):
            p["detail_id"] = e["card_id"]
            p["official_url"] = e["official_url"]
        if e["price"] is not None:
            apply_doutor_prices(p, e, False)
        if e.get("regular"):
            if e.get("category") and p.get("category") != e["category"]:
                p["category"] = e["category"]
        elif (p.get("limited_kind_before_regular") is not None and not is_regular_record(p)
              and p.get("limited_kind") != e["kind"]):
            p["limited_kind"] = e["kind"]  # 定番から限定に戻った品は、その回の限定の種別に合わせる

    def regular_enrich(p, e, is_new):
        """定番: 価格は詳細ページ(サイズ別。新規・regular_price_recheck_days ごと)、栄養・アレルゲンは限定と同じ
        アレルギーサイトの名前照合(まだ空の品だけ、7日ごと)。1回の件数は別枠の上限まで。発売日は探さない。"""
        if e.get("price") is not None:
            p["price_checked_at"] = today  # 季節のおすすめのページの価格を見た
        need_price = e.get("price") is None and bool(e.get("card_id")) and regular_price_due(p, today)
        need_nut = (p.get("nutrition") is None or p.get("allergens") is None) and (is_new or due_for_recheck(p, today))
        if not (need_price or need_nut):
            return
        if not reg_budget.take((1 if need_price else 0) + ((0 if allergy_lists else 4) + 2 if need_nut else 0)):
            return
        if need_price:
            d = parsers.parse_doutor_detail_sizes(getter(chain, DOUTOR_BASE + f"/dcs/menu/detail/{e['card_id']}.html"))
            st["detail_requests"] += 1
            if d is None:
                raise ValueError("詳細ページの構造が想定と違う")
            p["price_checked_at"] = today
            if d["prices"]:
                pe = {**e, "price": d["prices"][0]["price"], "price_max": None, "prices": d["prices"], "from": False}
                had = bool(p.get("price_history"))
                apply_doutor_prices(p, pe, not had)
                if had:
                    record_price(p, pe["price"], None, today)
        if need_nut:
            fill_nutrition(p)

    def enrich(p, e, is_new):
        if is_regular_record(p):
            regular_enrich(p, e, is_new)
            return
        if e.get("need_price") and e["price"] is None and p.get("price") is None and (is_new or recheck_left["n"] > 0):
            d = parsers.parse_doutor_detail(getter(chain, DOUTOR_BASE + f"/dcs/menu/detail/{e['card_id']}.html"))
            st["detail_requests"] += 1
            if d and d["price"] is not None:
                e["price"] = d["price"]
                e["prices"] = [{"label": None, "price": d["price"], "from": False}]
                apply_doutor_prices(p, e, True)
        # 栄養・アレルゲン: アレルギー側の一覧に同名の商品があるとき(新規・まだ空・7日ごとの取り直し)
        need = p.get("nutrition") is None or p.get("allergens") is None
        if not (is_new or need and due_for_recheck(p, today)):
            return
        if not is_new and recheck_left["n"] <= 0:
            return
        if not is_new:
            recheck_left["n"] -= 1
        fill_nutrition(p)

    def fill_nutrition(p):
        p["detail_checked_at"] = today
        if not load_allergy_lists():
            return
        cands = allergy_candidates(p["name"])
        variants, allerg = [], None
        for a in cands:
            d = parsers.parse_doutor_allergy_detail(
                getter(chain, f"{DOUTOR_ALLERGY_BASE}/allergy_check/doutor_coffee_shop/item/detail/{a['id']}/"))
            st["detail_requests"] += 1
            if not d:
                continue
            label = a.get("prefix")  # アイス/ホット。完全一致なら栄養表のサイズ名(M(R)サイズ等)
            for v in d["variants"]:
                lab = " ".join(x for x in [label, v["label"]] if x) or None
                variants.append({"label": lab, "nutrition": v["nutrition"]})
            if allerg is None:
                allerg = {"contains": list(d["allergens"]["contains"]), "partial": d["allergens"]["partial"],
                          "unknown": d["allergens"]["unknown"]}
            else:  # 複数の候補は安全側(どれかが含むなら含む)
                for c in d["allergens"]["contains"]:
                    if c not in allerg["contains"]:
                        allerg["contains"].append(c)
        if variants:
            apply_nutrition(p, variants, variants[0], today)
            p["nutrition_note"] = DOUTOR_NUTRITION_NOTE
        if allerg is not None and not allerg["unknown"]:
            allerg.pop("unknown", None)
            apply_allergens(p, allerg, today)
            p["allergen_note"] = "「●」は含む、「△」はのり・しらす・二枚貝の漁法に由来する条件つきの表示(公式の凡例)。工場製造時や店舗調理時に混入する可能性があります"

    run.finish(entries, all_ok and bool(entries) and complete_reg, build, refresh, enrich,
               present_extra=present_extra | protect, limited_kind="季節のおすすめ")



# ---------------------------------------------------------------------------
# サンマルクカフェ
# ---------------------------------------------------------------------------

SAINTMARC_BASE = parsers.SAINTMARC_BASE
SAINTMARC_NEWS_MAX_PAGES = 3
SAINTMARC_ARTICLE_MAX_FETCHES = 10
SAINTMARC_NEWS_WINDOW_DAYS = 150
# 定番として読まないカテゴリ(2026-12-20から)。モーニング・ランチは時間帯の限定のセット、
# seasonal は期間限定の寄せ集め。これらのページは期間限定を拾うために引き続き読む
SAINTMARC_REGULAR_SKIP_CATS = ("lunchmarc-cafe", "morningmarc-cafe", "seasonal")


def crawl_saintmarc(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    """サンマルクカフェ: 全社メニュー(カテゴリ別ページ)で【期間限定】の付いた商品だけを記録する。

    詳細ページが無いチェーンなので一覧だけで完結する。価格は全社メニューの表示で、
    店舗により異なる場合がある(商品ページに注記を出す)。同じ商品が単品とセットで
    別々のメニューIDを持つことがある(パストラミポークのサンド等)ため、同名の項目は
    先に見つけた記録に価格を寄せて1件にまとめる。発売日はお知らせ(商品情報)から
    共通の find_launch で拾い、記事本文の「販売期間」から終了予定も入れる。
    栄養成分の公式一覧はPDFのみで、本サイトはPDFを扱わないため付けない。"""
    chain = "saintmarc"
    run = Run(chain, pending, stats, today)
    st, today, now = run.st, run.today, run.now
    robots = Robots(getter, chain, st)
    cats = CONFIG.get("saintmarc_categories") or parsers.SAINTMARC_CATEGORIES
    labels = parsers.SAINTMARC_CATEGORY_LABELS
    all_ok = True
    found: dict[str, dict] = {}
    found_reg: dict[str, dict] = {}  # 定番(【期間限定】の付かない品。2026-12-20から)
    try:
        if not robots.allowed(SAINTMARC_BASE, "/saintmarccafe/menu/"):
            print("[skip] saintmarc: robots.txtでDisallow", file=sys.stderr)
            return
        for cat in cats:
            path = parsers.SAINTMARC_MENU_PATH.format(cat=cat)
            try:
                items = parsers.parse_saintmarc_category(getter(chain, SAINTMARC_BASE + path))
                st["list_requests"] += 1
            except BlockedError:
                raise
            except ValueError as e:
                print(f"[warn] saintmarc カテゴリ {cat}(構造変更の疑い): {e}", file=sys.stderr)
                all_ok = False
                continue
            except Exception as e:  # noqa: BLE001
                print(f"[warn] saintmarc カテゴリ {cat} 取得失敗: {e}", file=sys.stderr)
                all_ok = False
                continue
            for it in items:
                if not it["limited"]:
                    if cat not in SAINTMARC_REGULAR_SKIP_CATS:
                        pid = it["menu_id"] or parsers.stable_id("sm", it["name"])
                        prev = found_reg.get(pid)
                        if prev is None:
                            found_reg[pid] = {**it, "pid": pid, "cats": [cat]}
                        else:
                            prev["cats"].append(cat)
                    continue
                pid = it["menu_id"] or parsers.stable_id("sm", it["name"])
                prev = found.get(pid)
                if prev is None:
                    found[pid] = {**it, "pid": pid, "cats": [cat]}
                else:
                    prev["cats"].append(cat)
    except BlockedError as e:
        run.block("list", e)
        return

    # 同名で別IDの項目(単品とセット等)は1件に寄せる。価格はラベルと価格の組で重複を除いて足す
    def merge_by_name(found_items: dict[str, dict]) -> dict[str, dict]:
        by_name: dict[str, dict] = {}
        for it in found_items.values():
            key = parsers.normalize_name(it["name"])
            base = by_name.get(key)
            if base is None:
                by_name[key] = it
                continue
            have = {(p["label"], p["price"]) for p in base["prices"]}
            for p in it["prices"]:
                if (p["label"], p["price"]) not in have:
                    base["prices"].append(p)
                    have.add((p["label"], p["price"]))
            base["cats"].extend(c for c in it["cats"] if c not in base["cats"])
        return by_name

    def to_entry(it: dict) -> dict:
        prices = it["prices"]
        return {
            "pid": it["pid"], "name": it["name"],
            "price": prices[0]["price"],
            "price_max": max(p["price"] for p in prices) if len(prices) > 1 else None,
            "prices": prices,
            "category": labels.get(it["cats"][0]),
            "official_url": SAINTMARC_BASE + parsers.SAINTMARC_MENU_PATH.format(cat=it["cats"][0]),
            "cats": it["cats"],
        }

    by_name = merge_by_name(found)
    entries: dict[str, dict] = {}
    all_names = [it["name"] for it in by_name.values()]
    for it in by_name.values():
        entries[it["pid"]] = to_entry(it)
    # 定番(2026-12-20から): 【期間限定】の付かない品。限定と同じ名前の品は限定を優先する
    regulars = [{**to_entry(it), "regular": True} for key, it in merge_by_name(found_reg).items()
                if key not in by_name]
    complete, protect = regular_guard(chain, regulars, entries, run)
    add_regulars(chain, entries, regulars, st)

    def news_loader():
        out = []
        today_d = datetime.date.fromisoformat(today)
        fetched = 0
        for page_no in range(1, SAINTMARC_NEWS_MAX_PAGES + 1):
            url = SAINTMARC_BASE + parsers.SAINTMARC_NEWS_PATH + ("" if page_no == 1 else f"?page={page_no}")
            try:
                cards = parsers.parse_saintmarc_news_list(getter(chain, url))
            except BlockedError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[warn] saintmarc お知らせ一覧{page_no}ページ目の取得に失敗(取得済み分で続行): {e}", file=sys.stderr)
                break
            st["list_requests"] += 1
            if not cards:
                break
            page_oldest = None
            for card in cards:
                try:
                    card_date = datetime.date.fromisoformat(card["date"])
                except ValueError:
                    continue
                page_oldest = card_date
                if card["category"] not in (None, "商品情報"):
                    continue
                if (today_d - card_date).days > SAINTMARC_NEWS_WINDOW_DAYS:
                    continue
                if fetched >= SAINTMARC_ARTICLE_MAX_FETCHES:
                    continue
                try:
                    art = parsers.parse_saintmarc_news_article(getter(chain, card["url"]), card_date)
                except BlockedError:
                    raise
                except Exception as e:  # noqa: BLE001
                    print(f"[warn] saintmarc お知らせ記事の取得に失敗(読み飛ばす): {card['url']}: {e}", file=sys.stderr)
                    continue
                st["detail_requests"] += 1
                fetched += 1
                out.append({"title": art["title"] or card["title"], "text": art["text"],
                            "date": card["date"], "url": card["url"],
                            "planned_end": art["planned_end"]})
            if page_oldest is not None and (today_d - page_oldest).days > SAINTMARC_NEWS_WINDOW_DAYS:
                break
        return out

    press = PressSources(news_loader)

    def build(e):
        p = base_product(chain, e["pid"], e["name"], now, today)
        p["category"] = e["category"]
        p["limited_kind"] = REGULAR_KIND if e.get("regular") else "期間限定"
        set_initial_price(p, e["price"], e["price_max"], today)
        if len(e["prices"]) > 1:
            p["price_variants"] = [{"label": x["label"], "price": x["price"]} for x in e["prices"]]
        p["official_url"] = e["official_url"]
        p["stores_note"] = "店舗により価格が異なる場合があります"
        p["source_list"] = ["www.saint-marc-hd.com" + parsers.SAINTMARC_MENU_PATH.format(cat=c)
                            for c in e["cats"]]
        return p

    def refresh(p, e):
        if e.get("category") and p.get("category") != e["category"]:
            p["category"] = e["category"]
        new_vars = ([{"label": x["label"], "price": x["price"]} for x in e["prices"]]
                    if len(e["prices"]) > 1 else None)
        if p.get("price_variants") != new_vars:
            p["price_variants"] = new_vars

    def enrich(p, e, is_new):
        if is_regular_record(p):
            return  # 定番は発売日の照合をしない(お知らせの取得も増やさない)
        if needs_launch(p) and (is_new or int(p.get("launch_search_runs") or 0) < LAUNCH_SEARCH_RUNS_MAX):
            sources = press.get()
            hit = find_launch(p["name"], sources, launch_ref(p), all_names)
            src = None
            if hit:
                src = next((s for s in sources if s.get("url") == hit.get("url")), None)
                if hit.get("via") == "body" and src is not None:
                    # 括弧の修飾語を落とした短縮名だけの本文一致は、別商品の記事を拾う
                    # (例:「詰め合わせBOX (ゴディバ監修…)」が通常版BOXのキャンペーン記事に
                    # 一致して発売日がずれる)。本文に完全な名前がある場合だけ採用する
                    if parsers.normalize_name(p["name"]) not in parsers.normalize_name(src.get("text")):
                        hit = None
            if hit:
                apply_launch(p, hit, "official_news")
                if src and src.get("planned_end"):
                    p["planned_end_text"] = src["planned_end"]
            else:
                p["launch_search_runs"] = int(p.get("launch_search_runs") or 0) + 1

    run.finish(entries, all_ok and complete, build, refresh, enrich, present_extra=protect, limited_kind="期間限定")


# ---------------------------------------------------------------------------
# 実行
# ---------------------------------------------------------------------------

def collect_problems(stats: dict[str, dict]) -> dict[str, list[str]]:
    """この実行で問題があったチェーンを種別ごとに集める(通知用)。

    list_failed は「一覧の取得・解析が完全には成功しなかった」チェーン。取得失敗・商品0件(構造変更の疑い)・
    急減・robots.txtで弾いた一覧など、list_ok が False で終わった経路すべてを含む。
    ただし、ブロック(blocked)・例外(errors)・歯止め(suspected_restructure。既存の「保留」通知がある)は
    重複させないため除く。詳細ページ単発の失敗(stats["failed"])は一時的なことが多く翌日に自動で再試行されるので、
    問題には数えない。"""
    return {
        "blocked": [c for c, s in stats.items() if s.get("blocked")],
        "list_failed": [c for c, s in stats.items()
                        if not s.get("list_ok") and not s.get("blocked") and not s.get("error")
                        and not s.get("suspected_restructure")],
        "errors": [c for c, s in stats.items() if s.get("error")],
        # 定番(2026-12-28から): 定番の一覧が取れなかった・1件も読めなかった回。限定の記録・終了判定は続くので
        # list_ok は落ちず、以前は通知に出なかった(記録済みの定番は終了判定から外して守られる)
        "regular_failed": [c for c, s in stats.items()
                           if (s.get("regular_list_error") or s.get("regular_unread"))
                           and not s.get("blocked") and not s.get("error")],
        # 記録済みの定番があるカテゴリが丸ごと読めない(公式がカテゴリを無くしたか、読み取りの崩れ)
        "regular_gone": [c for c, s in stats.items()
                         if s.get("regular_gone") and not s.get("blocked") and not s.get("error")],
    }


def update_health(pending: dict, stats: dict[str, dict], today: str) -> dict[str, int]:
    """チェーンごとの「連続で問題が出ている日数」を pending["_health"] に持ち、今回問題があった
    チェーンの日数を返す。日付で数えるので同じ日の再実行では増えず、1日でも空けば数え直す。
    今回巡回しなかったチェーン(チェーン指定の実行)は触らない。歯止めの保留は別に consecutive_days を持つ。"""
    health = pending.setdefault("_health", {})
    bad = {c for names in collect_problems(stats).values() for c in names}
    yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
    streaks: dict[str, int] = {}
    for chain in stats:
        if chain not in bad:
            health.pop(chain, None)
            continue
        prev = health.get(chain) or {}
        n = int(prev.get("days", 0))
        if prev.get("last_date") != today:
            n = n + 1 if prev.get("last_date") == yesterday else 1
        health[chain] = {"days": n, "last_date": today}
        streaks[chain] = n
    if not health:
        pending.pop("_health", None)
    return streaks


def save_run_summary(stats: dict[str, dict], streaks: dict[str, int] | None = None) -> None:
    """この実行で新規に記録した商品数・終了を観測した商品数・問題があったチェーンを書き出す。
    notify.py が読む。

    日付(UTC/JSTのずれ)で数えると朝の実行で通知が出ない・手動実行で二重に通知が出る
    不具合が姉妹サイト(コンビニポチ)で起きたため、実行ごとに上書きする一時ファイル
    (gitには入れない)にする。

    形式: {"new": {...}, "ended": {...}, "suspected": {...},
           "blocked": [チェーン], "list_failed": [チェーン], "errors": [チェーン],
           "streaks": {チェーン: 連続日数}, "detail_failed": {チェーン: 詳細取得失敗件数},
           "regular_failed": [チェーン], "regular_gone": [チェーン], "regular_gone_detail": {チェーン: {...}}}
    """
    out = {
        "new": {chain: s.get("new_products", 0) for chain, s in stats.items()},
        "ended": {chain: s.get("ended", 0) for chain, s in stats.items()},
        "suspected": {chain: s["suspected_restructure"] for chain, s in stats.items()
                      if s.get("suspected_restructure")},
    }
    problems = collect_problems(stats)
    out.update(problems)
    out["streaks"] = streaks or {}
    listed = set(problems["list_failed"]) | set(problems["blocked"]) | set(problems["errors"])
    out["detail_failed"] = {c: s["failed"] for c, s in stats.items() if s.get("failed") and c not in listed}
    # 定番のカテゴリが読めないチェーンの詳細(notify.py が「要判断」の警告に使う)
    out["regular_gone_detail"] = {c: s["regular_gone"] for c, s in stats.items() if s.get("regular_gone")}
    write_text_atomic(RUN_SUMMARY, json.dumps(out, ensure_ascii=False))


# ---------------------------------------------------------------------------
# エクセルシオール カフェ
# ---------------------------------------------------------------------------

EXCELSIOR_BASE = parsers.EXCELSIOR_BASE
EXCELSIOR_ALLERGY_BASE = parsers.EXCELSIOR_ALLERGY_BASE
EXCELSIOR_ALLERGY_TOP = "https://allergy.doutor.co.jp/allergy_check/excelsior_caffe/"
EXCELSIOR_NUTRITION_NOTE = "1食当たりの値(公式の表記)。商品や店舗ごとで異なる場合があります"
EXCELSIOR_PRICE_FROM_NOTE = "「～」の付く価格は最低価格(組み合わせにより異なります)"


def excelsior_official_url(card_id: str | None) -> str:
    if card_id:
        return f"{EXCELSIOR_BASE}/exc/menu/detail/{card_id}.html"
    return EXCELSIOR_BASE + parsers.EXCELSIOR_SEASON_PATH


def crawl_excelsior(getter, pending: dict, stats: dict, today: str | None = None) -> None:
    """エクセルシオール カフェ: ドトールと同じ仕組み(季節のおすすめ＋カテゴリ一覧の
    カード照合＋アレルギーサイトの栄養・アレルゲン)。サイトは doutor.co.jp の /exc/ 配下。
    発売日の一次情報は公式サイトに無い(ドトールの発表は PR TIMES のみ)ため、
    ドトールと同じく launch_date は付けない。"""
    chain = "excelsior"
    run = Run(chain, pending, stats, today)
    st, today, now = run.st, run.today, run.now
    robots = Robots(getter, chain, st)
    goods_words = CONFIG.get("excelsior_goods_words") or ["コーヒー豆", "ドリップ", "パック入"]
    all_ok = True
    try:
        if not robots.allowed(EXCELSIOR_BASE, parsers.EXCELSIOR_SEASON_PATH):
            print("[skip] excelsior: robots.txtでDisallow", file=sys.stderr)
            return
        season = None
        try:
            season = parsers.parse_excelsior_season(getter(chain, EXCELSIOR_BASE + parsers.EXCELSIOR_SEASON_PATH), goods_words)
            st["list_requests"] += 1
        except BlockedError:
            raise
        except (ValueError, NotFoundError) as e:
            print(f"[warn] excelsior 季節のおすすめ(構造変更の疑い): {e}", file=sys.stderr)
            all_ok = False
        except Exception as e:  # noqa: BLE001
            print(f"[warn] excelsior 季節のおすすめ取得失敗: {e}", file=sys.stderr)
            all_ok = False
        cards: dict[str, dict] = {}
        for cat in CONFIG.get("excelsior_categories") or parsers.EXCELSIOR_CATEGORIES:
            path = f"/exc/menu/list/{cat}.html"
            if not robots.allowed(EXCELSIOR_BASE, path):
                all_ok = False
                continue
            try:
                got = parsers.parse_excelsior_cards(getter(chain, EXCELSIOR_BASE + path))
                st["list_requests"] += 1
            except BlockedError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[warn] excelsior カテゴリ {cat} 取得失敗: {e}", file=sys.stderr)
                all_ok = False
                continue
            if not got:
                print(f"[warn] excelsior カテゴリ {cat}: カードが0件(構造変更の疑い)", file=sys.stderr)
                all_ok = False
                continue
            for c in got:
                prev = cards.get(c["id"])
                if prev is None:
                    cards[c["id"]] = {**c, "cats": [cat]}
                else:
                    prev["is_new"] = prev["is_new"] or c["is_new"]
                    prev["cats"].append(cat)
    except BlockedError as e:
        run.block("list", e)
        return
    if season is None and not cards:
        return

    card_keys = {cid: parsers.excelsior_name_keys(c["name"]) for cid, c in cards.items()}
    existing_all = load_chain_products(chain)
    name_ids = {parsers.normalize_name(p["name"]): p["product_id"] for p in existing_all
                if p["product_id"].startswith("ex-")}
    entries: dict[str, dict] = {}
    season_regulars: list[dict] = []
    matched_cards: set[str] = set()
    skipped_goods = list((season or {}).get("skipped") or [])
    labels = parsers.EXCELSIOR_CATEGORY_LABELS
    reg_active = regular_enabled() or bool(on_sale_regulars(chain))
    for it in (season or {}).get("items", []):
        keys = parsers.excelsior_name_keys(it["name"])
        card_id = next((cid for cid, ks in card_keys.items() if ks & keys and cid not in matched_cards), None)
        norm = parsers.normalize_name(it["name"])
        if card_id:
            pid = name_ids.get(norm) or card_id
            matched_cards.add(card_id)
        else:
            pid = name_ids.get(norm) or parsers.stable_id("ex", it["name"])
        price, pmax, from_flag = doutor_price_pair(it["prices"])
        e = {
            "pid": pid, "name": it["name"], "price": price, "price_max": pmax, "from": from_flag,
            "prices": it["prices"], "card_id": card_id,
            "kind": "季節のおすすめ", "official_url": excelsior_official_url(card_id),
        }
        # 定番(2026-12-27から): 公式の登録から日数を過ぎた品は、季節のおすすめに載っていても定番(ドトールと同じ)
        if reg_active and card_id and dfam_card_old(card_id, today):
            cats = list(cards[card_id]["cats"])
            season_regulars.append({**e, "kind": REGULAR_KIND, "regular": True, "cats": cats,
                                    "category": labels.get(cats[0]) if cats else None})
            continue
        entries[pid] = e
    for cid, c in cards.items():
        if c["is_new"] and cid not in matched_cards and cid not in entries:
            entries[cid] = {"pid": cid, "name": c["name"], "price": None, "price_max": None, "from": False,
                            "prices": [], "card_id": cid, "kind": "新商品（NEW）",
                            "official_url": excelsior_official_url(cid), "need_price": True}
    present_extra = set(cards) | {pid for pid, e in entries.items()} | {e["pid"] for e in season_regulars}
    st["skipped_goods"] = skipped_goods

    regulars: list[dict] = []
    if reg_active:
        skip = set(CONFIG.get("excelsior_regular_skip_categories") or ["morning"])
        regulars = season_regulars + dfam_card_regulars(
            chain, cards, matched_cards | set(entries) | {e["pid"] for e in season_regulars}, labels, skip,
            excelsior_official_url, today, st)
    complete_reg, protect = regular_guard(chain, regulars, entries, run)
    add_regulars(chain, entries, regular_order(chain, regulars), st)
    reg_budget = RegularDetailBudget(getter, chain, st)

    allergy_lists: dict[str, list[dict]] = {}
    recheck_left = {"n": RECHECK_MAX}

    def load_allergy_lists() -> bool:
        if allergy_lists:
            return True
        if not robots.allowed(EXCELSIOR_ALLERGY_BASE, "/allergy_check/"):
            return False
        for cat in parsers.EXCELSIOR_ALLERGY_CATEGORIES:
            url = EXCELSIOR_ALLERGY_BASE + parsers.EXCELSIOR_ALLERGY_LIST_PATH.format(cat=cat)
            lst = parsers.parse_excelsior_allergy_list(getter(chain, url))
            st["detail_requests"] += 1
            allergy_lists[cat] = lst
        return True

    def allergy_candidates(name: str) -> list[dict]:
        keys = parsers.excelsior_name_keys(name)
        exact, prefixed = [], []
        for lst in allergy_lists.values():
            for a in lst:
                ak = parsers.excelsior_name_keys(a["name"])
                if ak & keys:
                    exact.append(a)
                    continue
                m = re.match(r"^(アイス|ホット)(.+)$", parsers.clean_text(a["name"]))
                if m and parsers.excelsior_name_keys(m.group(2)) & keys:
                    prefixed.append({**a, "prefix": m.group(1)})
        return (exact or prefixed)[:2]

    def build(e):
        p = base_product(chain, e["pid"], e["name"], now, today)
        p["limited_kind"] = e["kind"]
        p["official_url"] = e["official_url"]
        p["id_kind"] = "detail" if re.fullmatch(r"\d{14}", e["pid"]) else "name"
        p["stores_note"] = "店舗により取り扱いや価格が異なる場合があります"
        apply_excelsior_prices(p, e, True)
        p["nutrition_source"] = {"label": "エクセルシオール カフェ アレルギー・栄養成分情報", "url": EXCELSIOR_ALLERGY_TOP}
        p["allergen_source"] = {"label": "エクセルシオール カフェ アレルギー・栄養成分情報", "url": EXCELSIOR_ALLERGY_TOP}
        p["source_list"] = ["www.doutor.co.jp/exc/menu/recommend.html"] + ([f"www.doutor.co.jp/exc/menu/list/{c}.html" for c in (cards.get(e["card_id"]) or {}).get("cats", [])] if e.get("card_id") else [])
        if e.get("regular"):
            p["category"] = e.get("category")
            if e.get("card_id") and e["pid"] == e["card_id"]:
                p["id_kind"] = "detail"
            if e.get("price") is None:
                p["source_list"] = [f"www.doutor.co.jp/exc/menu/list/{c}.html" for c in e.get("cats") or []]
        return p

    def apply_excelsior_prices(p, e, initial: bool) -> None:
        prices = e["prices"]
        if e["price"] is not None:
            labelled = [{"label": (x["label"] if x["label"] not in (None, "価格") else "店内飲食"), "price": x["price"]}
                        for x in prices]
            p["price_variants"] = labelled if len(labelled) > 1 else None
            p["price_note"] = EXCELSIOR_PRICE_FROM_NOTE if e["from"] else None
            p["price_from"] = bool(e["from"])
            if initial:
                set_initial_price(p, e["price"], e["price_max"], today)

    def refresh(p, e):
        if e.get("card_id") and p.get("id_kind") == "name" and not p.get("detail_id"):
            p["detail_id"] = e["card_id"]
            p["official_url"] = e["official_url"]
        if e["price"] is not None:
            apply_excelsior_prices(p, e, False)
        if e.get("regular"):
            if e.get("category") and p.get("category") != e["category"]:
                p["category"] = e["category"]
        elif (p.get("limited_kind_before_regular") is not None and not is_regular_record(p)
              and p.get("limited_kind") != e["kind"]):
            p["limited_kind"] = e["kind"]

    def regular_enrich(p, e, is_new):
        """定番: ドトールと同じ(価格は詳細ページ、栄養・アレルゲンはアレルギーサイト。別枠の上限まで)。"""
        if e.get("price") is not None:
            p["price_checked_at"] = today
        need_price = e.get("price") is None and bool(e.get("card_id")) and regular_price_due(p, today)
        need_nut = (p.get("nutrition") is None or p.get("allergens") is None) and (is_new or due_for_recheck(p, today))
        if not (need_price or need_nut):
            return
        if not reg_budget.take((1 if need_price else 0) + ((0 if allergy_lists else 4) + 2 if need_nut else 0)):
            return
        if need_price:
            d = parsers.parse_excelsior_detail(getter(chain, EXCELSIOR_BASE + f"/exc/menu/detail/{e['card_id']}.html"))
            st["detail_requests"] += 1
            if d is None:
                raise ValueError("詳細ページの構造が想定と違う")
            p["price_checked_at"] = today
            if d["prices"]:
                pe = {**e, "price": d["prices"][0]["price"], "price_max": None, "prices": d["prices"], "from": False}
                had = bool(p.get("price_history"))
                apply_excelsior_prices(p, pe, not had)
                if had:
                    record_price(p, pe["price"], None, today)
        if need_nut:
            fill_nutrition(p)

    def enrich(p, e, is_new):
        if is_regular_record(p):
            regular_enrich(p, e, is_new)
            return
        if e.get("need_price") and e["price"] is None and p.get("price") is None and (is_new or recheck_left["n"] > 0):
            d = parsers.parse_excelsior_detail(getter(chain, EXCELSIOR_BASE + f"/exc/menu/detail/{e['card_id']}.html"))
            st["detail_requests"] += 1
            if d and d["price"] is not None:
                e["price"] = d["price"]
                e["prices"] = d["prices"]
                apply_excelsior_prices(p, e, True)
        need = p.get("nutrition") is None or p.get("allergens") is None
        if not (is_new or need and due_for_recheck(p, today)):
            return
        if not is_new and recheck_left["n"] <= 0:
            return
        if not is_new:
            recheck_left["n"] -= 1
        fill_nutrition(p)

    def fill_nutrition(p):
        p["detail_checked_at"] = today
        if not load_allergy_lists():
            return
        cands = allergy_candidates(p["name"])
        variants, allerg = [], None
        for a in cands:
            d = parsers.parse_doutor_allergy_detail(
                getter(chain, f"{EXCELSIOR_ALLERGY_BASE}/allergy_check/excelsior_caffe/item/detail/{a['id']}/"))
            st["detail_requests"] += 1
            if not d:
                continue
            label = a.get("prefix")
            for v in d["variants"]:
                lab = " ".join(x for x in [label, v["label"]] if x) or None
                variants.append({"label": lab, "nutrition": v["nutrition"]})
            if allerg is None:
                allerg = {"contains": list(d["allergens"]["contains"]), "partial": d["allergens"]["partial"],
                          "unknown": d["allergens"]["unknown"]}
            else:
                for c in d["allergens"]["contains"]:
                    if c not in allerg["contains"]:
                        allerg["contains"].append(c)
        if variants:
            apply_nutrition(p, variants, variants[0], today)
            p["nutrition_note"] = EXCELSIOR_NUTRITION_NOTE
        if allerg is not None and not allerg["unknown"]:
            allerg.pop("unknown", None)
            apply_allergens(p, allerg, today)
            p["allergen_note"] = "「●」は含む、「△」はのり・しらす・二枚貝の漁法に由来する条件つきの表示(公式の凡例)。工場製造時や店舗調理時に混入する可能性があります"

    run.finish(entries, all_ok and bool(entries) and complete_reg, build, refresh, enrich,
               present_extra=present_extra | protect, limited_kind="季節のおすすめ")


CRAWLERS = {"starbucks": crawl_starbucks, "tullys": crawl_tullys, "komeda": crawl_komeda, "doutor": crawl_doutor, "saintmarc": crawl_saintmarc, "excelsior": crawl_excelsior}


def main(argv: list[str] | None = None) -> int:
    # 引数でチェーンを指定すると、そのチェーンだけ巡回する(例: crawl.py komeda)。
    # 引数なしは全チェーン(Actionsの定期実行)
    argv = sys.argv[1:] if argv is None else argv
    unknown = [a for a in argv if a not in CRAWLERS]
    if unknown:
        print(f"不明なチェーン: {unknown} (指定できるのは {list(CRAWLERS)})", file=sys.stderr)
        return 2
    targets = [CRAWLERS[a] for a in argv] if argv else list(CRAWLERS.values())
    pending = load_json(PENDING_PATH, {})
    stats: dict[str, dict] = {}
    getter = Getter()
    started = time.monotonic()
    names = {v: k for k, v in CRAWLERS.items()}

    for fn in targets:
        try:
            fn(getter, pending, stats)
        except Exception as e:  # noqa: BLE001
            print(f"[error] {fn.__name__} で例外: {e}", file=sys.stderr)
            err_chain = names.get(fn)
            if err_chain:
                stats.setdefault(err_chain, new_stats())["error"] = f"{type(e).__name__}: {e}"

    streaks = update_health(pending, stats, today_jst())
    save_json(PENDING_PATH, pending, sort_keys=True)
    save_run_summary(stats, streaks)

    print("=== クロール結果 ===")
    for chain, s in stats.items():
        print(
            f"{chain}: 一覧等{s.get('list_requests', 0)}件 / 詳細{s.get('detail_requests', 0)}件 "
            f"(リクエスト計{getter.counts.get(chain, 0)}) / 記録対象として一覧に居た{s.get('limited_seen', 0)}件 "
            f"/ 新規{s.get('new_products', 0)}件 / 定番 一覧{s.get('regular_seen', 0)}件・新規{s.get('regular_created', 0)}件"
            f"・翌日以降{s.get('regular_deferred', 0)}件 / 終了観測{s.get('ended', 0)}件 / 失敗{s.get('failed', 0)}件 "
            f"/ 一覧取得={'全部成功' if s.get('list_ok') else '一部失敗'} "
            f"/ ブロック={'あり' if s.get('blocked') else 'なし'}"
            + (f" / 例外={s['error']}" if s.get("error") else "")
        )
    print(f"所要時間: {time.monotonic() - started:.0f}秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
