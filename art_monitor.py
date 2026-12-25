#!/usr/bin/env python3
"""
Art Scanner: new listings of original art on Mercari JP, Yahoo Auctions JP
(incl. Yahoo!フリマ) and Rakuma, posted to their own Telegram chat/thread.

Tracks
  - amano: Yoshitaka Amano originals (桐オーダー, キャンバス原画, 原画...), using
    the title rules of search_amano_original.py. Prints, merch and cards are dropped.
  - dbz / bleach / naruto / onepiece / hxh: production art (セル画, 原画, 動画, 修正,
    レイアウト, 絵コンテ, 背景画). Reproductions, artbooks and fan art are dropped,
    and so are the later series: Dragon Ball GT / Super / Kai / Daima,
    and Naruto Shippuden / Boruto. All of Bleach (incl. TYBW) and One Piece.

  - struzan: Drew Struzan originals. Prints, posters and books are dropped. When the
    title doesn't settle it, the description is read; a pricey listing that is
    still unclear is posted as "not confirmed".

Alerts go to ART_TELEGRAM_CHAT_ID (and ART_TELEGRAM_THREAD_ID, a forum topic,
if set), sent by ART_TELEGRAM_BOT_TOKEN or, failing that, the manga bot.
State: data/art_seen_listings.json ({"seen": {link: iso time}}), merged by
merge_state.py in the workflow. The first run posts at most FIRST_RUN_CAP
listings per track and marks the rest seen.

  python art_monitor.py            loop for ART_LOOP_BUDGET seconds
  python art_monitor.py --once     one pass
  python art_monitor.py --dry-run  one pass, print alerts instead of sending, no state written
  --only=struzan                   run just one track
  --no-mercari / --no-yahoo / --no-rakuma  skip that site (local tests: spare the home IP)
"""

import html
import json
import logging
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

from mercari_scraper import MercariSession
from yahoo_auctions_scraper import YahooAuctionsScraper, parse_search_page
import search_amano_original as amano

load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger('art')

STATE_FILE = Path('data/art_seen_listings.json')
CLEANUP_DAYS = 30
FIRST_RUN_CAP = 25
GAP_S = {'Mercari': 4, 'Yahoo': float(os.getenv('ART_YAHOO_GAP', '6')), 'Rakuma': 2}
UA = YahooAuctionsScraper.USER_AGENT

# --------------------------------------------------------------------------- what to look for

PROD_TERMS = ['セル画', '原画', '動画']
PROD_RE = re.compile(
    r'セル画|生セル|セル\s*\d+\s*枚|原画(?!集|展|美術館|ポスター)|原動画|動画用紙|動画\s*\d+\s*枚|動画\s*セット|'
    r'作監|修正原画|修正画|レイアウト|絵コンテ|背景画|背景美術|タイムシート')
# Reproductions, books, goods and fan drawings.
JUNK_RE = re.compile(
    r'複製|コピー|レプリカ|模写|トレース|ファンアート|手描きイラスト|手書きイラスト|オリジナルイラスト|'
    r'イラスト依頼|アナログイラスト|原画集|原画展|画集|ポスター|カード|クリアファイル|ステッカー|シール|'
    r'下敷き|キーホルダー|アクリル|アクスタ|フィギュア|DVD|Blu-?ray|ブルーレイ|プリント|印刷|版画|ジクレ|'
    r'ポストカード|タペストリー|復刻|ART\s*BOOK|アートブック|ムック|雑誌|単行本|コミック|缶バッ|Tシャツ|'
    r'セル画風|風セル|色紙|設定資料集|ジグソー|パズル|カレンダー|ゲーム|一番くじ|原画アート|メモリアル原画|'
    r'名場面原画|モ写|ビジュアルシート', re.I)

SERIES = {
    'dbz': {
        'label': 'Dragon Ball / DBZ', 'emoji': '🐉', 'query': 'ドラゴンボール',
        'match': re.compile(r'ドラゴンボール|DRAGON\s*BALL|ＤＲＡＧＯＮ|DBZ|ＤＢＺ', re.I),
        'exclude': re.compile(
            r'GT|ＧＴ|ドラゴンボール\s*超|ドラゴンボール\s*スーパー|DB\s*超|ドラゴンボール\s*改|ダイマ|DAIMA|'
            r'ヒーローズ|HEROES|超ブロリー|スーパーヒーロー|SUPER\s*HERO|神と神|復活の|レジェンズ|'
            r'ゼノバース|ファイターズ|スパーキング|ドッカン', re.I),
    },
    'bleach': {
        'label': 'BLEACH', 'emoji': '⚔️', 'query': 'BLEACH',
        'match': re.compile(r'BLEACH|ＢＬＥＡＣＨ|ブリーチ', re.I),
        'exclude': None,   # TYBW included (user, 2026-12-16)
    },
    'naruto': {
        'label': 'NARUTO', 'emoji': '🍥', 'query': 'NARUTO',
        'match': re.compile(r'NARUTO|ＮＡＲＵＴＯ|ナルト', re.I),
        'exclude': re.compile(r'疾風伝|シッピューデン|SHIPPUDEN|BORUTO|ボルト|THE\s*LAST|ザ・?ラスト|'
                              r'NEXT\s*GENERATIONS', re.I),
    },
    'onepiece': {
        'label': 'ONE PIECE', 'emoji': '🏴‍☠️', 'query': 'ワンピース',
        'match': re.compile(r'ワンピース|ONE\s*PIECE|ＯＮＥ\s*ＰＩＥＣＥ', re.I),
        'exclude': None,   # all eras included (user, 2026-12-16)
    },
    'hxh': {
        # Both anime: 1999 Nippon Animation (cels) and 2011 Madhouse (genga/douga).
        'label': 'HUNTER×HUNTER', 'emoji': '🃏', 'query': ['ハンターハンター', 'HUNTER×HUNTER'],
        'match': re.compile(r'HUNTER\s*[×xXＸ✕]\s*HUNTER|ＨＵＮＴＥＲ\s*[×ｘＸ]\s*ＨＵＮＴＥＲ|'
                            r'ハンター\s*[×xＸ]?\s*ハンター|\bHxH\b', re.I),
        'exclude': None,
    },
}
AMANO_HINT_RE = re.compile(r'原画(?!展|集)|オリジナル|桐|キャンバス|アールビバン|一点|肉筆|手描き|手書き|水彩|'
                           r'ドローイング|アクリル画|オーダー(?!版画)')
# Cards, slabs and event goods that slip past the Amano merch rules.
AMANO_JUNK_RE = re.compile(r'OP\d{2}-|箔押し|パラレル|\bSEC\b|SEC-P|ARS\s*\d|PSA|BGS|CGC|入場券|チケット|'
                           r'非売品|トレカ|TCG', re.I)
EPISODE_RE = re.compile(r'(?:第|EP\.?\s*|#)(\d{1,4})\s*話?|(\d{1,4})\s*話', re.I)


# Drew Struzan. Sellers write ストルーザン / ストゥルーザン / ストゥルザン, or only ドゥルー
# (as on Nature Boy's labels). Nature Boy originals: certificate Medium "ORIGINAL",
# edition fields blank, label title ending (原画).
# Yahoo matches the spelling literally, so the run-together form needs its own search.
STRUZAN_QUERIES = ['Drew Struzan', 'ドリュー・ストルーザン', 'ドゥルー・ストゥルーザン', 'ドゥルーストゥルーザン']
STRUZAN_RE = re.compile(r'スト[ゥウ]?ル[ー\-]?ザン|STRUZAN', re.I)
STRUZAN_FIRST_RE = re.compile(r'ドゥルー(?![ァ-ヴー・])')
STRUZAN_ORIG_RE = re.compile(
    r'(?<!複製)(?<!複製・)原画(?!集|展|アート)|[一1]点(?:もの|物)|肉筆|ドローイング|スケッチ|鉛筆画|直筆画|'
    r'ORIGINAL\s*(?:ART(?!\s*PRINT)|DRAWING|PAINTING|SKETCH)|Medium\s*[:：]?\s*ORIGINAL', re.I)
STRUZAN_PRINT_RE = re.compile(
    r'版画|複製|ジ[ークグ]*[クグ]レ|GICLEE|シルクスクリーン|セリグラフ|リトグラフ|LITHOGRAPH|SERIGRAPH|'
    r'レプリカ|プリント|印刷|エディション|\bED\b|(?<![\d/])\d{1,4}\s*/\s*\d{2,4}(?![\d/])|'
    r'限定\s*\d+\s*[枚部]|\d+\s*[枚部]\s*限定|世界で\s*\d+\s*枚', re.I)
STRUZAN_MERCH_RE = re.compile(
    r'画集|アート集|アートブック|ART\s*BOOK|THE\s*ART\s*OF|MOVIE\s*POSTERS|WORKS|ワークス|OEUVRE|図録|洋書|大型本|絵本|'
    r'初版|コミック|小説|雑誌|SHOWCASE|カード|切手|しおり|看板|チラシ|パンフ|フィギュア|DVD|Blu-?ray|'
    r'Tシャツ|パズル|カレンダー|皿|プレート', re.I)
STRUZAN_MIN = {'¥': 40000, '$': 300}   # below this an unclear listing isn't worth an alert


def struzan_verdict(title, desc=None, price_ok=True) -> str | None:
    """'original', 'unclear' (description needed, or still unsettled) or None."""
    t = unicodedata.normalize('NFKC', title)
    if not STRUZAN_RE.search(t) and not (STRUZAN_FIRST_RE.search(t) and re.search(r'原画|絵画', t)):
        return None
    if STRUZAN_PRINT_RE.search(t) or STRUZAN_MERCH_RE.search(t):
        return None
    if STRUZAN_ORIG_RE.search(t):       # before ポスター: "ポスター原画" is the poster's artwork
        return 'original'
    if 'ポスター' in t or re.search(r'POSTER', t, re.I) or not price_ok:
        return None
    if desc:
        d = unicodedata.normalize('NFKC', desc)
        if STRUZAN_PRINT_RE.search(re.sub(r'(?:版画|複製|プリント|印刷)(?:物|品)?(?:では|じゃ)(?:ありません|ない|なく)', '', d)):
            return None
        if STRUZAN_ORIG_RE.search(d):
            return 'original'
    return 'unclear'


def struzan_price_ok(e) -> bool:
    if e.get('price_jpy'):
        return e['price_jpy'] >= STRUZAN_MIN['¥']
    return not e.get('price_raw') or e['price_raw'] >= STRUZAN_MIN['$']


def read_description(e) -> str:
    try:
        if e['platform'] == 'Yahoo':
            r = requests.get(e['link'], headers={'User-Agent': UA, 'Accept-Language': 'ja'}, timeout=25)
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
            item = json.loads(m.group(1))['props']['pageProps']['initialState']['item']['detail']['item']
            time.sleep(GAP_S['Yahoo'])
            return html.unescape(re.sub(r'<[^>]+>', ' ', item.get('descriptionHtml') or ''))
        c = dict(e)
        amano.fetch_descriptions([c], None, {})
        return c.get('description', '')[:1500]   # a flea page goes on into related items
    except Exception as ex:
        log.warning(f"Description of {e['link']} not read: {ex}")
        return ''


def classify(e) -> str | None:
    """Return the track a listing belongs to, or None to skip it."""
    t = e['title']
    if e['track'] == 'struzan':
        ok = struzan_price_ok(e)
        v = struzan_verdict(t, price_ok=ok)
        if v == 'unclear':
            v = struzan_verdict(t, read_description(e), ok)
        e['unconfirmed'] = v == 'unclear'
        return 'struzan' if v else None
    if e['track'] == 'amano':
        if amano.title_verdict({'title': t, 'platform': e['platform'], 'price_jpy': e.get('price_jpy')}) != 'check':
            return None
        if AMANO_JUNK_RE.search(t):
            return None
        if AMANO_HINT_RE.search(t) or e.get('pricey'):
            return 'amano'
        return None
    s = SERIES[e['track']]
    if not s['match'].search(t) or not PROD_RE.search(t):
        return None
    if JUNK_RE.search(t) or (s['exclude'] and s['exclude'].search(t)):
        return None
    ep = EPISODE_RE.search(t)
    if ep and s.get('max_episode') and int(ep.group(1) or ep.group(2)) > s['max_episode']:
        return None
    return e['track']


# --------------------------------------------------------------------------- searches

def queries(s):
    return s['query'] if isinstance(s['query'], list) else [s['query']]


def searches():
    """(platform, track, url, extra) for one pass."""
    out = []
    mer = 'https://jp.mercari.com/search?keyword={}&status=on_sale&order=desc&sort=created_time'
    out += [('Mercari', 'amano', mer.format(quote('天野喜孝')) + '&category_id=84', {}),
            ('Mercari', 'amano', mer.format(quote('天野喜孝')) + '&price_min=50000', {'pricey': True}),
            ('Mercari', 'amano', mer.format(quote('天野喜孝 原画')), {}),
            ('Mercari', 'amano', mer.format(quote('天野喜孝 オーダー')), {})]
    for key, s in SERIES.items():
        for term in PROD_TERMS:
            for q in queries(s):
                out.append(('Mercari', key, mer.format(quote(f"{q} {term}")), {}))
    for q in STRUZAN_QUERIES + ['ドゥルー 原画']:
        out.append(('Mercari', 'struzan', mer.format(quote(q)), {}))
    ya = 'https://auctions.yahoo.co.jp/search/search?p={}&va={}&exflg=1&n=100&s1=new&o1=d'
    out.append(('Yahoo', 'amano', ya.format(quote('天野喜孝'), quote('天野喜孝')), {}))
    for key, s in SERIES.items():
        for term in PROD_TERMS:
            for base in queries(s):
                q = f"{base} {term}"
                out.append(('Yahoo', key, ya.format(quote(q), quote(q)), {}))
    for q in STRUZAN_QUERIES:
        out.append(('Yahoo', 'struzan', ya.format(quote(q), quote(q)), {}))
    ra = 'https://fril.jp/s?query={}&transaction=selling&sort=created_at&order=desc'
    out.append(('Rakuma', 'amano', ra.format(quote('天野喜孝')), {}))
    for key, s in SERIES.items():
        for term in ('セル画', '原画'):
            for q in queries(s):
                out.append(('Rakuma', key, ra.format(quote(f"{q} {term}")), {}))
    for q in STRUZAN_QUERIES:
        out.append(('Rakuma', 'struzan', ra.format(quote(q)), {}))
    only = [a.split('=', 1)[1] for a in sys.argv if a.startswith('--only=')]
    return [j for j in out if not only or j[1] in only]


def mercari_pass(jobs):
    found = []
    with sync_playwright() as p:
        ms = MercariSession(p)
        try:
            for _, track, url, extra in jobs:
                try:
                    listings = ms.search(url=url, attempts=2)
                except Exception as ex:
                    log.warning(f"Mercari {url}: {ex}")
                    listings = []
                for l in listings:
                    iid = l['item_id'].replace('mercari-', '')
                    yen = l['price'] if l.get('currency') == '¥' else None
                    found.append({'platform': 'Mercari', 'track': track, 'title': l.get('title', ''),
                                  'price_jpy': yen, 'price_raw': l.get('price'), 'currency': l.get('currency'),
                                  'link': f'https://jp.mercari.com/item/{iid}', **extra})
                time.sleep(GAP_S['Mercari'])
        finally:
            ms.close()
    return found


def yahoo_pass(jobs):
    found, y = [], YahooAuctionsScraper()
    y._warm_up()   # cookie-less searches get "related items" instead of matches
    for _, track, url, extra in jobs:
        try:
            r = y.http.get(url, timeout=25)
            items = parse_search_page(r.text) if r.status_code < 400 else None
        except Exception as ex:
            log.warning(f"Yahoo {url}: {ex}")
            items = None
        if items is None:
            log.warning(f"Yahoo page not understood ({url[:90]}); skipping the rest of Yahoo this pass")
            break
        for it in items:
            found.append({'platform': 'YahooFlea' if it['is_fleamarket'] else 'Yahoo', 'track': track,
                          'title': it['title'], 'price_jpy': it['price'] or it['buy_now_price'],
                          'bids': it['bids'], 'ends': it['end_time'], 'link': it['link'],
                          'image_url': it.get('image_url'), **extra})
        time.sleep(GAP_S['Yahoo'])
    return found


def rakuma_pass(jobs):
    found, s = [], requests.Session()
    s.headers.update({'User-Agent': UA, 'Accept-Language': 'ja'})
    anchor = re.compile(r'<a href="https://item\.fril\.jp/([0-9a-f]+)" class="link_search_image"(.*?)>', re.S)
    for _, track, url, extra in jobs:
        try:
            t = s.get(url, timeout=20).text
        except Exception as ex:
            log.warning(f"Rakuma {url}: {ex}")
            continue
        for iid, attrs in anchor.findall(t):
            name = re.search(r'data-rat-item_name="([^"]*)"', attrs)
            price = re.search(r'data-rat-price="(\d+)"', attrs)
            found.append({'platform': 'Rakuma', 'track': track,
                          'title': html.unescape(name.group(1)) if name else iid,
                          'price_jpy': float(price.group(1)) if price else None,
                          'link': f'https://item.fril.jp/{iid}', **extra})
        time.sleep(GAP_S['Rakuma'])
    return found


# --------------------------------------------------------------------------- state + telegram

class State:
    def __init__(self):
        self.first_run = not STATE_FILE.exists()
        self.data = {'seen': {}}
        if not self.first_run:
            try:
                self.data = json.loads(STATE_FILE.read_text(encoding='utf-8'))
            except Exception as ex:
                log.error(f"State unreadable ({ex}); starting empty but NOT as a first run")
        self.data.setdefault('seen', {})
        self.data.setdefault('tracks', [])

    def is_new(self, link):
        return link not in self.data['seen']

    def mark(self, link):
        self.data['seen'][link] = datetime.now().isoformat()

    def save(self):
        cutoff = (datetime.now() - timedelta(days=CLEANUP_DAYS)).isoformat()
        self.data['seen'] = {k: v for k, v in self.data['seen'].items() if v > cutoff}
        self.data['last_check'] = datetime.now().isoformat()
        STATE_FILE.parent.mkdir(exist_ok=True)
        tmp = STATE_FILE.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.data, indent=2), encoding='utf-8')
        tmp.replace(STATE_FILE)


def fetch_image(url):
    """The picture's bytes, or None. Yahoo only: Telegram shows no link preview for
    its listings, so the thumbnail from the search results is uploaded instead."""
    try:
        r = requests.get(url, headers={'User-Agent': UA}, timeout=15)
        if r.status_code == 200 and r.headers.get('content-type', '').startswith('image/') and r.content:
            return r.content
        log.warning(f"Thumbnail {r.status_code} {r.headers.get('content-type')}: {url[:120]}")
    except requests.RequestException as ex:
        log.warning(f"Thumbnail failed: {ex}")
    return None


class Telegram:
    def __init__(self, dry_run=False):
        self.token = os.getenv('ART_TELEGRAM_BOT_TOKEN') or os.getenv('WSJ_TELEGRAM_BOT_TOKEN', '')
        self.chat = os.getenv('ART_TELEGRAM_CHAT_ID', '')
        self.thread = os.getenv('ART_TELEGRAM_THREAD_ID', '')
        self.dry_run = dry_run
        if not dry_run and not (self.token and self.chat):
            log.warning("ART_TELEGRAM_CHAT_ID / bot token not set: alerts are only logged")

    def send(self, text, image_url=None):
        if self.dry_run or not (self.token and self.chat):
            print('ALERT >>', re.sub(r'<[^>]+>', '', text).replace('\n', ' | '),
                  f'| [photo] {image_url}' if image_url else '')
            return True
        photo = fetch_image(image_url) if image_url else None
        payload = {'chat_id': self.chat, 'parse_mode': 'HTML'}
        if self.thread:
            payload['message_thread_id'] = int(self.thread)
        for attempt in range(3):
            try:
                api = f'https://api.telegram.org/bot{self.token}'
                if photo:
                    r = requests.post(f'{api}/sendPhoto', data={**payload, 'caption': text},
                                      files={'photo': ('photo.jpg', photo)}, timeout=30)
                else:
                    r = requests.post(f'{api}/sendMessage', json={**payload, 'text': text}, timeout=15)
                if r.status_code == 200:
                    return True
                if r.status_code == 429:
                    time.sleep(int(r.json().get('parameters', {}).get('retry_after', 5)) + 1)
                    continue
                log.error(f"Telegram {r.status_code}: {r.text[:200]}")
                if photo:
                    photo = None          # picture refused: send the alert as text
                    continue
                return False
            except requests.RequestException as ex:
                log.error(f"Telegram send failed: {ex}")
                time.sleep(2)
        return False


def fmt(e):
    track = e['track']
    head = ('🎨 <b>Amano original?</b>' if track == 'amano'
            else '🎬 <b>Drew Struzan: not confirmed as an original</b>' if e.get('unconfirmed')
            else '🎬 <b>Drew Struzan original?</b>' if track == 'struzan'
            else f"{SERIES[track]['emoji']} <b>{SERIES[track]['label']} production art</b>")
    if e.get('price_jpy'):
        price = f"¥{e['price_jpy']:,.0f}"
    elif e.get('price_raw'):
        price = f"{e.get('currency') or '$'}{e['price_raw']:,.0f}"
    else:
        price = 'price not shown'
    extra = ''
    if e['platform'] == 'Yahoo':
        extra = f" · {e.get('bids') or 0} bids"
        if e.get('ends'):
            extra += f" · ends {str(e['ends'])[5:16].replace('T', ' ')} JST"
    return (f"{head} [{e['platform']}]\n{html.escape(e['title'])}\n💴 {price}{extra}\n"
            f"🔗 <a href=\"{e['link']}\">Open listing</a>")


# --------------------------------------------------------------------------- run

def one_pass(state, tg, first_run):
    jobs = searches()
    found = []
    for name, fn in (('Mercari', mercari_pass), ('Yahoo', yahoo_pass), ('Rakuma', rakuma_pass)):
        if f'--no-{name.lower()}' in sys.argv:
            continue
        try:
            got = fn([j for j in jobs if j[0] == name])
            log.info(f"{name}: {len(got)} listings read")
            found += got
        except Exception as ex:
            log.error(f"{name} pass failed: {ex}", exc_info=True)
    sent, per_track, done = 0, {}, set()
    for e in found:
        if e['link'] in done or not state.is_new(e['link']):
            continue
        done.add(e['link'])
        track = classify(e)
        if track:
            per_track[track] = per_track.get(track, 0) + 1
            capped = first_run or track not in state.data['tracks']
            if not capped or per_track[track] <= FIRST_RUN_CAP:
                if tg.send(fmt(e), e.get('image_url')):
                    sent += 1
                    time.sleep(1.1)   # Telegram: about 1 message a second per chat
                else:
                    continue          # not marked seen: retried next pass
        state.mark(e['link'])
    state.data['tracks'] = sorted(set(state.data['tracks']) | {e['track'] for e in found})
    log.info(f"Pass done: {len(found)} read, {len(done)} new, {sent} alerts {per_track}")
    return sent


def main():
    dry = '--dry-run' in sys.argv
    once = dry or '--once' in sys.argv
    budget = int(os.getenv('ART_LOOP_BUDGET', '1200'))
    pause = int(os.getenv('ART_LOOP_SLEEP', '120'))
    state, tg = State(), Telegram(dry_run=dry)
    if not dry and not (tg.token and tg.chat):
        # Running unconfigured would mark everything seen without alerting it.
        log.error("No ART_TELEGRAM_CHAT_ID / bot token: not scanning (state left untouched)")
        return 1
    first = state.first_run
    if first and not dry:
        tg.send('🖼 <b>Art tracker started</b>\nAmano and Drew Struzan originals, and production art (セル画 / 原画 / 動画) '
                'for Dragon Ball / DBZ, BLEACH, NARUTO, ONE PIECE and HUNTER×HUNTER.\n'
                'Excluded: Dragon Ball GT / Super / Kai, Naruto Shippuden / Boruto.')
    deadline = time.monotonic() + budget
    n = 0
    while True:
        n += 1
        log.info(f"=== Art pass {n} ===")
        try:
            one_pass(state, tg, first)
        except Exception as ex:
            log.error(f"Pass {n} failed: {ex}", exc_info=True)
        first = False
        if not dry:
            state.save()
        if once or time.monotonic() + pause >= deadline:
            break
        time.sleep(pause)
    return 0


if __name__ == '__main__':
    sys.exit(main())
