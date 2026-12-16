"""
Source Yoshitaka Amano (天野喜孝) HAND-PAINTED ORIGINAL artwork sold through
Art Vivant (アールビバン), on Mercari Japan, Yahoo Auctions (incl. Yahoo!フリマ)
and Rakuma.

Art Vivant sells far more prints than originals: 版画 / ジクレ / シルクスクリーン /
ミクスドメディア / シバクローム / 複製原画, usually numbered (63/100, ED121/300).
The originals are 桐オーダー (painted on kiri board to a customer's order),
キャンバス原画YYYYMMDD and 原画YYYY-NNN (paper drawings). On Art Vivant's
back label and 作品保証書 an original reads "ED/No: オリジナル".
Traps: オーダー版画 is a custom PRINT; スーパーオーダー listings can be 複写
(reproductions); 天野弓彦 is his son; cheap 肉筆/油彩 listings that say 模写 are copies.

Incremental, like the scanners: each search runs newest-first and stops once
it reaches listings already in data/amano_seen.json, so a daily run reads
only what's new (usually 1-2 pages per site). New listings that aren't
merch or title-obvious prints get their description read and scored.
Photos still need checking by hand for the Vivant label.

Output: data/amano_new_YYYY-MM-DD.json (new listings only); data/amano_seen.json
  --no-yahoo / --no-mercari  skip that site
The seen list starts from data/amano_original_search_results.json (the last
full scan, 2026-12-08).
"""

import re
import sys
import json
import time
import html as html_lib
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

if sys.platform == 'win32':
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

import requests
from playwright.sync_api import sync_playwright
from mercari_scraper import MercariSession
from yahoo_auctions_scraper import YahooAuctionsScraper, parse_search_page

OUT = 'data/amano_original_search_results.json'

# Yahoo blocked the user's home IP after ~290 requests in ~15 min (2026-12-08).
# Hard budget for one run, a gap between requests, and a full stop at the
# first page that isn't a normal results/item page (that's how the block starts).
YAHOO_MAX_REQUESTS = 50
YAHOO_GAP_S = 3.5


class YahooGate:
    def __init__(self, http):
        self.http, self.used, self.stopped, self._last = http, 0, False, 0.0

    def get(self, url):
        """Return the page text, or None once the budget is spent or Yahoo refused."""
        if self.stopped or self.used >= YAHOO_MAX_REQUESTS:
            if not self.stopped:
                print(f"  Yahoo budget of {YAHOO_MAX_REQUESTS} requests used; no more Yahoo this run")
            self.stopped = True
            return None
        wait = self._last + YAHOO_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.used += 1
        self._last = time.monotonic()
        try:
            r = self.http.get(url, timeout=20)
        except Exception as e:
            print(f"  Yahoo request failed ({e}); stopping all Yahoo requests")
            self.stopped = True
            return None
        if r.status_code >= 400 or 'currently unavailable' in r.text[:5000] or '__NEXT_DATA__' not in r.text:
            print(f"  Yahoo refused or changed (status {r.status_code}); stopping all Yahoo requests")
            self.stopped = True
            return None
        return r.text
SGD_TO_JPY = 116.8   # Mercari renders prices in SG$ for this client

TARGETED = [
    "天野喜孝 桐オーダー", "天野喜孝 桐 原画", "天野喜孝 オーダー原画", "天野喜孝 原画 アールビバン",
    "天野喜孝 肉筆", "天野喜孝 一点物", "天野喜孝 一点もの", "天野喜孝 スーパーオーダー",
    "天野喜孝 オリジナル 原画", "天野喜孝 キャンバス原画", "天野喜孝 キャンバス", "天野喜孝 手描き",
    "天野喜孝 原画", "天野喜孝 オーダー", "天野喜孝 オリジナル", "天野喜孝 水彩", "天野喜孝 ドローイング",
    "天野喜孝 アクリル画", "天野喜孝 桐", "天野喜孝 一点", "天野喜孝 作品保証書", "天野喜孝 絵画 アールビバン",
]

MERCH_RE = re.compile(
    r'画集|画集より|図録|ポストカード|ポスター|カレンダー|クリアファイル|ファイル|缶バッ|バッジ|ZIPPO|ジッポ|'
    r'ライター|パズル|Tシャツ|シャツ|ミラー|フィギュア|雑誌|小説|文庫|単行本|ムック|タロット|切手|テレカ|'
    r'テレホンカード|パンフ|チケット|アクスタ|キーホルダー|ストラップ|トレカ|カード|DVD|Blu-?ray|CD|LD|'
    r'サウンドトラック|攻略本|設定資料|アートブック|ART ?BOOK|COLLECTED PAINTINGS|手ぬぐい|扇子|'
    r'グラス|皿|マグ|ステッカー|シール|下敷き|色紙風|複製|プリント|印刷|付け下げ|着物|帯|浴衣|'
    r'ジグソー|ペーパー|ブック|BOOK|本$|漫画|コミック|ゲームソフト|PS[1-5]?|ファミコン|ゲームボーイ|'
    r'プレート|メタル|METAL|アクリルスタンド|タペストリー|クッション|ぬいぐるみ', re.I)
PRINT_TITLE_RE = re.compile(
    r'版画|ジクレ|ジークレー|シルクスクリーン|リトグラフ|ミクスドメディア|ミックスドメディア|シバクローム|'
    r'オーダー版画|エディション|セリグラフ|エッチング|木版|銅版|ED\s*\d|\bAP\b|'
    r'(?<![\d/])\d{1,3}\s*/\s*\d{2,4}(?![\d/])|限定\d+部|\d+部限定|\d+枚限定')
ORIGINAL_STRONG = ['桐オーダー', 'オーダー原画', '肉筆', 'キャンバス原画', 'スーパーオーダー', '手描き', '手書き',
                   '一点物', '一点もの', '1点物', '世界にひとつ', '世界に一つ', '直筆画', 'オリジナル作品']
AMANO_RE = re.compile(r'天野\s*喜孝|天野\s*嘉孝|AMANO|あまの\s*よしたか|アマノ', re.I)
VIVANT_RE = re.compile(r'アールビバン|アール・ビバン|ART\s*VIVANT|artvivant', re.I)
DESC_ORIGINAL_RE = re.compile(
    r'桐オーダー|オーダー原画|肉筆|キャンバス原画|原画\s*\d{4}|技法\s*[:：]?\s*(?:原画|オリジナル|その他|アクリル|水彩|墨)|'
    r'ED\s*/?\s*No\.?\s*[:：]?\s*オリジナル|手描き|手書き|一点物|一点もの|世界にひとつ|世界に一つ|ドローイング|'
    r'直筆画|紙・インク|ミクストメディア\s*\(原画\)')
DESC_PRINT_RE = re.compile(
    r'ジクレ|ジークレー|シルクスクリーン|リトグラフ|ミクスドメディア|ミックスドメディア|シバクローム|版画|'
    r'複製原画|複写|模写|オーダー版画|(?:ed|ED|Ed)\.?\s*[:：]?\s*\d+\s*/\s*\d+|(?<![\d/])\d{1,3}\s*/\s*\d{2,4}(?![\d/])|'
    r'限定\d+部|\d+部限定|\bAP\b|印刷|エディション')
UA = YahooAuctionsScraper.USER_AGENT
# Incremental runs: every listing ever read goes into SEEN_FILE; each search
# walks newest-first and stops after STOP_AFTER_SEEN already-seen listings in a row.
SEEN_FILE = 'data/amano_seen.json'
STOP_AFTER_SEEN = 5
YAHOO_MAX_PAGES = 3      # 100 per page
RAKUMA_MAX_PAGES = 15    # 40 per page
RAKUMA_GAP_S = 2
MERCARI_GAP_S = 4


def entry(platform, iid, title, price_jpy, link, q, **extra):
    return {'platform': platform, 'id': iid, 'title': title, 'price_jpy': price_jpy,
            'link': link, 'queries': [q], **extra}


def add(found, e):
    k = e['link']
    if k in found:
        if e['queries'][0] not in found[k]['queries']:
            found[k]['queries'].append(e['queries'][0])
    else:
        found[k] = e


# --------------------------------------------------------------------------- search

class SeenWalk:
    """Newest-first walk that stops once it reaches listings already seen.

    Same idea as the scanners' early-terminate on the first seen listing,
    with a little slack (STOP_AFTER_SEEN in a row) for the odd promoted or
    re-sorted item. A walk that never reaches seen listings is capped by
    its max_pages (first run, or after a long gap).
    """

    def __init__(self, seen):
        self.seen, self.run = seen, 0

    def take(self, found, e) -> bool:
        """Record one listing; return False when the walk should stop."""
        if e['link'] in self.seen:
            self.run += 1
            return self.run < STOP_AFTER_SEEN
        self.run = 0
        add(found, e)
        return True


def search_yahoo(found, gate, seen):
    # One newest-first search for 天野喜孝 covers every targeted query (they
    # were all subsets of it). Usually one request a day; gated either way.
    q, n = '天野喜孝', 0
    walk = SeenWalk(seen)
    for page in range(YAHOO_MAX_PAGES):
        b = 1 + page * 100
        url = (f"https://auctions.yahoo.co.jp/search/search?p={quote(q)}&va={quote(q)}"
               f"&exflg=1&b={b}&n=100&s1=new&o1=d")
        text = gate.get(url)
        if text is None:
            break
        items = parse_search_page(text)
        if items is None:
            print(f"  Yahoo b={b}: page not understood; stopping all Yahoo requests")
            gate.stopped = True
            break
        going = True
        for it in items:
            price = it['price'] or it['buy_now_price']
            going = walk.take(found, entry('YahooFlea' if it['is_fleamarket'] else 'Yahoo', it['id'],
                                           it['title'], price, it['link'], q, bids=it['bids'],
                                           ends=it['end_time'], buy_now=it['buy_now_price']))
            n += 1
            if not going:
                break
        if not going or len(items) < 100:
            break
    print(f"  Yahoo {q}: read {n}, reached seen listings: {walk.run >= STOP_AFTER_SEEN}")


def search_mercari(found, seen):
    base = "https://jp.mercari.com/search?keyword={kw}&status=on_sale&order=desc&sort=created_time"
    walks = [(base.format(kw=quote('天野喜孝')) + '&category_id=84', 'art category', 10),
             (base.format(kw=quote('天野喜孝')) + '&price_min=50000', '>=¥50k', 10)]
    # Targeted queries catch pieces filed outside the art category and under ¥50k.
    walks += [(base.format(kw=quote(q)), q, 2) for q in TARGETED]
    loads = 0
    with sync_playwright() as p:
        ms = MercariSession(p)
        try:
            for url, label, max_pages in walks:
                walk, n, going = SeenWalk(seen), 0, True
                for page in range(max_pages):
                    u = url + (f'&page_token=v1:{page}' if page else '')
                    listings = ms.search(url=u, attempts=2)  # retries a blank page once
                    loads += 1
                    time.sleep(MERCARI_GAP_S)
                    if not listings:
                        break
                    for l in listings:
                        iid = l['item_id'].replace('mercari-', '')
                        price = round(l['price'] * SGD_TO_JPY, -3) if l.get('price') else None
                        going = walk.take(found, entry('Mercari', iid, l.get('title', ''), price,
                                                       f'https://jp.mercari.com/item/{iid}', label))
                        n += 1
                        if not going:
                            break
                    if not going:
                        break
                print(f"  Mercari {label}: read {n}")
        finally:
            ms.close()
    print(f"  Mercari search page loads: {loads}")


def search_rakuma(found, seen):
    s = requests.Session()
    s.headers.update({'User-Agent': UA, 'Accept-Language': 'ja'})
    anchor = re.compile(r'<a href="https://item\.fril\.jp/([0-9a-f]+)" class="link_search_image"(.*?)>', re.S)
    q, n = '天野喜孝', 0
    walk = SeenWalk(seen)
    for page in range(1, RAKUMA_MAX_PAGES + 1):
        url = (f"https://fril.jp/s?query={quote(q)}&transaction=selling"
               f"&sort=created_at&order=desc&page={page}")
        try:
            t = s.get(url, timeout=20).text
        except Exception as e:
            print(f"  Rakuma error: {e}")
            break
        hits = anchor.findall(t)
        going = True
        for iid, attrs in hits:
            name = re.search(r'data-rat-item_name="([^"]*)"', attrs)
            price = re.search(r'data-rat-price="(\d+)"', attrs)
            going = walk.take(found, entry('Rakuma', iid, html_lib.unescape(name.group(1)) if name else iid,
                                           float(price.group(1)) if price else None,
                                           f'https://item.fril.jp/{iid}', q))
            n += 1
            if not going:
                break
        time.sleep(RAKUMA_GAP_S)
        if not going or len(hits) < 40:
            break
    print(f"  Rakuma {q}: read {n}, reached seen listings: {walk.run >= STOP_AFTER_SEEN}")


# --------------------------------------------------------------------------- filter + details

def title_verdict(e):
    t = e['title']
    if not AMANO_RE.search(t) and not any(w in t for w in ORIGINAL_STRONG):
        return 'not-amano'
    if '天野弓彦' in t and '天野喜孝' not in t.replace('父・天野喜孝', ''):
        return 'son'
    strong = any(w in t for w in ORIGINAL_STRONG)
    if MERCH_RE.search(t) and not strong:
        return 'merch'
    if PRINT_TITLE_RE.search(t) and not strong:
        return 'print'
    if e['platform'] in ('Mercari', 'Rakuma') and e['price_jpy'] is not None and e['price_jpy'] < 10000:
        return 'cheap'
    return 'check'


def fetch_descriptions(cands, gate, cache):
    rak = requests.Session()
    rak.headers.update({'User-Agent': UA, 'Accept-Language': 'ja'})
    need_browser = [c for c in cands if c['platform'] in ('Mercari', 'YahooFlea')
                    and c['link'] not in cache]
    for c in cands:
        if c['link'] in cache:
            c['description'] = cache[c['link']]
            continue
        try:
            if c['platform'] == 'Yahoo':
                # Only titles that already look like an original are worth a
                # Yahoo item request; everything else waits for a later run.
                if not any(w in c['title'] for w in ORIGINAL_STRONG + ['原画', 'オリジナル', '桐']):
                    c['description'] = ''
                    c['skipped'] = 'yahoo budget: title not original-looking'
                    continue
                h = gate.get(c['link'])
                if h is None:
                    c['description'] = ''
                    c['skipped'] = 'yahoo budget/refused'
                    continue
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
                item = json.loads(m.group(1))['props']['pageProps']['initialState']['item']['detail']['item']
                d = re.sub(r'<[^>]+>', ' ', item.get('descriptionHtml') or '')
                c['description'] = html_lib.unescape(re.sub(r'[ \t　]+', ' ', d))[:5000]
            elif c['platform'] == 'Rakuma':
                h = rak.get(c['link'], timeout=20).text
                m = re.search(r'item__description__line-limited">\s*<span[^>]*>(.*?)</span>', h, re.S)
                d = re.sub(r'<br\s*/?>', '\n', m.group(1)) if m else ''
                c['description'] = html_lib.unescape(re.sub(r'<[^>]+>', '', d))[:5000]
                time.sleep(0.4)
        except Exception as e:
            c['description'] = ''
            c['error'] = str(e)[:120]
    if need_browser:
        print(f"  Fetching {len(need_browser)} descriptions in a browser...")
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True, args=['--disable-blink-features=AutomationControlled'])
            pg = b.new_context(user_agent=UA, locale='ja-JP').new_page()
            for c in need_browser:
                try:
                    pg.goto(c['link'], timeout=45000, wait_until='domcontentloaded')
                    if c['platform'] == 'Mercari':
                        pg.wait_for_selector('[data-testid="description"], pre', timeout=15000)
                        pg.wait_for_timeout(600)
                        el = pg.query_selector('[data-testid="description"]') or pg.query_selector('pre')
                        c['description'] = (el.inner_text() if el else '')[:5000]
                    else:
                        pg.wait_for_timeout(3000)
                        body = pg.inner_text('body')
                        i = body.find('商品説明')
                        c['description'] = body[i:i + 5000] if i >= 0 else body[:5000]
                except Exception as e:
                    c['description'] = ''
                    c['error'] = str(e)[:120]
            b.close()


def score(c):
    text = c['title'] + '\n' + c.get('description', '')
    orig = sorted(set(DESC_ORIGINAL_RE.findall(text)))
    prnt = sorted(set(DESC_PRINT_RE.findall(text)))
    vivant = bool(VIVANT_RE.search(text))
    s = 3 * len(orig) - 2 * len(prnt) + (3 if vivant else 0)
    if re.search(r'模写|複写|複製原画|オーダー版画', text):
        s -= 8
    c.update(score=s, orig_hits=orig, print_hits=prnt, vivant=vivant)


def load_seen() -> set:
    if Path(SEEN_FILE).exists():
        return set(json.load(open(SEEN_FILE, encoding='utf-8'))['seen'])
    # First incremental run: everything the last full scan read counts as seen.
    seen = set()
    if Path(OUT).exists():
        prev = json.load(open(OUT, encoding='utf-8'))
        for c in prev.get('candidates', []) + prev.get('dropped', []) + prev.get('dropped_prints', []):
            seen.add(c['link'])
    print(f"  Seen list started from {OUT}: {len(seen)} listings")
    return seen


def main():
    t0 = time.monotonic()
    seen = load_seen()
    if not seen:
        print("No seen list yet: this run walks up to each search's page cap.")

    # No warm-up request: it would spend one of the Yahoo budget's requests.
    gate = YahooGate(YahooAuctionsScraper().http)
    found = {}
    if '--no-mercari' not in sys.argv:
        search_mercari(found, seen)
    if '--no-yahoo' not in sys.argv:
        search_yahoo(found, gate, seen)
    search_rakuma(found, seen)

    for c in found.values():
        c['verdict'] = title_verdict(c)
    from collections import Counter
    print(f"\nNew listings: {len(found)}  " + str(Counter(c['verdict'] for c in found.values())))
    cands = [c for c in found.values() if c['verdict'] == 'check']
    fetch_descriptions(cands, gate, {})
    print(f"  Yahoo requests this run: {gate.used}/{YAHOO_MAX_REQUESTS}"
          f"{' (stopped early)' if gate.stopped else ''}")
    for c in cands:
        score(c)
    cands.sort(key=lambda c: -c['score'])

    Path('data').mkdir(exist_ok=True)
    out = f"data/amano_new_{datetime.now():%Y-%m-%d}.json"
    with open(out, 'w', encoding='utf-8') as f:
        json.dump({'search_date': datetime.now().isoformat(), 'candidates': cands,
                   'dropped': [c for c in found.values() if c['verdict'] != 'check']},
                  f, ensure_ascii=False, indent=1)
    # Only now mark them seen, so a crashed run doesn't hide listings.
    seen |= set(found)
    with open(SEEN_FILE, 'w', encoding='utf-8') as f:
        json.dump({'updated': datetime.now().isoformat(), 'seen': sorted(seen)}, f)

    print(f"\nNew candidates (title not obviously a print or merch):")
    for c in cands:
        print(f"  [{c['score']:>3}] {c['platform']:9} ¥{(c['price_jpy'] or 0):>12,.0f}  "
              f"{c['title'][:60]}  {c['link']}")
    print(f"\nSaved {out}; seen list now {len(seen)} in {(time.monotonic() - t0) / 60:.1f} min")


if __name__ == '__main__':
    main()
