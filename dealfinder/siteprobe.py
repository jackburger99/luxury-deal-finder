"""One-off look at how CTBids and Public Surplus pages are built, so their sources can read only public
search pages. A handful of requests, 3 s apart, with an honest user agent. Run on GitHub Actions."""
from __future__ import annotations

import re
import time

import requests

UA = "Mozilla/5.0 (compatible; luxury-deal-finder; +https://github.com/jackburger99/luxury-deal-finder)"


def public_surplus() -> None:
    s = requests.Session()
    s.headers["User-Agent"] = UA
    for url in ("https://www.publicsurplus.com/sms/browse/cataucs?catid=16",
                "https://www.publicsurplus.com/sms/browse/search?posting=y&slth=&page=1&sortBy=timeLeft&keyWord=gucci&catId=&endHours=-1&startHours=-1&lowerPrice=0&higherPrice=0&milesLocation=-1&zipCode=&region=all",
                "https://www.publicsurplus.com/sms/browse/search?tm=m"):
        try:
            r = s.get(url, timeout=30)
        except Exception as e:
            print("PS", url, "failed", type(e).__name__)
            continue
        links = re.findall(r'href="(/sms/auction/view\?auc=\d+)"', r.text)
        print(f"PS {r.status_code} {url} bytes={len(r.text)} lot links={len(set(links))}")
        if "search?tm=m" in url:
            for m in re.finditer(r'<(input|select)[^>]*name="([^"]+)"[^>]*>', r.text):
                print("   form field:", m.group(2))
        elif links:
            i = r.text.find('class="auction-item"')
            print("   first card:", re.sub(r"\s+", " ", re.sub(r"<div class=\"load-spinner.*?</div> </div> </div>", "", r.text[i: i + 6000]))[:3500])
        time.sleep(3)


def ctbids() -> None:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(user_agent=UA)
        seen = []
        pg.on("request", lambda req: seen.append(req.url) if req.resource_type in ("xhr", "fetch") else None)
        pg.goto("https://ctbids.com/", wait_until="networkidle", timeout=60000)
        boxes = pg.eval_on_selector_all("input", "els => els.map(e => [e.type, e.name, e.id, e.placeholder])")
        print("CT inputs:", boxes)
        try:
            box = pg.locator("input[type=search], input[placeholder*='earch' i]").first
            box.fill("rolex")
            box.press("Enter")
            pg.wait_for_load_state("networkidle", timeout=60000)
            time.sleep(3)
            print("CT search typed -> url", pg.url)
        except Exception as e:
            print("CT search box failed", type(e).__name__, str(e)[:150])
        time.sleep(3)
        for url in (pg.url, "https://ctbids.com/estate-sale/list"):
            seen.clear()
            try:
                pg.goto(url, wait_until="networkidle", timeout=60000)
            except Exception as e:
                print("CT", url, "failed", type(e).__name__)
                continue
            print("CT", url, "-> final", pg.url, "title:", pg.title())
            hrefs = pg.eval_on_selector_all("a[href]", "els => els.map(e => [e.getAttribute('href'), e.innerText.slice(0,80)])")
            items = [h for h in hrefs if h[0] and re.search(r"item|lot|estate-sale|auction", h[0], re.I)]
            print("   links:", len(hrefs), "item-like:", len(items))
            for h in items[:12]:
                print("     ", h)
            api = sorted({u.split("?")[0] for u in seen if "ctbids" in u})
            print("   page's own data calls:", api[:25])
            time.sleep(3)
        b.close()


if __name__ == "__main__":
    public_surplus()
    try:
        ctbids()
    except Exception as e:
        print("CTBids probe failed:", type(e).__name__, str(e)[:200])
