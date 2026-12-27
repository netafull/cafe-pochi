#!/usr/bin/env python3
"""data/products/*/*.json から docs/ 一式を生成する静的サイトジェネレータ。

コンビニポチ・ファストフードポチの骨格を踏襲した、カフェポチ(cafe.netaful.jp)のジェネレータ。
「いつからいつまで載っていたか」が軸なので、販売状況(販売中/終了)と、
終了した季節限定メニューの開始月別アーカイブで構成する。

4社(スターバックス・タリーズ・コメダ・ドトール)とも規約が複製・転載・引用を禁じているため、
表示するのは事実(商品名・価格・日付・栄養成分)と公式ページへのリンクだけ。
アレルゲンは収集しても値を表示せず、公式サイトへの案内だけを出す(全ポチ共通の方針)。
説明文・画像は載せない(保存もしていない)。
"""

from __future__ import annotations

import datetime
import html
import json
import re
import shutil
import unicodedata
from pathlib import Path

import access_ranking
from icon_guess import guess_icon
from jsonio import load_json

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

# ポチシリーズ全体の一覧ページ(ポチフル)へのリンク。関連サイトの直後に1行で出す
SERIES_INDEX_HTML = (
    '<nav class="sites"><span class="lbl">ポチシリーズ一覧：</span>\n'
    '<a href="https://pochi.netaful.jp/">ポチフル</a>\n</nav>'
)
DATA = ROOT / "data"
PRODUCTS = DATA / "products"
DOCS = ROOT / "docs"
JST = datetime.timezone(datetime.timedelta(hours=9))

CHAINS = CONFIG["chains"]
CHAIN_NAME = {c["slug"]: c["name"] for c in CHAINS}
CHAIN_OFFICIAL = CONFIG.get("chain_official") or {}
# 出典の表記(出典：○○公式サイト)
CHAIN_SOURCE = {slug: v.get("source") or CHAIN_NAME.get(slug, slug) + "公式サイト" for slug, v in CHAIN_OFFICIAL.items()}
# 全チェーン名の並び(ページの説明文用): 「スターバックス・タリーズ・コメダ珈琲店・ドトールコーヒーショップ」
CHAIN_LIST_TEXT = "・".join(c["name"] for c in CHAINS)
# 「終了日」の注意書き。公式発表の最終販売日ではなく、一覧から消えたことの観測日
ENDED_NOTE = "公式サイトの一覧から消えたことを確認した日"

REVIEWS_PATH = DATA / "netaful_reviews.json"


def load_reviews() -> dict:
    try:
        return json.loads(REVIEWS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"articles": {}, "matches": {}}


REVIEWS = load_reviews()
ARTICLES_BY_ID: dict[int, dict] = {}
_chain = _arts = None  # 記事キャッシュが空のとき del で NameError にならないように
for _chain, _arts in REVIEWS.get("articles", {}).items():
    for _a in _arts:
        _a = dict(_a)
        _a["chain"] = _chain
        ARTICLES_BY_ID[_a["id"]] = _a
del _chain, _arts


def item_reviews(item: dict) -> list[dict]:
    """商品にひも付いたネタフルのレビュー記事(新しい順)。"""
    key = f"{item['chain']}-{item['product_id']}"
    ids = REVIEWS.get("matches", {}).get(key, [])
    arts = [ARTICLES_BY_ID[i] for i in ids if i in ARTICLES_BY_ID]
    return sorted(arts, key=lambda a: a.get("date") or "", reverse=True)


def latest_reviews(chain: str | None, limit: int) -> list[dict]:
    arts = list(ARTICLES_BY_ID.values())
    if chain:
        arts = [a for a in arts if a["chain"] == chain]
    return sorted(arts, key=lambda a: a.get("date") or "", reverse=True)[:limit]


def render_review_card(a: dict) -> str:
    thumb = a.get("thumb") or {}
    img_html = ""
    if thumb.get("url"):
        w, h = thumb.get("width"), thumb.get("height")
        wh_attr = f' width="{int(w)}" height="{int(h)}"' if w and h else ""
        img_html = (
            f'<img src="{esc(thumb["url"])}" alt="{esc(a.get("title") or "")}" '
            f'loading="lazy"{wh_attr}>'
        )
    return f"""<a class="review-card" href="{esc(a.get('link') or '')}" target="_blank" rel="noopener">
{img_html}
<div class="rc-body">
<div class="rc-t">{esc(a.get('title') or '')}</div>
<div class="rc-date">{esc((a.get('date') or '')[:10])}</div>
</div>
</a>"""


def render_review_cards(title: str, articles: list[dict]) -> str:
    """ネタフルのレビュー記事を画像付きカードのグリッドで表示する。"""
    if not articles:
        return ""
    cards = "\n".join(render_review_card(a) for a in articles)
    return f"""<h2>{esc(title)}</h2>
<div class="review-grid">
{cards}
</div>"""


def nfkc(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "")


RELATED_KEYWORDS: list[dict] = CONFIG.get("related_keywords") or []


def match_keyword_for_name(name: str, keywords: list[dict] | None = None) -> dict | None:
    """商品名にマッチする関連キーワードのうち、一致した語が最も長い(具体的な)
    ものを返す。excludeに指定された語を含む場合、その語による一致は無視する。
    複数のキーワードが同じ長さで一致した場合はkeywordsに書かれた順を優先する。"""
    keywords = RELATED_KEYWORDS if keywords is None else keywords
    name_n = nfkc(name)
    best_kw = None
    best_len = -1
    for kw in keywords:
        excludes = kw.get("exclude") or []
        for w in kw.get("words") or []:
            if w not in name_n:
                continue
            if any(ex in name_n for ex in excludes):
                continue
            if len(w) > best_len:
                best_len = len(w)
                best_kw = kw
            break  # このキーワード内では最初にマッチした語で十分(長さはword単位)
    return best_kw


def articles_for_keyword(keyword: dict, articles: list[dict]) -> list[dict]:
    """記事タイトルにキーワードのいずれかの語を含む記事(除外語を含むものは除く)。"""
    words = keyword.get("words") or []
    excludes = keyword.get("exclude") or []
    result = []
    for a in articles:
        title_n = nfkc(a.get("title"))
        if any(ex in title_n for ex in excludes):
            continue
        if any(w in title_n for w in words):
            result.append(a)
    return result


def select_related_articles(
    item: dict, articles_by_id: dict[int, dict], keywords: list[dict] | None = None,
    limit: int = 4,
) -> tuple[str, list[dict]] | None:
    """商品名から関連キーワードを判定し、そのキーワードに該当する記事(直接ひも
    付いたレビュー記事を除く)を、同じチェーン優先・新しい順に最大limit件返す。
    該当キーワードが無い、または記事が1件も無ければNoneを返す。"""
    kw = match_keyword_for_name(item.get("name", ""), keywords)
    if not kw:
        return None
    candidates = articles_for_keyword(kw, list(articles_by_id.values()))
    linked_ids = {a["id"] for a in item_reviews(item)}
    candidates = [a for a in candidates if a["id"] not in linked_ids]
    if not candidates:
        return None
    # 日付の新しい順に並べた後、同じチェーンのものを優先する安定ソート
    candidates.sort(key=lambda a: a.get("date") or "", reverse=True)
    candidates.sort(key=lambda a: a.get("chain") != item.get("chain"))
    return kw["label"], candidates[:limit]


def esc(s) -> str:
    return html.escape(s or "", quote=True)


def safe_http_url(url) -> str:
    """外部URLを href に入れてよいか検証する。http(s):// で始まる文字列だけ返し、それ以外（javascript: / data: / 相対 / 空）は空文字。"""
    if not isinstance(url, str):
        return ""
    u = url.strip()
    return u if re.match(r"https?://", u, re.I) and not re.search(r"[\x00-\x20]", u) else ""


def has_asset(name: str) -> bool:
    return (DOCS / "assets" / name).is_file()


def is_regular(item: dict) -> bool:
    """定番メニューとして記録した商品か(2026-12-20から。サンマルクカフェ・コメダ珈琲店、2026-12-27からスターバックス・ドトール・エクセルシオール・タリーズ)。"""
    return item.get("limited_kind") == "定番"


def load_all_products() -> list[dict]:
    """記録済みの商品を全部読む(定番も含む)。表示先の振り分けは main で行う
    (定番はトップ・アーカイブには混ぜず、チェーン別ページの「定番メニュー」の節・
    商品ページ・検索・サイトマップにだけ出す。ファミレスポチ・ファストフードポチと同じ方針)。"""
    items = []
    for chain in CHAIN_NAME:
        d = PRODUCTS / chain
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.json")):
            # 壊れた商品JSONは黙って飛ばさず止める(飛ばすとページが掃除で消え、sitemapからも消えるため)
            items.append(load_json(f, None))
    return items


def season_observed_start(item: dict) -> str:
    """発売日が分からないときの「記録上の開始日」。再登場した商品は、再登場を確認した日(今季の起点)。"""
    rel = item.get("relaunches") or []
    if rel and rel[-1].get("reappeared_at"):
        return rel[-1]["reappeared_at"]
    return (item.get("first_seen_at") or "")[:10]


def listed_date(item: dict) -> str | None:
    """タリーズの「公式サイト掲載日」(一覧の data-new)。再登場した商品では昨季の値なので使わない。"""
    if item.get("relaunches"):
        return None
    return item.get("listed_at") or None


def effective_date(item: dict) -> str | None:
    """販売開始日。取れなかった商品は公式サイトの掲載日、無ければ初回に見つけた日で代替する。"""
    return item.get("launch_date") or listed_date(item) or season_observed_start(item) or None


def is_ended(item: dict) -> bool:
    return item.get("status") == "ended"


# 注意: item_url はサイトルートからの相対パス(先頭に / が無い)。**カードのhrefに使うときは先頭に "/" を付ける**。
# 付け忘れると、/chains/xxx/ や /weeks/xxx/ のような階層のあるページで /chains/xxx/items/… を指して404になる
# (2026-10-15に、ファストフードポチのチェーンページとコンビニポチのチェーン・週別ページで発覚)。
def item_url(item: dict) -> str:
    return f"items/{item['chain']}-{item['product_id']}.html"


def fmt_price(item: dict) -> str:
    """「690円（税込）」「530〜590円（税込）」「570円〜（税込）」。価格が無ければ空。"""
    p = item.get("price")
    if p is None:
        return ""
    v = int(p) if float(p) == int(p) else p
    pm = item.get("price_max")
    if pm is not None and pm != p:
        return f"{v:,}〜{int(pm) if float(pm) == int(pm) else pm:,}円（税込）"
    if item.get("price_from"):
        return f"{v:,}円〜（税込）"
    return f"{v:,}円（税込）"


def period_text(item: dict, detailed: bool = False) -> str:
    """「いつからいつまで載っていたか」。発売日が分からないときは公式サイトの掲載日、無ければ記録開始日。"""
    start = item.get("launch_date")
    listed = listed_date(item)
    first = season_observed_start(item)
    if is_regular(item):
        # 定番は記録開始日で出す。季節限定から切り替わった商品は開始日が残っているが、
        # それを発売日のように出さない(値は消さずに残す)
        head = f"{first}（記録開始日）"
    elif start:
        head = start
    elif listed:
        head = f"{listed}（公式サイト掲載日）"
    else:
        head = f"{first}（記録開始日）"
    if is_ended(item):
        s = f"{head}〜{item.get('ended_observed_at') or ''}"
        if detailed:
            s += f"（終了日は{ENDED_NOTE}）"
        return s
    s = f"{head}〜 販売中"
    if detailed and item.get("planned_end_text"):
        s += f"（終了予定：{item['planned_end_text']}）"
    return s


# カテゴリ名 -> アイコン(docs/assets/icons/cat/<slug>.svg)。(チェーン, カテゴリ)ではなくカテゴリ名だけで引く
# (このサイトの4社はカテゴリ名の意味が揃っている)。「フード」「スナック」は中身がパン・軽食・菓子と混在するため
# ここには入れず、商品名からの推定(icon_guess.py)を先に試し、当たらなければ bread にする。
CATEGORY_ICONS = {"ビバレッジ": "drink", "ドリンク": "drink", "デザート": "sweets"}
FOOD_CATEGORIES = ("フード", "スナック")
FOOD_FALLBACK_ICON = "bread"
# 推定してよいアイコン。カフェのメニューに出ない種類(お好み焼き→soup など)に誤って当たるのを避ける
GUESS_ALLOWED = {"sweets", "bread", "sandwich", "snack", "sozai", "ice", "drink", "burger", "pasta", "salad"}
ICON_LABELS = {
    "onigiri": "おにぎり", "bento": "弁当・ごはん", "donburi": "丼・定食", "curry": "カレー", "sushi": "寿司",
    "sandwich": "サンドイッチ", "burger": "ハンバーガー", "bread": "パン", "noodles": "麺", "pasta": "パスタ",
    "cupnoodle": "カップ麺", "sozai": "惣菜・揚げ物", "salad": "サラダ", "soup": "スープ・グラタン",
    "chukaman": "中華まん", "sweets": "スイーツ", "ice": "アイス", "snack": "お菓子", "drink": "ドリンク",
    "alcohol": "お酒", "other": "その他",
}


def category_icon(item: dict) -> tuple[str, str]:
    """商品のアイコン (slug, 代替テキスト)。決まらなければ「その他」(other.svg。2026-12-17 オーナー決定で新発売ポチと揃えた)。
    推定した slug はアイコンと代替テキストにだけ使い、カテゴリ名としては表示しない。"""
    cat = item.get("category")
    slug = CATEGORY_ICONS.get(cat) if cat else None
    if not slug:
        guessed = guess_icon(item.get("name"), "cafe")
        if guessed == "soup" and "バーガー" in (item.get("name") or ""):
            guessed = "burger"  # 「お好み焼バーガー」がお好み焼き(soup)に当たるのを直す
        if guessed in GUESS_ALLOWED:
            slug = guessed
        elif cat in FOOD_CATEGORIES:
            slug = FOOD_FALLBACK_ICON
    if slug and slug in ICON_LABELS and has_asset(f"icons/cat/{slug}.svg"):
        return slug, ICON_LABELS[slug]
    return "other", ICON_LABELS["other"]


def icon_img(item: dict, cls: str, size: int) -> str:
    icon = category_icon(item)
    if not icon:
        return ""
    return (f'<img class="{cls}" src="/assets/icons/cat/{icon[0]}.svg" width="{size}" height="{size}" '
            f'alt="{esc(icon[1])}" loading="lazy" decoding="async">')


def render_card(item: dict, rank: int | None = None) -> str:
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    date = effective_date(item) or ""
    kcal = (item.get("nutrition") or {}).get("kcal")
    kcal_html = f'<span class="kcal">{kcal:g}kcal</span>' if kcal is not None else ""
    review_html = '<div class="review-badge">レビューあり</div>' if item_reviews(item) else ""
    status = "ended" if is_ended(item) else "on_sale"
    status_html = '<span class="st st-ended">終了</span>' if is_ended(item) else '<span class="st st-on">販売中</span>'
    kind = "定番" if is_regular(item) else (item.get("limited_kind") or "")
    rank_html = f'<div class="rank-no">{rank}位</div>\n  ' if rank else ""
    icon = icon_img(item, "cat-icon", 32)
    body_open, body_close = ('<div class="item-body">', "</div>") if icon else ("", "")
    return f"""<a class="item" href="/{esc(item_url(item))}" data-kcal="{kcal if kcal is not None else ''}"
   data-date="{esc(date)}" data-chain="{esc(item['chain'])}" data-status="{status}">
  {icon}{body_open}{rank_html}<div class="badge">{esc(chain_name)}</div>{status_html}
  <div class="t">{esc(item['name'])}</div>
  <div class="price">{esc(fmt_price(item))}{kcal_html}</div>
  <div class="meta">{esc(period_text(item))}{('・' + esc(kind)) if kind else ''}</div>
  {review_html}{body_close}
</a>"""


CSS = """
:root {
  --bg: #faf7f4; --card: #ffffff; --text: #1f1a17; --muted: #6f655f;
  --accent: __ACCENT__; --line: #e7dfd8;
__CHAIN_VARS_LIGHT__
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #17130f; --card: #221c17; --text: #efe8e2; --muted: #a79d95;
    --line: #38302a; --accent: #BCAAA4;
__CHAIN_VARS_DARK__ }
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text);
  font-family: "Hiragino Sans", "Noto Sans JP", sans-serif; line-height: 1.6; }
a { color: inherit; }
header { padding: 24px 16px 12px; max-width: 980px; margin: 0 auto; }
header h1 a { text-decoration: none; font-size: 22px;
  display: inline-flex; align-items: center; gap: 8px; }
/* ロゴは文字とほぼ同じ高さに揃える(96px画像を縮小して表示。姉妹サイトと同じ) */
header h1 img { width: 44px; height: 44px; }
/* トップ以外ではサイト名をh1にしない(ページごとのh1は1つ)。見た目はh1のときと同じにする */
header .site-title { font-size: 2em; font-weight: 700; }
header .site-title a { text-decoration: none; font-size: 22px;
  display: inline-flex; align-items: center; gap: 8px; }
header .site-title img { width: 44px; height: 44px; }
header p { color: var(--muted); font-size: 13px; margin-top: 4px; }
nav.crumbs { font-size: 12px; color: var(--muted); margin-top: 8px; }
nav.crumbs a { text-decoration: none; color: var(--accent); }
.sites { margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap; align-items: baseline; }
.sites .lbl { font-size: 12px; color: var(--muted); }
.sites a { font-size: 12px; padding: 3px 10px; border-radius: 999px;
  border: 1px solid var(--line); background: var(--card); text-decoration: none; }
main { max-width: 980px; margin: 0 auto; padding: 8px 16px 48px; }
h2, h1.pt { font-size: 18px; padding-left: 10px; border-left: 4px solid var(--accent); margin: 24px 0 12px; }
.sort-bar { display: flex; gap: 8px; margin: 8px 0 16px; flex-wrap: wrap; align-items: center; }
.sort-bar select, .sort-bar input { font-size: 13px; padding: 5px 8px; border-radius: 6px;
  border: 1px solid var(--line); background: var(--card); color: var(--text); font-family: inherit; }
.chain-group h3 { font-size: 15px; margin: 18px 0 8px; padding-left: 8px; border-left: 4px solid var(--line); }
.regular-menu { margin-top: 28px; }
.regular-menu h2 { font-size: 17px; margin: 0 0 6px; }
.regular-menu .lead { color: var(--muted); font-size: 13px; margin-bottom: 4px; }
.regular-menu h3 { font-size: 15px; margin: 18px 0 8px; padding-left: 8px; border-left: 4px solid var(--line); }
.grid { display: grid; gap: 10px; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); }
.item { display: block; background: var(--card); border: 1px solid var(--line);
  border-radius: 10px; padding: 12px; text-decoration: none; }
.item:hover { border-color: var(--accent); }
.item .badge { display: inline-block; font-size: 10px; font-weight: 700; color: #fff;
  border-radius: 4px; padding: 1px 6px; margin-bottom: 6px; }
.item .st { display: inline-block; font-size: 10px; border-radius: 4px; padding: 0 6px; margin-left: 6px;
  border: 1px solid var(--line); color: var(--muted); }
.item .st-on { color: var(--accent); border-color: var(--accent); }
.item[data-status="ended"] { opacity: .82; }
.item .t { font-size: 14px; font-weight: 600; display: -webkit-box;
  -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 2.6em; }
.item .price { margin-top: 6px; font-size: 13px; }
.item .price .kcal { margin-left: 8px; color: var(--muted); }
.item .meta { font-size: 11px; color: var(--muted); margin-top: 4px; }
.monthlist { display: flex; flex-direction: column; gap: 6px; margin-top: 12px; }
.monthlist a { text-decoration: none; padding: 10px 14px; background: var(--card);
  border: 1px solid var(--line); border-radius: 8px; font-size: 14px; }
.monthlist a:hover { border-color: var(--accent); }
.monthlist .n { color: var(--muted); font-size: 12px; margin-left: 8px; }
.chainlist { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 8px; }
.chainlist a { text-decoration: none; padding: 8px 16px; border-radius: 999px;
  border: 1px solid var(--line); background: var(--card); font-size: 13px; }
.detail { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 20px; margin-top: 12px; }
.detail h1 { font-size: 20px; margin-bottom: 8px; }
.chain-badge { display: inline-block; font-size: 11px; font-weight: 700; color: #fff;
  border-radius: 4px; padding: 2px 8px; }
.detail .price { font-size: 18px; font-weight: 700; margin: 8px 0; }
.detail .price small { font-size: 12px; font-weight: 400; color: var(--muted); }
.detail table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 13px; }
.detail table th, .detail table td { border-bottom: 1px solid var(--line); text-align: left;
  padding: 6px 4px; }
.detail table th { color: var(--muted); font-weight: 500; width: 40%; }
.detail .tablewrap { overflow-x: auto; }
.detail table.multi th, .detail table.multi td { width: auto; text-align: right; white-space: nowrap; }
.detail table.multi th:first-child { text-align: left; }
.detail table.pv { max-width: 320px; }
.detail table.facts { max-width: 420px; margin-bottom: 4px; }
.detail h3 { margin-top: 16px; font-size: 14px; }
/* 商品ページの節見出しはh2。以前のh3と同じ見た目にする */
.detail h2 { margin: 16px 0 0; font-size: 14px; padding: 0; border: 0; }
.detail h1 .sub { font-size: 13px; font-weight: 500; color: var(--muted); }
.detail ul.rel { list-style: none; margin-top: 6px; font-size: 13px; }
.detail ul.rel li { border-bottom: 1px solid var(--line); padding: 6px 4px; }
.detail ul.rel a { color: var(--accent); text-decoration: none; }
.detail ul.rel .m { color: var(--muted); font-size: 12px; margin-left: 8px; }
.detail details { margin-top: 10px; font-size: 13px; }
.detail details summary { cursor: pointer; color: var(--accent); }
.detail blockquote { border-left: 3px solid var(--accent); margin: 12px 0; padding: 8px 14px;
  color: var(--text); background: var(--bg); border-radius: 4px; font-size: 14px; }
.detail .source { font-size: 12px; color: var(--muted); margin-top: 4px; }
.detail .warn { font-size: 12px; color: var(--muted); margin-top: 2px; }
.detail .note { font-size: 12px; color: var(--muted); margin-top: 6px; }
.tags { display: flex; gap: 6px; flex-wrap: wrap; margin: 8px 0; }
.tags span { font-size: 11px; border: 1px solid var(--line); border-radius: 4px; padding: 1px 6px; }
.searchbox { margin: 16px 0; }
.searchbox input { width: 100%; font-size: 14px; padding: 10px 12px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--card); color: var(--text); font-family: inherit; }
footer { max-width: 980px; margin: 0 auto; padding: 16px; color: var(--muted); font-size: 12px;
  border-top: 1px solid var(--line); }
.about { max-width: 980px; margin: 40px auto 0; padding: 20px 16px 0; border-top: 1px solid var(--line);
  color: var(--muted); font-size: 13px; line-height: 1.9; }
.about h2 { font-size: 14px; border-left-width: 3px; margin-bottom: 8px; color: var(--text); }
.about p { margin-top: 8px; }
.about a { color: var(--accent); }
.empty { color: var(--muted); font-size: 14px; padding: 12px 0; }
.item .review-badge { display: inline-block; margin-top: 4px; font-size: 10px; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 4px; padding: 0 5px; }
.review-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
  gap: 10px; margin-top: 8px; }
.review-card { display: block; background: var(--card); border: 1px solid var(--line);
  border-radius: 10px; overflow: hidden; text-decoration: none; color: inherit; }
.review-card:hover { border-color: var(--accent); }
.review-card img { width: 100%; height: 110px; object-fit: cover; display: block; background: var(--line); }
.review-card .rc-body { padding: 8px 10px; }
.review-card .rc-t { font-size: 12.5px; font-weight: 600; display: -webkit-box;
  -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; line-height: 1.4; }
.review-card .rc-date { color: var(--muted); font-size: 11px; margin-top: 4px; }
.detail .review-grid { margin-top: 4px; }
@media (max-width: 480px) {
  .review-grid { grid-template-columns: repeat(2, 1fr); }
}
/* 手動のAdSense広告枠(Auto adsは使わない)。設定が空の間は何も出力しない。
   width:100%指定必須: グリッドやflexの中で幅が0に潰れるとAdSenseが配信に失敗する。
   overflow:hiddenは付けない。未充填だけ畳む */
.ad-slot { width: 100%; max-width: 960px; margin: 16px auto; background: var(--card);
  border: 1px solid var(--line); border-radius: 10px; padding: 12px; text-align: center; }
.ad-slot:has(ins[data-ad-status="unfilled"]) { display: none; }
/* カード一覧(.grid)の中に差し込まれる枠は、カード1枚ぶんのマス(列幅)を使う */
.grid > .ad-slot { max-width: none; margin: 0; }
/* 2026-11-18 カードのカテゴリアイコン（ドット絵32px）。元の32マスの倍数で出すと点がそろう */
.cat-icon { width: 48px; height: 48px; flex-shrink: 0; image-rendering: pixelated; }
.item:has(> .cat-icon) { display: grid; grid-template-columns: auto minmax(0, 1fr); column-gap: 10px; align-items: start; }
.item-body { min-width: 0; }
.detail h1.with-icon { display: flex; align-items: center; gap: 12px; }
.detail h1.with-icon .h1-text { min-width: 0; }
@media (min-width: 700px) {
  .cat-icon { width: 64px; height: 64px; }
  .grid:has(.cat-icon) { grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); }
}
"""


def build_css() -> str:
    accent = CONFIG.get("site_accent") or "#6D4C41"
    light = "\n".join(f"  --{c['slug']}: {c['color']};" for c in CHAINS)
    dark = "\n".join(f"    --{c['slug']}: {c.get('color_dark') or c['color']};" for c in CHAINS)
    per_chain = "".join(
        f'.chain-group[data-chain="{c["slug"]}"] h3 {{ border-color: var(--{c["slug"]}); }}\n'
        f'.item[data-chain="{c["slug"]}"] .badge {{ background: var(--{c["slug"]}); }}\n'
        for c in CHAINS)
    # ダークモードではチェーン色を明るくしているので、バッジの文字は白ではなく暗い色にして読めるようにする
    badge_dark = "@media (prefers-color-scheme: dark) { .item .badge, .chain-badge { color: #17130f; } }\n"
    return (CSS.replace("__ACCENT__", accent).replace("__CHAIN_VARS_LIGHT__", light)
            .replace("__CHAIN_VARS_DARK__", dark) + per_chain + badge_dark)


# カード一覧の中に差し込む広告枠の間隔と、1ページ全体での上限(ヘッダー下の1枠は別)。
# SORT_JSがこの値を使うので、変えるとJSも変わる(コンビニポチと同じ仕組み)
ADS_EVERY = 12
ADS_MAX_PER_GRID = 3


def render_ad_slot() -> str:
    """手動設置のディスプレイ広告ユニット。

    adsense_client_id / adsense_ad_slot のどちらかが未設定なら何も出さない。
    サーバー側でHTMLに置くのはヘッダー下と商品ページの枠だけ。カード一覧(.grid)の
    中の枠は、並び替え・絞り込みのたびに位置が変わるのでSORT_JSが差し込む
    (render_ad_template参照)。push(読み込み)は枠ごとのインラインscriptではなく、
    ページ下部のAD_JS(syncAds)がまとめて行う。
    data-ad-formatはrectangle(autoだと縦長の広告が来る)
    """
    ad_slot = CONFIG.get("adsense_ad_slot", "")
    adsense_id = CONFIG.get("adsense_client_id", "")
    if not ad_slot or not adsense_id:
        return ""
    return f"""<div class="ad-slot">
<ins class="adsbygoogle"
     style="display:block"
     data-ad-client="{esc(adsense_id)}"
     data-ad-slot="{esc(ad_slot)}"
     data-ad-format="rectangle"
     data-full-width-responsive="true"></ins>
</div>"""


def render_ad_template() -> str:
    """SORT_JSがカード一覧に差し込む広告枠の雛形。広告未設定なら空(=JSは何も差し込まない)。

    <template>の中身はDOMに入らないので、これ自体はpushされない。
    JS無効・検索エンジンにはカードだけが全件見える"""
    ad = render_ad_slot()
    return f'<template id="ad-template">{ad}</template>' if ad else ""


# 広告のpush(AdSenseへ読み込みを依頼する)をまとめて行う。広告が設定されているページだけに入る。
# 一度pushした<ins>は再利用できないので、印(dataset.pushed)を付けて二重pushを防ぐ。
# 隠れている枠は幅0で失敗し、あとで表示しても二度と入らないので、adsbygoogleクラスを
# 外してAdSenseの対象から除外しておく(次のsyncAdsで表示中なら戻してpushする)
AD_JS = """
<script>
function syncAds() {
  document.querySelectorAll("ins[data-ad-slot]").forEach(function (ins) {
    if (ins.dataset.pushed) return;
    if (ins.offsetParent === null) {
      ins.classList.remove("adsbygoogle");
      return;
    }
    ins.classList.add("adsbygoogle");
    ins.dataset.pushed = "1";
    (window.adsbygoogle = window.adsbygoogle || []).push({});
  });
}
syncAds();
</script>
"""


def updated_label(now: datetime.datetime | None = None) -> str:
    """トップの「最終更新: 2026年10月14日 07:37」。電書・家電・林檎ポチと同じ書式(日本時間)。
    トップページだけに出す(全ページに入れると、毎日すべてのページのファイルが変わってしまう)。"""
    now = now or datetime.datetime.now(JST)
    return f"最終更新: {now.strftime('%Y年%m月%d日 %H:%M')}"


def page_shell(title: str, description: str, body: str, canonical: str, extra_head: str = "",
               header_ad: bool = False, header_note: str = "", is_top: bool = False) -> str:
    site_url = CONFIG.get("site_url", "")
    # トップページのtitleは、サイト名のあとに説明を添える(姉妹サイトと同じ「名前｜説明」の形)
    page_title = (f'{esc(title)}｜{esc(CONFIG["site_title"])}' if title != CONFIG["site_title"]
                  else esc(CONFIG.get("top_title") or title))

    ga_id = CONFIG.get("ga_measurement_id")
    ga_tag = ""
    if ga_id:
        ga_tag = (
            f'<script async src="https://www.googletagmanager.com/gtag/js?id={esc(ga_id)}"></script>\n'
            "<script>window.dataLayer=window.dataLayer||[];function gtag(){dataLayer.push(arguments);}"
            f"gtag('js',new Date());gtag('config','{esc(ga_id)}');</script>"
        )

    adsense_id = CONFIG.get("adsense_client_id", "")
    adsense_tag = (
        '<script async src="https://pagead2.googlesyndication.com/pagead/js/'
        f'adsbygoogle.js?client={esc(adsense_id)}" crossorigin="anonymous"></script>'
        if adsense_id else ""
    )
    header_ad_html = render_ad_slot() if header_ad else ""
    ad_js = AD_JS if adsense_id and CONFIG.get("adsense_ad_slot") else ""

    # 見出しの左に置くポチシリーズ共通のアイコン。画像が置かれていなければ何も出さない
    logo_img = (
        '<img src="/assets/logo.png" alt="" width="44" height="44">'
        if has_asset("logo.png") else ""
    )
    icon_tags = []
    if has_asset("favicon.png"):
        # Googleの検索結果に出るファビコンは48pxの倍数が必要(32pxだと地球儀になる。
        # コンビニポチで2026-10-07に判明)。favicon.png は96px。sizes を明示する
        icon_tags.append('<link rel="icon" type="image/png" sizes="96x96" href="/assets/favicon.png">')
    if has_asset("apple-touch-icon.png"):
        icon_tags.append('<link rel="apple-touch-icon" href="/assets/apple-touch-icon.png">')
    ogp_tags = []
    if has_asset("ogp.jpg"):
        ogp_tags = [
            f'<meta property="og:image" content="{esc(site_url)}assets/ogp.jpg">',
            '<meta property="og:image:width" content="1200">',
            '<meta property="og:image:height" content="630">',
            '<meta name="twitter:card" content="summary_large_image">',
        ]

    related = CONFIG.get("related_sites") or []
    links = "\n".join(
        f'<a href="{esc(s["url"])}">{esc(s["name"])}'
        + (f'<span class="lbl"> {esc(s["desc"])}</span>' if s.get("desc") else "")
        + "</a>"
        for s in related
    )
    related_html = f'<nav class="sites"><span class="lbl">関連サイト</span>\n{links}\n</nav>' if related else ""

    # 広告・解析の開示文(実際に使っているものだけ書く)
    if adsense_id and ga_id:
        disclosure = "当サイトはGoogle AdSenseを掲載し、Googleアナリティクスを使っています。いずれもCookieを使うことがあります。"
    elif ga_id:
        disclosure = "当サイトはアクセス解析（Googleアナリティクス）を使っています。Cookieを使うことがあります。"
    else:
        disclosure = ""
    disclosure_line = disclosure + "\n" if disclosure else ""
    ranking_footer_link = ' ｜ <a href="/ranking/">アクセスランキング</a>' if RANKING else ""

    # h1は1ページ1つ。サイト名がh1になるのはトップページだけ(ほかのページは各ページの題名がh1)
    site_name = f'<a href="/">{logo_img}{esc(CONFIG["site_title"])}</a>'
    site_head = f"<h1>{site_name}</h1>" if is_top else f'<div class="site-title">{site_name}</div>'

    out = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{page_title}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{esc(canonical)}">
{ga_tag}
{adsense_tag}
{chr(10).join(icon_tags)}
<meta property="og:type" content="website">
<meta property="og:title" content="{page_title}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(canonical)}">
<meta property="og:site_name" content="{esc(CONFIG['site_title'])}">
<meta property="og:locale" content="ja_JP">
{chr(10).join(ogp_tags)}
<style>{build_css()}{RANKING_CSS if RANKING else ''}</style>
{extra_head}
</head>
<body>
<header>
{site_head}
<p>{esc(CONFIG["site_description"])}{(" ｜ " + esc(header_note)) if header_note else ""}</p>
</header>
{header_ad_html}
<main>
{body}
</main>
<footer>
価格・販売期間・販売状況は取得した時点のものです。店舗により価格や取り扱いが異なる場合があります。最新の状況は各社公式サイトでご確認ください。
当サイトは{esc(CHAIN_LIST_TEXT)}各社とは関係のない非公式サイトです。
{disclosure_line}｜ <a href="/archive/">終了した季節限定メニュー</a>{ranking_footer_link}
{related_html}
{SERIES_INDEX_HTML}
</footer>
{ad_js}
</body>
</html>
"""
    if adsense_id:
        # AdSenseダッシュボードではvignette(全画面)広告をサブドメイン単位で無効化
        # できないため、リンクごとにdata-google-vignette="false"を付ける
        out = re.sub(r'<a (?![^>]*data-google-vignette)', '<a data-google-vignette="false" ', out)
    return out


# 広告の配置計算。DOMに触れない純粋関数(テストからnodeで単体実行する)。
# counts: グリッドごとの「見えているカード数」(見えていないグリッドは0)
# 返り値: グリッドごとの、広告を差し込む位置(その位置のカードの直前)の配列
AD_PLAN_JS = """
function computeAdPlan(counts, every, max) {
  var eligible = [];
  counts.forEach(function (n, i) { if (n > every) eligible.push(i); });
  var chosen = eligible;
  if (eligible.length > max) {
    chosen = [];
    for (var k = 0; k < max; k++) chosen.push(eligible[Math.floor(k * eligible.length / max)]);
  }
  var perGrid = Math.max(1, Math.floor(max / (chosen.length || 1)));
  var left = max;
  var plan = counts.map(function () { return []; });
  chosen.forEach(function (gi) {
    var placed = 0;
    for (var i = every; i < counts[gi] && left > 0 && placed < perGrid; i += every) {
      plan[gi].push(i);
      left--;
      placed++;
    }
  });
  return plan;
}
"""


SORT_JS = """
<script>
__AD_PLAN__(function () {
  // チェーンごとのグループ(.chain-group)内でだけ並び替える。絞り込みはカード単位・グループ単位で隠す
  var grids = Array.prototype.slice.call(document.querySelectorAll('[data-sortable]'));
  if (!grids.length) return;
  var select = document.getElementById('sort-select');
  var chainSel = document.getElementById('chain-filter');
  var statusSel = document.getElementById('status-filter');
  // 広告枠。サーバー側はグリッドに枠を置かず、並び替え・絞り込みのたびにここで差し込み直す。
  // 雛形(#ad-template)が無ければ(広告未設定・非対応ブラウザ)何もしない
  var AD_EVERY = __ADS_EVERY__;
  var AD_MAX = __ADS_MAX__;
  var adTpl = document.getElementById('ad-template');
  function placeAds() {
    var proto = adTpl && adTpl.content && adTpl.content.firstElementChild;
    if (!proto) return;
    // 広告枠(.ad-slot)は、表示済みの広告を読み込み直さないよう、DOMから外さない。
    // 並べ替えで動かすのはカード(.item)だけ。枠をDOMから外すのは、下の「余った枠を捨てる」1か所だけ。
    // 必要な枠数が今の枠数と同じなら枠はそのまま、足りない分だけ新規に作る(pushは新しい枠だけ)。
    // 見えていないグリッドの枠は触らず残しておき、再表示されたら再利用する
    var allItems = function (g) { return Array.prototype.slice.call(g.querySelectorAll('.item')); };
    // 販売状況の絞り込みで隠れたカードは数えない
    var visibleItems = function (g) {
      return allItems(g).filter(function (el) { return el.style.display !== 'none'; });
    };
    var shown = grids.map(function (g) { return g.offsetParent !== null; });
    var counts = grids.map(function (g, i) { return shown[i] ? visibleItems(g).length : 0; });
    var plan = computeAdPlan(counts, AD_EVERY, AD_MAX);
    grids.forEach(function (grid, gi) {
      if (!shown[gi]) return;
      var pos = plan[gi];
      var slots = Array.prototype.filter.call(grid.children, function (el) {
        return el.classList.contains('ad-slot');
      });
      while (slots.length > pos.length) {
        var extra = slots.pop();
        extra.parentNode.removeChild(extra);
      }
      while (slots.length < pos.length) {
        var fresh = proto.cloneNode(true);
        grid.appendChild(fresh);
        slots.push(fresh);
      }
      if (!slots.length) return;
      var put = function (el, ref) {
        if (el.classList.contains('ad-slot')) return;
        if (ref) grid.insertBefore(el, ref); else grid.appendChild(el);
      };
      var vis = visibleItems(grid);
      var hidden = allItems(grid).filter(function (el) { return vis.indexOf(el) < 0; });
      var from = 0;
      pos.forEach(function (p, j) {
        for (var k = from; k < p; k++) put(vis[k], slots[j]);
        from = p;
      });
      for (var k = from; k < vis.length; k++) put(vis[k], null);
      hidden.forEach(function (el) { put(el, null); });
    });
  }
  function apply() {
    var mode = select ? select.value : 'date';
    var chain = chainSel ? chainSel.value : 'all';
    var status = statusSel ? statusSel.value : 'all';
    grids.forEach(function (grid) {
      var group = grid.closest('.chain-group');
      var items = Array.prototype.slice.call(grid.querySelectorAll('.item'));
      items.sort(function (a, b) {
        if (mode === 'kcal') {
          return parseFloat(b.dataset.kcal || '-1') - parseFloat(a.dataset.kcal || '-1');
        }
        return (b.dataset.date || '').localeCompare(a.dataset.date || '');
      });
      var visible = 0;
      items.forEach(function (el) {
        grid.appendChild(el);
        var show = status === 'all' || el.dataset.status === status;
        el.style.display = show ? '' : 'none';
        if (show) visible++;
      });
      if (group) {
        var chainOk = chain === 'all' || group.dataset.chain === chain;
        group.style.display = (chainOk && visible > 0) ? '' : 'none';
        var cnt = group.querySelector('.cnt');
        if (cnt) cnt.textContent = visible;
      }
    });
    placeAds();
    // 初回はページ末尾のAD_JSがpushするので、まだ無ければ何もしない
    if (window.syncAds) window.syncAds();
  }
  if (select) select.addEventListener('change', apply);
  if (chainSel) chainSel.addEventListener('change', apply);
  if (statusSel) statusSel.addEventListener('change', apply);
  apply();
})();
</script>
""".replace("__AD_PLAN__", AD_PLAN_JS).replace("__ADS_EVERY__", str(ADS_EVERY)).replace("__ADS_MAX__", str(ADS_MAX_PER_GRID))


def render_grouped(items: list[dict], sortable: bool = True) -> str:
    """商品をチェーンごと(config.jsonのchains順)にまとめ、各チェーンの中は販売開始日の新しい順に並べる。"""
    attr = " data-sortable" if sortable else ""
    sections = []
    active = [c for c in CHAINS if any(it["chain"] == c["slug"] for it in items)]
    for c in active:
        group = [it for it in items if it["chain"] == c["slug"]]
        group.sort(key=lambda it: effective_date(it) or "", reverse=True)
        cards = "\n".join(render_card(it) for it in group)
        sections.append(
            f'<section class="chain-group" data-chain="{esc(c["slug"])}">\n'
            f'<h3>{esc(c["name"])} (<span class="cnt">{len(group)}</span>件)</h3>\n'
            # 広告枠はここでは置かない(SORT_JSが見えているカードの間に差し込む)
            f'<div class="grid"{attr}>\n{cards}\n</div>\n</section>'
        )
    return "\n".join(sections)


SEARCH_JS = """
<script>
(function () {
  var box = document.getElementById('search-input');
  var results = document.getElementById('search-results');
  if (!box || !results) return;
  var index = null;
  function esc(v) {
    return String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function safeUrl(u) {
    u = String(u == null ? '' : u);
    return (/^(https?:\\/\\/|\\/)/.test(u) && u.indexOf('//') !== 0) ? u : '#';
  }
  box.addEventListener('input', function () {
    var q = box.value.trim();
    if (!q) { results.innerHTML = ''; return; }
    function render() {
      var lower = q.toLowerCase();
      var hits = index.filter(function (it) {
        return it.n.toLowerCase().indexOf(lower) !== -1;
      }).slice(0, 50);
      results.innerHTML = hits.map(function (it) {
        return '<a class="item" data-chain="' + esc(it.c) + '" href="' + esc(safeUrl(it.u)) + '">' +
          '<div class="badge">' + esc(it.cn) + '</div><div class="t">' + esc(it.n) +
          '</div><div class="meta">' + esc(it.d || '') + (it.s === 'ended' ? '　終了' : '') + '</div></a>';
      }).join('');
    }
    if (index) { render(); return; }
    fetch('/search-index.json').then(function (r) { return r.json(); }).then(function (data) {
      index = data; render();
    });
  });
})();
</script>
"""


def build_search_index(items: list[dict]) -> list[dict]:
    return [
        {
            "n": it["name"],
            "u": "/" + item_url(it),
            "c": it["chain"],
            "cn": CHAIN_NAME.get(it["chain"], it["chain"]),
            "d": effective_date(it) or "",
            "s": "ended" if is_ended(it) else "on_sale",
        }
        for it in items
    ]


def filter_bar(status: bool = True, default_status: str = "on_sale") -> str:
    """並び替え・販売状況・チェーンの絞り込み。[data-sortable]の外に置く。"""
    status_sel = ""
    if status:
        opts = [("on_sale", "販売中"), ("ended", "終了"), ("all", "すべて")]
        options = "".join(
            f'<option value="{v}"{" selected" if v == default_status else ""}>{n}</option>' for v, n in opts)
        status_sel = f'\n<label>販売状況: <select id="status-filter">{options}</select></label>'
    chain_opts = "".join(f'<option value="{esc(c["slug"])}">{esc(c["name"])}</option>' for c in CHAINS)
    return f"""<div class="sort-bar">
<label>並び替え: <select id="sort-select"><option value="date">開始日順</option>
<option value="kcal">カロリー順</option></select></label>{status_sel}
<label>絞り込み: <select id="chain-filter"><option value="all">すべて</option>{chain_opts}</select></label>
</div>"""


def render_regular_section(chain: dict, items: list[dict]) -> str:
    """チェーン別ページの「定番メニュー(N品)」。季節限定の一覧の後ろに、カテゴリごとに並べる
    (ファミレスポチ・ファストフードポチと同じ形)。ここのカードは並び替え・絞り込みの対象にしない。"""
    if not items:
        return ""
    groups: dict[str, list[dict]] = {}
    for it in items:
        groups.setdefault(it.get("category") or "その他", []).append(it)
    parts = []
    for name in sorted(groups):
        group = sorted(groups[name], key=lambda it: (nfkc(it.get("name")), str(it["product_id"])))
        parts.append(f'<h3>{esc(name)}（{len(group)}品）</h3>\n<div class="grid">\n'
                     + "\n".join(render_card(it) for it in group) + "\n</div>")
    return (f'<section class="regular-menu" id="regular">\n<h2>定番メニュー（{len(items)}品）</h2>\n'
            f'<p class="lead">定番メニューは記録を始めた日から、価格の変わった日を残しています。</p>\n'
            + "\n".join(parts) + "\n</section>")


def render_grid_page(title: str, description: str, items: list[dict], canonical: str,
                      show_filters: bool = True, review_chain: str | None = None,
                      status_filter: bool = False, default_status: str = "all",
                      empty_text: str = "商品がありません。",
                      seo_title: str | None = None, extra_head: str = "",
                      crumbs: list[tuple[str, str]] | None = None, after_body: str = "") -> str:
    # crumbs: パンくずの trail（JSON-LD と同じもの）。渡すと見えるパンくずをタイトルの下に出す
    nav = breadcrumb_nav(crumbs) if crumbs else ""
    navline = (nav + "\n") if nav else ""   # パンくずが無いページでは空白行も出さない（従来の出力と完全一致させる）
    reviews_section = render_review_cards("ネタフルの最新レビュー", latest_reviews(review_chain, 5))
    if not items:
        body = (f"<h1 class='pt'>{esc(title)}</h1>{nav}<p class='empty'>{esc(empty_text)}</p>\n"
                + (f"{after_body}\n" if after_body else "") + reviews_section)
        return page_shell(seo_title or title, description, body, canonical, extra_head=extra_head)
    filters = filter_bar(status_filter, default_status) if show_filters else ""
    on = sum(1 for it in items if not is_ended(it))
    count_text = f"{len(items)}件" if not status_filter else f"{len(items)}件・販売中{on}件"
    body = f"""<h1 class="pt">{esc(title)} ({count_text})</h1>
{navline}{filters}
{render_grouped(items)}
{after_body + chr(10) if after_body else ""}{render_ad_template() if show_filters else ""}
{SORT_JS if show_filters else ""}
{reviews_section}"""
    return page_shell(seo_title or title, description, body, canonical, header_ad=True, extra_head=extra_head)


RECENT_ENDED_DAYS = 30


def recently_ended(items: list[dict], today: datetime.date) -> list[dict]:
    out = []
    for it in items:
        if not is_ended(it):
            continue
        try:
            d = datetime.date.fromisoformat(it.get("ended_observed_at") or "")
        except ValueError:
            continue
        if (today - d).days <= RECENT_ENDED_DAYS:
            out.append(it)
    return out


def render_about() -> str:
    about = CONFIG.get("about") or []
    if not about:
        return ""
    link = '<a href="https://netaful.jp/">ネタフル</a>'
    paras = "\n".join(f"<p>{esc(x).replace('{{ネタフル}}', link)}</p>" for x in about)
    return f'<section class="about"><h2>{esc(CONFIG["site_title"])}について</h2>\n{paras}\n</section>'


# --- アクセスランキング(直近7日) ---------------------------------------------
# 集計は別サービス。ここでは data/access_ranking.json(scripts/access_ranking.py が保存)を読むだけで、
# ネットワークには行かない。表示回数は画面に出さない。ranking_url が空・データ無し・古い・
# 突き合わせて0件のときは、トップの欄もランキングページもフッターのリンクも出さない。
RANKING_TOP_LIMIT = 5
RANKING_PAGE_LIMIT = 20
# 順位表示のCSS。ランキングが有効なときだけ出す(無効時は全ページの出力を従来と完全に一致させる)
RANKING_CSS = ".item .rank-no { font-size: 12px; font-weight: 700; color: var(--accent); margin-bottom: 2px; }\n"
# トップのランキング枠で、5件目のカードと「もっと見る」の間を空ける（オーナー要望 2026-12-10）
RANKING_CSS += ".ranking-more { margin-top: 20px; }\n"
RANKING: list[tuple[int, dict]] = []   # main() が set_ranking() で設定する [(順位, 商品), ...]
RANKING_PERIOD = ""


def set_ranking(entries: list[tuple[int, dict]], period: str = "") -> None:
    global RANKING, RANKING_PERIOD
    RANKING, RANKING_PERIOD = list(entries), period


def build_ranking(items: list[dict], now: datetime.datetime | None = None, path: Path | None = None):
    """保存済みランキングを、実在する(販売中の)メニューページだけに絞って [(順位, 商品), ...] と期間表記を返す。
    終了したメニュー・一覧ページ・存在しないパスは落とし、順位は詰め直す。"""
    saved = access_ranking.load_saved(path or access_ranking.RANKING_PATH, now)
    valid = {"/" + item_url(it): it for it in items if not is_ended(it)}
    entries = access_ranking.match_items(saved, valid, RANKING_PAGE_LIMIT)
    return entries, (access_ranking.period_label(saved) if saved and entries else "")


def render_ranking_top() -> str:
    if not RANKING:
        return ""
    cards = "\n".join(render_card(it, rank) for rank, it in RANKING[:RANKING_TOP_LIMIT])
    return f"""<h2>よく見られているメニュー（直近7日）</h2>
<div class="grid">
{cards}
</div>
<p class="ranking-more"><a href="/ranking/">ランキングをもっと見る →</a></p>"""


def render_ranking_page() -> str:
    cards = "\n".join(render_card(it, rank) for rank, it in RANKING[:RANKING_PAGE_LIMIT])
    site_url = CONFIG.get("site_url", "")
    body = f"""<h1 class="pt">よく見られているメニューランキング（直近7日）</h1>
<p class="empty">{esc(RANKING_PERIOD)}に、このサイトでよく見られたページです。毎日更新しています。</p>
<div class="grid">
{cards}
</div>"""
    return page_shell("アクセスランキング（直近7日）",
                       f"{RANKING_PERIOD}に、カフェポチでよく見られたメニューのランキングです。毎日更新しています。",
                       body, site_url + "ranking/",
                       extra_head=breadcrumb_ld([("トップ", site_url), ("アクセスランキング", site_url + "ranking/")]),
                       header_ad=True)


def render_top(items: list[dict], today: datetime.date | None = None) -> str:
    today = today or datetime.datetime.now(JST).date()
    on_sale = [it for it in items if not is_ended(it)]
    # 切り替えフィルタ(販売中/終了)が効くよう、最近終わったものも載せておく。
    # 既定は「販売中」なので、JSが動けば見えるのは販売中だけ
    shown = on_sale + recently_ended(items, today)
    ended_total = sum(1 for it in items if is_ended(it))
    site_url = CONFIG.get("site_url", "")

    search_html = """<div class="searchbox"><input id="search-input" type="search"
placeholder="メニュー名で検索（例: パンプキン、モンブラン、フラペチーノ）"></div>
<div class="grid" id="search-results"></div>"""
    chain_links = "\n".join(
        f'<a href="/chains/{c["slug"]}/">{esc(c["name"])}</a>' for c in CHAINS
    )
    archive_link = (
        f'<p><a href="/archive/">終了した季節限定メニューのアーカイブ（{ended_total}件）を見る →</a></p>'
        if ended_total else ""
    )
    if shown:
        list_section = f"""<h2>販売中の季節限定メニュー ({len(on_sale)}件)</h2>
{filter_bar(True, "on_sale")}
{render_grouped(shown)}
{render_ad_template()}
{SORT_JS}"""
    else:
        list_section = "<h2>販売中の季節限定メニュー</h2><p class='empty'>まだ記録がありません。</p>"

    ranking_html = render_ranking_top()
    ranking_block = (ranking_html + "\n") if ranking_html else ""   # 無いときは出力を従来と完全に一致させる

    body = f"""<div class="chainlist">
{chain_links}
</div>
<h2>メニュー名で検索</h2>
{search_html}
{SEARCH_JS}
{ranking_block}{render_review_cards("ネタフルの最新レビュー", latest_reviews(None, 6))}
{list_section}
{archive_link}
{render_about()}"""
    # 検索結果のサイト名。サブドメイン(cafe.netaful.jp)は何も指定しないと親ドメインの
    # 「ネタフル」と表示されるので、トップページに WebSite 構造化データでサイト名を伝える
    # (コンビニポチで2026-10-07に判明した対処を最初から入れている)
    site_name_ld = json.dumps({
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": CONFIG["site_title"],
        "alternateName": ["Cafe Pochi"],
        "url": site_url,
    }, ensure_ascii=False)
    return page_shell(
        CONFIG["site_title"], CONFIG["site_description"], body, site_url,
        extra_head=f'<script type="application/ld+json">{site_name_ld}</script>',
        header_ad=True,
        header_note=updated_label(),
        is_top=True,
    )


def start_month(item: dict) -> str | None:
    d = effective_date(item)
    return d[:7] if d and re.match(r"^\d{4}-\d{2}", d) else None


def ended_items(items: list[dict]) -> list[dict]:
    return [it for it in items if is_ended(it)]


def render_archive_index(items: list[dict]) -> str:
    ended = ended_items(items)
    by_month: dict[str, int] = {}
    for it in ended:
        m = start_month(it)
        if m:
            by_month[m] = by_month.get(m, 0) + 1
    if not by_month:
        body = ("<h1 class='pt'>終了した季節限定メニュー</h1>"
                "<p class='empty'>まだ販売が終わったメニューはありません。"
                "公式サイトの一覧から消えたことを連続で確認すると、ここに並びます。</p>")
    else:
        rows = "\n".join(
            f'<a href="/archive/{m}/">{m[:4]}年{int(m[5:7])}月に始まった季節限定メニュー<span class="n">{n}件</span></a>'
            for m, n in sorted(by_month.items(), reverse=True)
        )
        body = f"""<h1 class="pt">終了した季節限定メニュー ({len(ended)}件)</h1>
<p class="empty">販売開始月ごとにまとめています。終了日は公式サイトの一覧から消えたことを確認した日です。</p>
<div class="monthlist">
{rows}
</div>"""
    site_url = CONFIG.get("site_url", "")
    return page_shell("終了した季節限定メニュー", f"販売が終わった{CHAIN_LIST_TEXT}の季節限定メニューを、販売開始月ごとにまとめたアーカイブ",
                       body, site_url + "archive/",
                       extra_head=breadcrumb_ld([("トップ", site_url), ("終了した季節限定メニュー", site_url + "archive/")]))


def archive_month_breadcrumb_ld(month: str, label: str) -> str:
    """月別アーカイブ(/archive/YYYY-MM/)の BreadcrumbList。トップ > 終了した季節限定メニュー > 月。"""
    site_url = CONFIG.get("site_url", "")
    return breadcrumb_ld([("トップ", site_url), ("終了した季節限定メニュー", site_url + "archive/"),
                          (label, site_url + f"archive/{month}/")])


def render_chains_top() -> str:
    links = "\n".join(f'<a href="/chains/{c["slug"]}/">{esc(c["name"])}</a>' for c in CHAINS)
    body = f'<h1 class="pt">チェーン一覧</h1><div class="chainlist">{links}</div>'
    site_url = CONFIG.get("site_url", "")
    return page_shell("チェーン一覧", f"{CHAIN_LIST_TEXT}の季節限定メニューと定番メニューの一覧", body,
                       site_url + "chains/",
                       extra_head=breadcrumb_ld([("トップ", site_url), ("チェーン一覧", site_url + "chains/")]))


NUTRITION_LABELS = [
    ("kcal", "熱量", "kcal"), ("protein_g", "たんぱく質", "g"),
    ("fat_g", "脂質", "g"), ("carbs_g", "炭水化物", "g"),
    ("sugar_g", "　糖類", "g"), ("fiber_g", "　食物繊維", "g"),
    ("salt_g", "食塩相当量", "g"),
]
# 「ほか」の項目がこの数以下ならそのまま表に並べ、超えたら折りたたむ
OTHER_INLINE_MAX = 5


def _nutrition_rows(nut: dict) -> list[tuple[str, str]]:
    rows = []
    for key, label, unit in NUTRITION_LABELS:
        v = nut.get(key)
        if v is not None:
            rows.append((label, f"{v:g}{unit}"))
    return rows


def _caffeine_row(nut: dict) -> list[tuple[str, str]]:
    """サイズ別の表に足すカフェインの行(title/descriptionに出す値が本文でも見えるように)。他のotherは足さない。"""
    v = (nut.get("other") or {}).get("カフェイン")
    return [("カフェイン", v)] if isinstance(v, str) and v else []


def link_html(label: str, url: str | None) -> str:
    url = safe_http_url(url)
    if not url:
        return esc(label)
    return f'<a href="{esc(url)}" target="_blank" rel="noopener">{esc(label)}</a>'


def nutrition_note_html(item: dict) -> str:
    """kcalしか公表されていないという断り書きは表を見れば分かるので出さない。"""
    note = item.get("nutrition_note") or ""
    if not note or ("kcal" in note and "のみ" in note):
        return ""
    return f"<p class='note'>{esc(note.rstrip('。'))}。</p>"


def source_url(item: dict) -> str | None:
    """出典の「公式ページを見る」の行き先。商品ページに最も近い1つ。"""
    nut_src = item.get("nutrition_source") or {}
    off = CHAIN_OFFICIAL.get(item["chain"], {})
    return item.get("official_url") or item.get("news_url") or nut_src.get("url") or off.get("url")


def render_nutrition(item: dict) -> str:
    html = _render_nutrition(item)
    src = item.get("nutrition_source") or {}
    if item.get("nutrition") and src.get("url") and src["url"] != source_url(item):
        html += f"<p class='note'>栄養成分の出典：{link_html(src.get('label') or '公式サイトの栄養成分ページ', src['url'])}</p>"
    return html


def _render_nutrition(item: dict) -> str:
    nut = item.get("nutrition")
    if not nut:
        src = item.get("nutrition_source") or {}
        link = f"公式サイトでご確認ください：{link_html(src.get('label') or '公式サイト', src.get('url'))}" if src.get("url") else ""
        return f"<h2>栄養成分</h2><p class='note'>栄養成分は未取得です。{link}</p>"
    variants = item.get("nutrition_variants") or []
    note = nutrition_note_html(item)
    if len(variants) > 1:
        only_kcal = all({k for k, v in (x["nutrition"] or {}).items() if v is not None and k != "other"} <= {"kcal"}
                        for x in variants)
        if only_kcal:
            rows = "".join(f"<tr><th>{esc(x.get('label') or '標準')}</th><td>{x['nutrition']['kcal']:g}kcal</td></tr>"
                           for x in variants)
            return (f"<h2>栄養成分（エネルギー）</h2><table>{rows}</table>{note}")
        parsed = [(v.get("label") or "標準", _nutrition_rows(v["nutrition"]) + _caffeine_row(v["nutrition"]))
                  for v in variants]
        row_labels: list[str] = []
        for _, rows in parsed:
            for lb, _v in rows:
                if lb not in row_labels:
                    row_labels.append(lb)
        head = "<tr><th></th>" + "".join(f"<th>{esc(lb)}</th>" for lb, _ in parsed) + "</tr>"
        body_rows = ""
        for rl in row_labels:
            cells = "".join(f"<td>{esc(dict(rows).get(rl, '－'))}</td>" for _, rows in parsed)
            body_rows += f"<tr><th>{esc(rl)}</th>{cells}</tr>"
        return (f"<h2>栄養成分</h2><div class='tablewrap'><table class='multi'>{head}{body_rows}</table></div>"
                f"{note}")
    trs = "".join(f"<tr><th>{esc(label)}</th><td>{esc(val)}</td></tr>" for label, val in _nutrition_rows(nut))
    other = nut.get("other") or {}
    inline_rows, details = "", ""
    if other:
        rows = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in other.items())
        if len(other) <= OTHER_INLINE_MAX:
            inline_rows = rows
        else:
            details = (f"<details><summary>そのほかの栄養成分（{len(other)}項目）を見る</summary>"
                       f"<table>{rows}</table></details>")
    label = item.get("nutrition_label") or (variants[0].get("label") if variants else None) or ""
    head = f"<h2>栄養成分{('（' + esc(label) + '）') if label else ''}</h2>"
    return (f"{head}<table>{trs}{inline_rows}</table>{details}{note}")


def render_allergens(item: dict) -> str:
    """アレルゲンは値を転記せず、公式サイトへの案内だけを出す(2026-12-04の全ポチ共通方針)。

    誤りが食べた人の体に直結する情報なので、収集(クロール・保存)は続けても表示は公式に委ねる。
    アレルゲンの出典(allergen_source)があればそのページへ、無ければ文面だけの案内にする。
    アレルゲン情報そのものが無い商品(サンマルクなど)には何も出さない。
    """
    src = item.get("allergen_source") or {}
    if src.get("url"):
        vt = src.get("version_text")
        return ("<p class='note'>アレルギー情報は公式サイトでご確認ください："
                + link_html(src.get("label") or "公式サイト", src["url"])
                + (f"（{esc(vt)}）" if vt else "") + "</p>")
    if item.get("allergens") is not None or item.get("allergen_note"):
        return "<p class='note'>アレルギー情報は公式サイトでご確認ください。</p>"
    return ""


def render_price_variants(item: dict) -> str:
    """サイズ別・販売チャネル別など、複数の価格があるとき内訳を表にする。"""
    pv = item.get("price_variants") or []
    if len(pv) < 2:
        return ""
    rows = "".join(f"<tr><th>{esc(v.get('label') or '標準')}</th><td>{v['price']:,g}円（税込）</td></tr>" for v in pv)
    return f"<table class='pv'>{rows}</table>"


def render_price_history(item: dict) -> str:
    hist = item.get("price_history") or []
    if len(hist) <= 1:
        return ""

    def one(h: dict) -> str:
        pm = h.get("price_max")
        s = f"{h['price']:,g}〜{pm:,g}円" if pm is not None and pm != h["price"] else f"{h['price']:,g}円"
        return s + ("（再登場時）" if h.get("relaunch") else "")

    rows = "".join(f"<tr><th>{esc(h['date'])}〜</th><td>{esc(one(h))}</td></tr>" for h in hist)
    return (f"<h2>価格の履歴</h2><table>{rows}</table>"
            "<p class='note'>公式サイトに出ていた価格を、変わった日に記録しています。</p>")


def caffeine_text(item: dict) -> str | None:
    """栄養成分の「カフェイン」の値(例: 117mg)。kcalと同じ代表サイズの値で、無ければNone。0mgも値として扱う。"""
    v = ((item.get("nutrition") or {}).get("other") or {}).get("カフェイン")
    if isinstance(v, str) and re.fullmatch(r"\d+(\.\d+)?mg", v.strip()):
        return v.strip()
    return None


def seo_title(item: dict, qualifier: str | None = None) -> str:
    """qualifier: 同じチェーンに同名の商品があるときの補足(「（2026年11月発売）」の中身)。"""
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    nut = item.get("nutrition") or {}
    has_kcal = nut.get("kcal") is not None
    if caffeine_text(item) is not None:
        facts = "カロリー・カフェイン・価格" if has_kcal else "カフェイン・価格・販売期間"
    else:
        facts = "カロリー・価格・栄養成分" if has_kcal else "価格・販売期間"
    q = f"（{qualifier}）" if qualifier else ""
    return f"{chain_name}「{item['name']}」{q}の{facts}"


def seo_description(item: dict, qualifier: str | None = None) -> str:
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    nut = item.get("nutrition") or {}
    q = f"（{qualifier}）" if qualifier else ""
    kind = "定番メニュー" if is_regular(item) else (item.get('limited_kind') or 'メニュー')
    bits = [f"{chain_name}の{kind}「{item['name']}」{q}"]
    caf = caffeine_text(item)
    if nut.get("kcal") is not None:
        kcal = f"{nut['kcal']:g}kcal"
        if caf is not None:
            # サイズ別の値があるので、kcalと同じサイズ(栄養成分の表の見出しと同じ)を添える
            label = item.get("nutrition_label")
            kcal += f"・カフェイン{caf}" + (f"（{label}）" if label else "")
        bits.append(kcal)
    elif caf is not None:
        label = item.get("nutrition_label")
        bits.append(f"カフェイン{caf}" + (f"（{label}）" if label else ""))
    price = fmt_price(item)
    if price:
        bits.append(price)
    bits.append(period_text(item))
    return ("、".join(bits) + "。")[:200]


# ---- 同名商品の書き分け・関連商品 ----

def name_key(item: dict) -> tuple[str, str]:
    """同名判定のキー。同じチェーンで、NFKC正規化して空白を除いた商品名が一致すれば同名。"""
    return (item["chain"], re.sub(r"\s+", "", nfkc(item.get("name"))))


def same_name_items(item: dict, items: list[dict]) -> list[dict]:
    """item と同名の他の商品(自分は含まない)。"""
    k = name_key(item)
    return [it for it in items if it is not item and name_key(it) == k
            and it.get("product_id") != item.get("product_id")]


def _ymd_label(d: str, suffix: str, with_day: bool) -> str | None:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", d or "")
    if not m:
        return None
    y, mo, da = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{y}年{mo}月{da}日{suffix}" if with_day else f"{y}年{mo}月{suffix}"


def _date_qualifier(item: dict, with_day: bool) -> str | None:
    if is_regular(item):
        return _ymd_label(season_observed_start(item), "記録開始", with_day)
    if item.get("launch_date"):
        return _ymd_label(item["launch_date"], "発売", with_day)
    if listed_date(item):
        return _ymd_label(listed_date(item), "公式サイト掲載", with_day)
    return _ymd_label(season_observed_start(item), "記録開始", with_day)


def _price_qualifier(item: dict) -> str | None:
    p = fmt_price(item)
    return p.replace("（税込）", "") if p else None


def _qualifier_candidates():
    """同名の組を区別するための属性。上から順に試し、組の全員が違う値になった最初のものを使う。
    (このサイトのデータには販売地域が無いので、発売時期 → 発売日 → 価格 → 取り扱い → カテゴリの順)"""
    return [
        lambda it: _date_qualifier(it, False),
        lambda it: _date_qualifier(it, True),
        _price_qualifier,
        lambda it: (it.get("stores_note") or None),
        lambda it: (it.get("category") or None),
    ]


def name_qualifiers(items: list[dict]) -> dict[tuple[str, str], str | None]:
    """同名の組に属する商品 → 区別用の補足(区別できなければNone)。同名でない商品は含めない。"""
    groups: dict[tuple[str, str], list[dict]] = {}
    for it in items:
        groups.setdefault(name_key(it), []).append(it)
    out: dict[tuple[str, str], str | None] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        chosen = None
        for fn in _qualifier_candidates():
            labels = [fn(it) for it in members]
            if all(labels) and len(set(labels)) == len(labels):
                chosen = labels
                break
        for i, it in enumerate(members):
            out[(it["chain"], str(it["product_id"]))] = chosen[i] if chosen else None
    return out


def render_same_name(item: dict, items: list[dict], qualifiers: dict) -> str:
    """同名の商品への普通のリンク。同名が無ければ空。"""
    others = same_name_items(item, items)
    if not others:
        return ""
    others.sort(key=lambda it: (effective_date(it) or "", str(it["product_id"])), reverse=True)
    lis = []
    for it in others:
        q = qualifiers.get((it["chain"], str(it["product_id"])))
        label = esc(it["name"]) + (f"（{esc(q)}）" if q else "")
        meta = [x for x in (fmt_price(it), "販売終了" if is_ended(it) else "販売中") if x]
        lis.append(f'<li><a href="/{esc(item_url(it))}">{label}</a>'
                   f'<span class="m">{esc("・".join(meta))}</span></li>')
    return f'<h2>同じ名前の商品</h2>\n<ul class="rel">\n{chr(10).join(lis)}\n</ul>'


RELATED_MAX = 6


def _day(item: dict) -> int | None:
    d = effective_date(item) or ""
    try:
        return datetime.date.fromisoformat(d[:10]).toordinal()
    except ValueError:
        return None


def _nearest(base: int, pool: list[dict], n: int) -> list[dict]:
    """発売日が base に近い順に、前後から n 件。前後それぞれ半分ずつ取り、足りない側は反対側で補う。
    同じ距離なら product_id 順。現在時刻や乱数に依存しない。"""
    dated = [(d, it) for it in pool if (d := _day(it)) is not None]
    before = sorted([x for x in dated if x[0] < base], key=lambda x: (base - x[0], str(x[1]["product_id"])))
    after = sorted([x for x in dated if x[0] >= base], key=lambda x: (x[0] - base, str(x[1]["product_id"])))
    half = (n + 1) // 2
    take_b, take_a = before[:half], after[:n - half]
    rest = before[len(take_b):] + after[len(take_a):]
    rest.sort(key=lambda x: (abs(x[0] - base), str(x[1]["product_id"])))
    picked = take_b + take_a + rest[:n - len(take_b) - len(take_a)]
    picked.sort(key=lambda x: (x[0], str(x[1]["product_id"])), reverse=True)
    return [it for _, it in picked]


def select_related_items(item: dict, items: list[dict], limit: int = RELATED_MAX) -> list[dict]:
    """同じチェーンの、発売日が近い商品(できれば同じカテゴリ)。自分自身と同名の商品は除く。
    定番は発売日を持たない(記録開始日は発売日ではない)ので、候補にも入れず、定番のページにも出さない。"""
    base = _day(item)
    if base is None or is_regular(item):
        return []
    pool = [it for it in items if it["chain"] == item["chain"] and it is not item
            and name_key(it) != name_key(item) and not is_regular(it)]
    cat = item.get("category")
    same_cat = [it for it in pool if cat and it.get("category") == cat]
    picked = _nearest(base, same_cat, limit)
    if len(picked) < limit:
        ids = {id(x) for x in picked}
        picked += _nearest(base, [it for it in pool if id(it) not in ids], limit - len(picked))
    return picked


def render_related_items(item: dict, items: list[dict]) -> str:
    rel = select_related_items(item, items)
    if not rel:
        return ""
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    lis = []
    for it in rel:
        meta = [x for x in (fmt_price(it),
                            f"{(it.get('nutrition') or {})['kcal']:g}kcal" if (it.get("nutrition") or {}).get("kcal") is not None else "")
                if x]
        lis.append(f'<li><a href="/{esc(item_url(it))}">{esc(it["name"])}</a>'
                   f'<span class="m">{esc("・".join(meta))}</span></li>')
    return f'<h2>同じ時期の{esc(chain_name)}の商品</h2>\n<ul class="rel">\n{chr(10).join(lis)}\n</ul>'


def breadcrumb_ld(crumbs: list[tuple[str, str]]) -> str:
    """BreadcrumbList の JSON-LD(script要素)。crumbs は (名前, 絶対URL) の並び。"""
    data = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i, "name": name, "item": url}
            for i, (name, url) in enumerate(crumbs, 1)
        ],
    }
    return ('<script type="application/ld+json">'
            + json.dumps(data, ensure_ascii=False).replace("</", "<\\/") + "</script>")


def breadcrumb_nav(crumbs: list[tuple[str, str]]) -> str:
    """見えるパンくず（タイトルの下）。JSON-LD と同じ crumbs を渡し、末尾（現在のページ）はリンクにしない。
    href はサイト内パスにする（商品ページの既存の nav.crumbs と同じ書き方）。"""
    site_url = CONFIG.get("site_url", "")
    parts = []
    for name, url in crumbs[:-1]:
        href = url[len(site_url):] if site_url and url.startswith(site_url) else url
        parts.append(f'<a href="/{esc(href.lstrip("/"))}">{esc(name)}</a>')
    if crumbs:
        parts.append(f'<span aria-current="page">{esc(crumbs[-1][0])}</span>')
    return '<nav class="crumbs" aria-label="パンくずリスト">' + " &gt; ".join(parts) + "</nav>"


def chain_seo(chain: dict, chain_items: list[dict]) -> tuple[str, str]:
    """チェーン別ページの title(サイト名の前まで)と description。件数と新しい商品名は実データから作る。"""
    name = chain["name"]
    title = f"{name}の季節限定メニュー一覧（発売日順）"
    if not chain_items:
        return title, f"{name}の季節限定メニューの一覧。まだ記録がありません。"
    on = sum(1 for it in chain_items if not is_ended(it))
    newest: list[str] = []
    for it in sorted(chain_items, key=lambda it: (effective_date(it) or "", str(it["product_id"])), reverse=True):
        if it["name"] not in newest:
            newest.append(it["name"])
        if len(newest) == 3:
            break
    facts = []
    if any((it.get("nutrition") or {}).get("kcal") is not None for it in chain_items):
        facts.append("カロリー")
    if any(it.get("price") is not None for it in chain_items):
        facts.append("価格")
    if any(it.get("nutrition") for it in chain_items):
        facts.append("栄養成分")
    tail = ("・".join(facts) + "を掲載。") if facts else ""
    head = f"{name}の季節限定メニュー{len(chain_items)}件（販売中{on}件）を発売日順に記録。"
    desc = ""
    for n in (3, 2, 1):
        names = "」「".join(newest[:n])
        desc = f"{head}最近の新商品は「{names}」など。{tail}"
        if len(desc) <= 120:
            break
    return title, desc


def latest_change_date(item: dict) -> str | None:
    """商品ページの lastmod 用に「データが実際に変わった日」。
    初検出日・販売終了を確認した日・価格が変わった日・栄養成分が更新された日・再登場の日のうち最も新しいもの。
    last_seen_at / detail_checked_at は毎回の巡回で更新されるので使わない。"""
    ds = [(item.get("first_seen_at") or "")[:10], (item.get("ended_observed_at") or "")[:10]]
    ds += [(h.get("date") or "")[:10] for h in item.get("price_history") or []]
    ds += [(c.get("date") or "")[:10] for c in item.get("nutrition_changes") or []]
    for r in item.get("relaunches") or []:
        ds += [(r.get("reappeared_at") or "")[:10], (r.get("ended_observed_at") or "")[:10]]
    ds = [d for d in ds if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    return max(ds) if ds else None


def max_lastmod(items: list[dict]) -> str | None:
    ds = [d for it in items if (d := latest_change_date(it))]
    return max(ds) if ds else None


def render_notes(item: dict) -> str:
    """商品ごとに読む意味がある補足だけを出す。サイト全体の説明はフッターと各ページの案内にある。"""
    notes = []
    chain = item["chain"]
    if is_regular(item):
        notes.append(f"定番メニューとして記録しています。記録を始めた日（{esc(season_observed_start(item))}）から、"
                     "毎日の巡回で価格などを確認しています。発売日ではありません。")
        if is_ended(item):
            notes.append("販売終了は、公式サイトの一覧から消えたことを連続で確認した日です。店頭ではまだ販売していることもあります。")
        for ch in item.get("nutrition_changes") or []:
            if ch.get("from_kcal") is not None and ch.get("to_kcal") is not None:
                notes.append(f"公式の栄養成分の値が{esc(ch['date'])}に更新されました（{ch['from_kcal']:g}kcal → {ch['to_kcal']:g}kcal）。")
            else:
                notes.append(f"公式の栄養成分の値が{esc(ch['date'])}に更新されました。")
        return "".join(f"<p class='note'>{n}</p>" for n in notes)
    if not item.get("launch_date"):
        origin = "公式サイトの掲載日" if listed_date(item) else "記録を始めた日"
        notes.append(f"発売日は不明のため、{origin}から表示しています。")
    if is_ended(item) and item.get("ended_basis") != "official_close_date":
        notes.append("店頭ではまだ販売していることもあります。")
    if chain == "doutor" and item.get("reservation"):
        for r in item["reservation"]:
            per = "／".join(f"{esc(p['label'])} {esc(p['value'])}" for p in r["periods"])
            notes.append(f"{esc(r['channel'])}：{per}")
    for s_ in item.get("seasons") or []:
        start = s_.get("launch_date") or (f"{s_['observed_start']}（記録開始日）" if s_.get("observed_start") else "開始日不明")
        notes.append(f"昨季の掲載：{esc(start)}〜{esc(s_.get('ended_observed_at') or '')}（終了日は{ENDED_NOTE}）")
    for ch in item.get("nutrition_changes") or []:
        if ch.get("from_kcal") is not None and ch.get("to_kcal") is not None:
            notes.append(f"公式の栄養成分の値が{esc(ch['date'])}に更新されました（{ch['from_kcal']:g}kcal → {ch['to_kcal']:g}kcal）。")
        else:
            notes.append(f"公式の栄養成分の値が{esc(ch['date'])}に更新されました。")
    return "".join(f"<p class='note'>{n}</p>" for n in notes)


def render_sources(item: dict) -> str:
    """公式ページ(とあればプレスリリース)へのリンクを、出典として出す。説明文は載せない。"""
    chain = item["chain"]
    chain_name = CHAIN_NAME.get(chain, chain)
    # リンクは商品ページに最も近い1つだけ(商品ページ > プレスリリース > 栄養ページ > チェーンの公式サイト)
    url = source_url(item)
    links = [link_html("公式ページを見る", url)] if url else []
    fetched = jp_date_jiten((item.get("first_seen_at") or "")[:10])
    head = f"出典：{esc(CHAIN_SOURCE.get(chain, chain_name + '公式サイト'))}（{esc(fetched)}時点）"
    return f"<p class='source'>{' ・ '.join([head] + links)}</p>"


def jp_date_jiten(d: str) -> str:
    """2026-10-27 -> 2026年10月27日 のゼロ埋めなし形(2026年1月5日)。"""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", d or "")
    return f"{m[1]}年{int(m[2])}月{int(m[3])}日" if m else (d or "")


def render_facts(item: dict) -> str:
    rows = [("販売期間", period_text(item, detailed=True))]
    # 終了日の公式発表が無い販売中の商品は、その旨を明記する(2026-12-04 オーナー決定。
    # 「○○ いつまで」という検索に、調べた結果を正直に答えるため)
    if not is_regular(item) and not is_ended(item) and not item.get("planned_end_text"):
        if item.get("chain") == "komeda":
            # コメダは公式のお知らせ本文に終了予定の発表があるが、既存商品は遡及収集
            # できないため終了情報を持たない。「発表が見当たりません」とは書かず、
            # 公式での確認を案内する(2026-12-04 オーナー判断)。今後の新商品で
            # planned_end_text が入れば、この行自体が出なくなる
            rows.append(("いつまで", "公式サイトでご確認ください"))
        else:
            rows.append(("いつまで", "公式発表が見当たりません"))
    if item.get("category"):
        rows.append(("カテゴリ", item["category"]))
    if item.get("stores_note"):
        rows.append(("取り扱い", item["stores_note"]))
    trs = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in rows)
    return f"<table class='facts'>{trs}</table>"


def render_item_page(item: dict, items: list[dict] | None = None) -> str:
    """items: サイト全体の商品(同名商品・関連商品のリンクに使う)。省略時はこの1件だけ。"""
    items = items or [item]
    chain_name = CHAIN_NAME.get(item["chain"], item["chain"])
    qualifiers = name_qualifiers(items)
    qualifier = qualifiers.get((item["chain"], str(item["product_id"])))
    same_name_html = render_same_name(item, items, qualifiers)
    related_items_html = render_related_items(item, items)

    reviews_html = ""
    reviews = item_reviews(item)
    if reviews:
        reviews_html = f"""<h2>ネタフルのレビュー</h2>
<div class="review-grid">
{chr(10).join(render_review_card(a) for a in reviews)}
</div>"""

    related_html = ""
    related = select_related_articles(item, ARTICLES_BY_ID)
    if related:
        label, related_articles_list = related
        related_html = f"""<h2>関連するネタフルの記事（{esc(label)}）</h2>
<div class="review-grid">
{chr(10).join(render_review_card(a) for a in related_articles_list)}
</div>"""

    # 直接のレビューもキーワードの関連記事も無い商品には、そのチェーンの最新レビューを出す
    # (どの商品ページからもネタフルへ行けるようにする。コンビニポチと同じ方針)
    if not reviews and not related:
        recent = latest_reviews(item["chain"], 4)
        if recent:
            related_html = f"""<h2>{esc(chain_name)}のネタフル最新レビュー</h2>
<div class="review-grid">
{chr(10).join(render_review_card(a) for a in recent)}
</div>"""

    nutrition_html = render_nutrition(item)
    allergen_html = render_allergens(item)
    history_html = render_price_history(item)
    has_extras = bool(item.get("nutrition") or item.get("allergens") or history_html)
    mid_ad = render_ad_slot() if has_extras else ""
    bottom_ad = "" if has_extras else render_ad_slot()

    price = fmt_price(item)
    price_html = esc(price) if price else "価格は公式サイトでご確認ください"
    price_note = ""
    if price and item.get("price_note"):
        price_note = f"<br><small>{esc(item['price_note'])}</small>"
    status_label = "販売終了（公式サイトの一覧から消えています）" if is_ended(item) else "販売中"
    kind = "定番" if is_regular(item) else item.get("limited_kind")
    kind_html = (f"<div class='tags'><span>{esc(kind)}</span><span>{esc(status_label.split('（')[0])}</span></div>"
                 if kind else "")
    relaunch = ""
    for r in item.get("relaunches") or []:
        relaunch += (f"<p class='note'>一度販売終了を確認した後（{esc(r.get('ended_observed_at') or '')}）、"
                     f"{esc(r.get('reappeared_at') or '')}に公式サイトの一覧へ再び登場しました。</p>")
    notes = render_notes(item) + relaunch
    h1_icon = icon_img(item, "cat-icon", 64)  # 一覧カードと同じアイコン。決まらない商品は「その他」
    notes_html = f"<h2>補足</h2>\n{notes}" if notes else ""
    body = f"""<nav class="crumbs"><a href="/">トップ</a> &gt; <a href="/chains/{esc(item['chain'])}/">{esc(chain_name)}</a></nav>
<div class="detail">
<div class="chain-badge" style="background:var(--{esc(item['chain'])})">{esc(chain_name)}</div>
<h1{' class="with-icon"' if h1_icon else ''}>{h1_icon}{('<span class="h1-text">' + esc(item['name']) + (' <span class="sub">（' + esc(qualifier) + '）</span>' if qualifier else '') + '</span>') if h1_icon else (esc(item['name']) + (' <span class="sub">（' + esc(qualifier) + '）</span>' if qualifier else ''))}</h1>
{kind_html}
<p class="price">{price_html}{price_note}</p>
{render_price_variants(item)}
{render_facts(item)}
{render_sources(item)}
{nutrition_html}
{allergen_html}
{history_html}
{mid_ad}
{reviews_html}
{related_html}
{same_name_html}
{related_items_html}
{notes_html}
{bottom_ad}
</div>"""
    canonical = CONFIG.get("site_url", "") + item_url(item)
    site_url = CONFIG.get("site_url", "")
    ld = breadcrumb_ld([("トップ", site_url), (chain_name, f"{site_url}chains/{item['chain']}/"),
                        (item["name"], canonical)])
    # 商品ページもトップと同じヘッダー下広告を出す(デザイン統一。2026-12-04オーナー決定)。
    # ヘッダー下の枠は page_shell が </header> 直後(=パンくずの上)に出す。本文中の1枠(mid/bottom)と合わせて2枠。
    return page_shell(seo_title(item, qualifier), seo_description(item, qualifier), body, canonical,
                      header_ad=True, extra_head=ld)


# AIの学習データ集め専用のクローラーは断る。商品説明は各社公式サイトからの引用なので、
# 引用元への配慮として学習用にまとめて持っていかれるのは避ける。
# 検索やAI検索の表示に使うクローラー(Googlebot, Bingbot, OAI-SearchBot, ChatGPT-User,
# PerplexityBot 等)は集客の入口なので止めない。
AI_TRAINING_BOTS = [
    "GPTBot", "CCBot", "Google-Extended", "Applebot-Extended", "anthropic-ai",
    "ClaudeBot", "Bytespider", "meta-externalagent", "cohere-training-data-crawler",
    "Diffbot", "Omgilibot",
]


def generate_robots() -> str:
    lines = [f"User-agent: {bot}" for bot in AI_TRAINING_BOTS]
    lines += ["Disallow: /", "", "User-agent: *", "Allow: /", "",
              f"Sitemap: {CONFIG.get('site_url', '')}sitemap.xml", ""]
    return "\n".join(lines)


def generate_sitemap(items: list[dict], months: list[str]) -> str:
    """lastmod は、そのページに載る商品のデータが実際に変わった日の最大値(毎日の生成日にはしない)。
    日付が取れないページは lastmod を付けない。"""
    site_url = CONFIG.get("site_url", "")
    ended = [it for it in items if is_ended(it)]
    urls: list[tuple[str, str | None]] = [
        (site_url, max_lastmod(items)),
        (site_url + "archive/", max_lastmod(ended)),
        (site_url + "chains/", max_lastmod(items)),
    ]
    if RANKING:
        urls.append((site_url + "ranking/", None))
    for c in CHAINS:
        urls.append((f"{site_url}chains/{c['slug']}/", max_lastmod([it for it in items if it["chain"] == c["slug"]])))
    for m in months:
        urls.append((f"{site_url}archive/{m}/", max_lastmod([it for it in ended if start_month(it) == m])))
    for it in items:
        urls.append((site_url + item_url(it), latest_change_date(it)))
    body = "\n".join(
        f"<url><loc>{esc(u)}</loc>" + (f"<lastmod>{d}</lastmod>" if d else "") + "</url>" for u, d in urls
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{body}
</urlset>
"""


def main() -> int:
    # 定番は、トップ・アーカイブ・チェーン別の季節限定の一覧には混ぜない。
    # チェーン別ページの「定番メニュー」の節・商品ページ・検索・サイトマップにだけ出す
    all_items = load_all_products()
    items = [it for it in all_items if not is_regular(it)]
    regular_items = [it for it in all_items if is_regular(it)]
    DOCS.mkdir(parents=True, exist_ok=True)

    # アクセスランキング。0件なら欄もページもリンクも出さない(前回のページが残っていれば消す)。
    # 対象は販売中の商品ページ(季節限定・定番。終了したメニューは落とす)
    ranking_entries, ranking_period = build_ranking(all_items)
    set_ranking(ranking_entries, ranking_period)
    if RANKING:
        (DOCS / "ranking").mkdir(parents=True, exist_ok=True)
        (DOCS / "ranking" / "index.html").write_text(render_ranking_page(), encoding="utf-8")
    elif (DOCS / "ranking").is_dir():
        shutil.rmtree(DOCS / "ranking")

    (DOCS / "index.html").write_text(render_top(items), encoding="utf-8")

    # アーカイブ: 終了した季節限定メニューを開始月ごとに。0件の月のページは作らない
    ended = ended_items(items)
    months = sorted({m for it in ended if (m := start_month(it))})
    (DOCS / "archive").mkdir(parents=True, exist_ok=True)
    (DOCS / "archive" / "index.html").write_text(render_archive_index(items), encoding="utf-8")
    for m in months:
        month_items = [it for it in ended if start_month(it) == m]
        mdir = DOCS / "archive" / m
        mdir.mkdir(parents=True, exist_ok=True)
        label = f"{m[:4]}年{int(m[5:7])}月に始まった季節限定メニュー"
        page = render_grid_page(
            label, f"{m[:4]}年{int(m[5:7])}月に販売が始まり、すでに終了した{CHAIN_LIST_TEXT}の季節限定メニュー一覧",
            month_items, CONFIG.get("site_url", "") + f"archive/{m}/", show_filters=True,
            extra_head=archive_month_breadcrumb_ld(m, label),
        )
        (mdir / "index.html").write_text(page, encoding="utf-8")
    stale_months = 0
    for mdir in (DOCS / "archive").iterdir():
        if mdir.is_dir() and mdir.name not in set(months):
            shutil.rmtree(mdir)
            stale_months += 1

    (DOCS / "chains").mkdir(parents=True, exist_ok=True)
    (DOCS / "chains" / "index.html").write_text(render_chains_top(), encoding="utf-8")
    for c in CHAINS:
        cdir = DOCS / "chains" / c["slug"]
        cdir.mkdir(parents=True, exist_ok=True)
        chain_items = sorted(
            [it for it in items if it["chain"] == c["slug"]],
            key=lambda it: effective_date(it) or "", reverse=True,
        )
        chain_title, chain_desc = chain_seo(c, chain_items)
        chain_url = CONFIG.get("site_url", "") + f"chains/{c['slug']}/"
        page = render_grid_page(
            f"{c['name']}の季節限定メニュー", chain_desc, chain_items, chain_url,
            review_chain=c["slug"], status_filter=True, default_status="all",
            empty_text="まだ記録がありません。",
            seo_title=chain_title,
            extra_head=breadcrumb_ld([("トップ", CONFIG.get("site_url", "")), (c["name"], chain_url)]),
            crumbs=[("トップ", CONFIG.get("site_url", "")), (c["name"], chain_url)],
            after_body=render_regular_section(c, [it for it in regular_items if it["chain"] == c["slug"]]),
        )
        (cdir / "index.html").write_text(page, encoding="utf-8")

    (DOCS / "items").mkdir(parents=True, exist_ok=True)
    for it in all_items:
        (DOCS / item_url(it)).write_text(render_item_page(it, all_items), encoding="utf-8")

    # 商品削除などで不要になった旧itemページ(オーファン)を掃除する
    valid_item_files = {(DOCS / item_url(it)).name for it in all_items}
    stale_items = 0
    for f in (DOCS / "items").glob("*.html"):
        if f.name not in valid_item_files:
            f.unlink()
            stale_items += 1

    (DOCS / "search-index.json").write_text(
        json.dumps(build_search_index(all_items), ensure_ascii=False), encoding="utf-8"
    )
    (DOCS / "sitemap.xml").write_text(generate_sitemap(all_items, months), encoding="utf-8")
    (DOCS / "robots.txt").write_text(generate_robots(), encoding="utf-8")
    (DOCS / "CNAME").write_text(
        CONFIG.get("site_url", "").replace("https://", "").strip("/") + "\n", encoding="utf-8"
    )
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")

    print(
        f"generated: index.html, {len(months)} archive months, {len(CHAINS)} chain pages, "
        f"{len(all_items)} item pages, sitemap.xml, search-index.json"
        + (f" / removed {stale_items} stale item pages" if stale_items else "")
        + (f" / removed {stale_months} stale archive dirs" if stale_months else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
