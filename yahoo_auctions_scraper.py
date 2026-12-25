"""
Yahoo Auctions Japan (ヤフオク) Scraper.
Searches for listings on auctions.yahoo.co.jp.

The search results page is server-rendered, so it is fetched with a plain
HTTP request first (~1.3s, vs ~13s for a browser). Playwright is only used
when that reply is inconclusive — e.g. a bot challenge. The browser path
requires xvfb on Linux (headless=False needed to bypass bot detection).

Since Dec 2026 the page is a Next.js app: the result anchors no longer carry
data-auction-* attributes, and the listings are only in the
<script id="__NEXT_DATA__"> JSON. parse_search_page() reads that (and still
understands the old anchors, in case Yahoo serves the old markup to some
visitors). Both the HTTP and the browser path, and wsj_monitor.py, use it.
"""

import html as html_lib
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Optional
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False


AUCTION_URL = "https://auctions.yahoo.co.jp/jp/auction/{}"
# Yahoo!フリマ (PayPay Flea Market) items appear in auction search results;
# the auction URL 404s for them.
FLEA_URL = "https://paypayfleamarket.yahoo.co.jp/item/{}"

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_LEGACY_ANCHOR_RE = re.compile(r'<a\b[^>]*\bdata-auction-id="[^"]*"[^>]*>', re.S)


def _attr(tag: str, name: str) -> Optional[str]:
    m = re.search(rf'\b{name}="([^"]*)"', tag)
    return html_lib.unescape(m.group(1)) if m else None


def _to_float(v) -> Optional[float]:
    if v is None or v == '':
        return None
    try:
        return float(str(v).replace(',', ''))
    except ValueError:
        return None


def parse_search_page(html: str) -> Optional[list[dict]]:
    """Parse a Yahoo Auctions search results page.

    Returns a list of items ({id, title, price, buy_now_price, bids,
    end_time, is_fleamarket, is_fixed_price, image_url, link}), [] when Yahoo found no
    exact matches, or None when the page isn't a results page we understand
    (bot challenge, error page, markup change): callers must not read None
    as "no results".

    When nothing matches, Yahoo no longer shows an empty page: it falls back
    to a fuzzy vector search (metadata.isVectorSearch = true) and returns up
    to 100 loosely related listings; a nonsense query gets thousands. Those
    are treated as "no results", the same way the old scraper avoided the
    "related items" page (see _warm_up).
    """
    m = _NEXT_DATA_RE.search(html)
    if m:
        try:
            state = json.loads(m.group(1))['props']['pageProps']['initialState']
            listing = state['search']['items']['listing']
        except (ValueError, KeyError, TypeError):
            listing = None
        if isinstance(listing, dict) and isinstance(listing.get('items'), list):
            if (listing.get('metadata') or {}).get('isVectorSearch'):
                return []
            items = []
            for it in listing['items']:
                iid = it.get('auctionId')
                if not iid:
                    continue
                flea = bool(it.get('isFleamarketItem'))
                items.append({
                    'id': iid,
                    'title': it.get('title') or iid,
                    'price': _to_float(it.get('price')),
                    'buy_now_price': _to_float(it.get('buyNowPrice')),
                    'bids': it.get('bidCount'),
                    'end_time': it.get('endTime'),
                    'is_fleamarket': flea,
                    'is_fixed_price': bool(it.get('isFixedPrice')) or flea,
                    'image_url': it.get('imageUrl'),
                    'link': (FLEA_URL if flea else AUCTION_URL).format(iid),
                })
            return items

    # Pre-Next.js markup: data-attributes on the Product__imageLink anchors.
    items, seen = [], set()
    for tag in _LEGACY_ANCHOR_RE.findall(html):
        iid = _attr(tag, 'data-auction-id')
        if not iid or iid in seen:
            continue
        seen.add(iid)
        href = _attr(tag, 'href') or ''
        items.append({
            'id': iid,
            'title': _attr(tag, 'data-auction-title') or iid,
            'price': _to_float(_attr(tag, 'data-auction-price')),
            'buy_now_price': None, 'bids': None, 'end_time': None,
            'is_fleamarket': False, 'is_fixed_price': False, 'image_url': None,
            'link': href if href.startswith('http') else AUCTION_URL.format(iid),
        })
    if items:
        return items
    if 'Empty__title' in html or '条件に一致する商品は見つかりませんでした' in html:
        return []
    return None


def describe_unparsed(html: str, status=None) -> str:
    """One line saying why a page wasn't usable (blocked vs markup change)."""
    t = re.search(r'<title[^>]*>(.*?)</title>', html, re.S)
    title = (t.group(1).strip()[:80] if t else '')
    return (f"status={status} bytes={len(html)} title={title!r} "
            f"next_data={'__NEXT_DATA__' in html} anchors={html.count('data-auction-id')}")


class _YahooBrowser:
    """Chromium launched on first use and kept for many searches."""

    def __init__(self):
        self._pw = None
        self._browser = None
        self.page = None

    def get_page(self):
        if self.page is None:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                headless=False,
                args=[
                    '--disable-blink-features=AutomationControlled',
                    '--no-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-background-timer-throttling',
                    '--disable-backgrounding-occluded-windows',
                    '--disable-renderer-backgrounding',
                ]
            )
            context = self._browser.new_context(
                user_agent=YahooAuctionsScraper.USER_AGENT,
                viewport={'width': 1920, 'height': 1080},
                locale='ja-JP',
            )
            context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
                window.chrome = {runtime: {}};
            """)
            self.page = context.new_page()
        return self.page

    def close(self):
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._browser = self.page = None


class YahooAuctionsScraper:
    """Scraper for Yahoo Auctions Japan: plain HTTP first, Playwright fallback."""

    BASE_URL = "https://auctions.yahoo.co.jp"
    USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36')
    # Upper bound on waiting for results on the browser path.
    RESULTS_TIMEOUT_S = 15
    # After this many inconclusive HTTP replies in a row (e.g. the runner's IP
    # is being challenged), stop trying HTTP for the rest of the run.
    HTTP_GIVE_UP_AFTER = 3

    def __init__(self):
        self.http = requests.Session()
        # Full browser-ish header set: with only User-Agent + Accept-Language,
        # GitHub's runner IPs started getting a page with neither results nor
        # the empty-results marker (logged as "reply inconclusive").
        self.http.headers.update({
            'User-Agent': self.USER_AGENT,
            'Accept': ('text/html,application/xhtml+xml,application/xml;q=0.9,'
                       'image/avif,image/webp,*/*;q=0.8'),
            'Accept-Language': 'ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-User': '?1',
            'sec-ch-ua': '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
            'sec-ch-ua-mobile': '?0',
            'sec-ch-ua-platform': '"Windows"',
            'Cache-Control': 'max-age=0',
        })
        self._http_failures = 0
        self._warmed_up = False
        self._browser = None
        if not PLAYWRIGHT_AVAILABLE:
            logger.warning("Playwright not installed. Yahoo browser fallback disabled.")

    def _search_url(self, keyword: str) -> str:
        encoded = quote(keyword)
        # Sort by newest, 100 per page (max) so matches aren't capped off page 1
        return f"{self.BASE_URL}/search/search?p={encoded}&va={encoded}&exflg=1&b=1&n=100&s1=new&o1=d"

    def search_listings(self, keyword: str, max_pages: int = 1) -> list[dict]:
        """Search for listings on Yahoo Auctions Japan.

        Args:
            keyword: Search keyword (Japanese or English)
            max_pages: Maximum pages to fetch
        """
        if self._http_failures < self.HTTP_GIVE_UP_AFTER:
            self._warm_up()
            listings = self._search_http(keyword)
            if listings is not None:
                self._http_failures = 0
                logger.info(f"Yahoo Auctions via HTTP ({keyword}): {len(listings)} listings")
                return listings
            self._http_failures += 1
            logger.warning(f"Yahoo HTTP reply inconclusive for ({keyword}); using browser "
                           f"({self._http_failures}/{self.HTTP_GIVE_UP_AFTER})")
            if self._http_failures >= self.HTTP_GIVE_UP_AFTER:
                logger.warning("Yahoo HTTP disabled for the rest of this run; browser only.")
        return self._search_browser(keyword)

    def _warm_up(self):
        """Make one throwaway search so Yahoo sets its cookies.

        Without cookies Yahoo treats the request as a first visit and can
        return a broadened "related items" page instead of the exact matches:
        for "ポケットモンスター ゲームボーイ VGA" that was 100 unrelated listings
        rather than the one real VGA-graded copy. The old scraper opened a
        fresh browser for every keyword, so every Yahoo search was a first
        visit. The session keeps the cookies after this, so it runs once.
        """
        if self._warmed_up:
            return
        self._warmed_up = True
        try:
            self.http.get(self._search_url('a'), timeout=20)
        except requests.RequestException as e:
            logger.warning(f"Yahoo warm-up request failed: {e}")

    def _search_http(self, keyword: str) -> Optional[list[dict]]:
        """Fetch the results page without a browser.

        Returns the listings, [] for a genuine "no results" page, or None when
        the reply can't be trusted (challenge page, network error, markup
        change) so the caller falls back to the browser.
        """
        try:
            resp = self.http.get(self._search_url(keyword), timeout=20)
        except requests.RequestException as e:
            logger.warning(f"Yahoo HTTP request failed: {e}")
            return None
        html = resp.text
        items = parse_search_page(html)
        if items is not None:
            return self._to_listings(items)
        # Say why it was rejected, so a blocked runner can be told apart from
        # a markup change without having to reproduce it.
        logger.warning(f"Yahoo HTTP unusable: {describe_unparsed(html, resp.status_code)}")
        return None

    @contextmanager
    def browser_session(self):
        """Reuse one browser for every fallback search in this block.

        Without it each fallback launched its own Chromium (~13s/keyword, and
        a cookie-less context that gets Yahoo's broadened "related items"
        results). The browser is created on first use, so a run where HTTP
        works never launches one. Single-threaded: Playwright's sync API binds
        objects to the creating thread.
        """
        self._browser = _YahooBrowser()
        try:
            yield
        finally:
            self._browser.close()
            self._browser = None

    def _search_session(self, keyword: str) -> Optional[list[dict]]:
        """Fallback search on the shared browser. None if it isn't usable."""
        if self._browser is None or not PLAYWRIGHT_AVAILABLE:
            return None
        try:
            page = self._browser.get_page()
            page.goto(self._search_url(keyword), timeout=30000,
                      wait_until='domcontentloaded')
            items = self._wait_for_results(page)
            if items is None:
                # Not a results page we understand: don't report an empty
                # result from it. Returning None makes the caller retry on a
                # fresh one-off browser (the old path), so a broken shared
                # session costs speed, never listings. Close this one first:
                # a second sync_playwright() can't start on this thread while
                # it is running, and the next keyword relaunches it anyway.
                logger.warning(f"Yahoo shared browser got an unusable page ({keyword}): "
                               f"{describe_unparsed(page.content())}; retrying with a fresh browser")
                self._browser.close()
                return None
            listings = self._to_listings(items)
            logger.info(f"Yahoo Auctions via browser ({keyword}): {len(listings)} listings")
            return listings
        except Exception as e:
            err = str(e).encode('ascii', 'replace').decode('ascii')
            logger.warning(f"Yahoo shared-browser search failed ({err}); "
                           f"relaunching for the next keyword")
            self._browser.close()
            return None

    def _wait_for_results(self, page) -> Optional[list[dict]]:
        """Wait until the page parses as a results page; return its items.

        Returns None if it never does within RESULTS_TIMEOUT_S (a bot
        challenge is waited out). Yahoo is server-rendered, so the data is
        usually there as soon as navigation finishes.
        """
        deadline = time.monotonic() + self.RESULTS_TIMEOUT_S
        while time.monotonic() < deadline:
            title = (page.title() or '').lower()
            if 'just a moment' in title or 'checking' in title or 'verify' in title:
                deadline = max(deadline, time.monotonic() + 5)
            else:
                items = parse_search_page(page.content())
                if items is not None:
                    return items
            time.sleep(0.25)
        return None

    def _search_browser(self, keyword: str) -> list[dict]:
        """Playwright path, used only when HTTP is inconclusive."""
        if not PLAYWRIGHT_AVAILABLE:
            logger.warning("Playwright not available. Skipping Yahoo Auctions.")
            return []

        shared = self._search_session(keyword)
        if shared is not None:
            return shared

        all_listings = []
        search_url = self._search_url(keyword)

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=False,
                    args=[
                        '--disable-blink-features=AutomationControlled',
                        '--no-sandbox',
                        '--disable-dev-shm-usage',
                    ]
                )
                context = browser.new_context(
                    user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
                    viewport={'width': 1920, 'height': 1080},
                    locale='ja-JP',
                )

                context.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
                    window.chrome = {runtime: {}};
                """)

                page = context.new_page()
                logger.info(f"Fetching Yahoo Auctions ({keyword})...")

                try:
                    page.goto(search_url, timeout=60000)

                    # Wait for any challenge/redirect
                    for _ in range(6):
                        page.wait_for_timeout(5000)
                        title = page.title().lower()
                        if 'just a moment' not in title and 'checking' not in title:
                            break

                    page.wait_for_timeout(3000)

                    listings = self._extract_listings(page)
                    if listings:
                        all_listings.extend(listings)
                        logger.info(f"Found {len(listings)} Yahoo Auctions listings")
                    else:
                        logger.info("No Yahoo Auctions listings found")

                except PlaywrightTimeout:
                    logger.warning("Timeout loading Yahoo Auctions")
                except Exception as e:
                    error_msg = str(e).encode('ascii', 'replace').decode('ascii')
                    logger.error(f"Error loading Yahoo Auctions: {error_msg}")

                browser.close()

        except Exception as e:
            logger.error(f"Yahoo Auctions scraper error: {e}")

        return all_listings

    def _extract_listings(self, page) -> list[dict]:
        """Extract listings from a Playwright page."""
        try:
            items = parse_search_page(page.content())
        except Exception as e:
            logger.error(f"Error extracting Yahoo Auctions listings: {e}")
            return []
        return self._to_listings(items or [])

    @staticmethod
    def _to_listings(items: list[dict]) -> list[dict]:
        """Turn parse_search_page() items into the monitor's listing dicts."""
        now = datetime.now().isoformat()
        return [{
            'listing_id': f"yahoo-{it['id']}",
            'item_id': f"yahoo-{it['id']}",
            'title': it['title'][:100],
            'price': it['price'],
            'buy_now_price': it['buy_now_price'],
            'bids': it['bids'],
            'end_time': it['end_time'],
            'currency': '¥',
            'listing_type': 'buy_it_now' if it['is_fixed_price'] else 'auction',
            'link': it['link'],
            'platform': 'yahoo_auctions_jp',
            'scraped_at': now,
        } for it in items]


if __name__ == '__main__':
    scraper = YahooAuctionsScraper()
    print("Testing Yahoo Auctions Japan search...")
    listings = scraper.search_listings(keyword='週刊少年ジャンプ 1996年42号')
    print(f"Total listings found: {len(listings)}")
    for listing in listings[:5]:
        title = listing.get('title', '?')[:40]
        price = listing.get('price', '?')
        print(f"  - {title} - ¥{price}")
