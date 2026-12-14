"""Offline screenshot regression. Run from the repository root."""
import argparse
import os
import sys
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from krafen_app.services.archive_view import without_archive

BASE = ROOT / "tests" / "visual-baseline"
OUTPUT = ROOT / ".visual-results"
PAGES = ["index", "danonsha", "danonsha/index", "tasks", "suggest", "404", "admin",
         "wrapped", "wrapped?profile=danonsha"]
PAGES += [prefix + page for prefix in ("", "danonsha/")
          for page in ("watchlist", "gamelist", "wishlist", "setup")]
VARIANTS = {"wrapped", "admin", "danonsha"}
STYLE = """
*, *::before, *::after { animation: none !important; transition: none !important;
  scroll-behavior: auto !important; caret-color: transparent !important; }
.reveal { opacity:1 !important; transform:none !important; filter:none !important }
#rain, .grain, .fog, #flash { visibility:hidden !important }
"""


def respond(route, html):
    url = urlsplit(route.request.url)
    if url.hostname != "site.test":
        return route.abort()
    if route.request.is_navigation_request():
        return route.fulfill(content_type="text/html", body=html)
    if url.path == "/fonts.css":
        # Capture the fully loaded design. The unmodified loading policy is
        # exercised separately by ui-regression.cjs with delayed WOFF2 responses.
        css = (ROOT / "fonts.css").read_text("utf8")
        return route.fulfill(content_type="text/css", body=css.replace("font-display: optional", "font-display: swap"))
    if url.path == "/api/twitch":
        return route.fulfill(json={"displayName":"Example", "login":"example", "live":False,
                                   "profileImage":"https://static-cdn.jtvnw.net/example.png"})
    if url.path == "/api/img":
        return route.fulfill(path=ROOT / "icon-192.png")
    if url.path.startswith("/api/"):
        return route.fulfill(json={"items":[], "revision":1, "summary":{"total_watched":42},
                                   "available_years":["all","2025"], "vods":[]})
    path = (ROOT / url.path.lstrip("/")).resolve()
    if path.is_relative_to(ROOT) and path.suffix in {".js",".css",".png",".jpg",".webp",".woff2"} and path.is_file():
        return route.fulfill(path=path)
    return route.fulfill(status=404, body="")


def compare(name, image, update, errors):
    target = BASE / (name + ".png")
    if update:
        image.save(target)
        return
    if target.exists():
        with Image.open(target) as old:
            if old.size == image.size:
                diff = ImageChops.difference(old.convert("RGB"), image)
                if max(pair[1] for pair in diff.getextrema()) <= 12:
                    return
                diff.save(OUTPUT / (name + "-diff.png"))
    image.save(OUTPUT / (name + ".png"))
    errors.append(name + ": screenshot mismatch or missing baseline")


def check(browser, slug, width, enabled, args, errors):
    name = slug.split("?")[0]
    key = slug.replace("/", "-").replace("?profile=", "-") + f"-{width}-{int(enabled)}"
    html = (ROOT / (name + ".html")).read_text("utf8")
    if not enabled and name in VARIANTS:
        html = without_archive(html)
    page = browser.new_page(viewport={"width":width,"height":850}, is_mobile=width < 600,
                            has_touch=width < 600, service_workers="block", reduced_motion="reduce",
                            locale="ru-RU", timezone_id="Europe/Moscow")
    try:
        page.set_default_timeout(4500)
        page.on("pageerror", lambda exc: errors.append(key + ": " + str(exc)[:160]))
        page.route("**/*", lambda route: respond(route, html))
        page.clock.set_fixed_time("2026-01-15T12:00:00Z")
        if width < 600:
            page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate":4})
        page.goto("https://site.test/" + slug)
        page.add_style_tag(content=STYLE)
        if name == "admin":
            page.wait_for_selector("#gate-password:focus")
        if name == "danonsha":
            page.wait_for_selector("#twitch-card .avatar")
            assert bool(page.locator("#archive").count()) == enabled, "archive"
            assert page.locator("#twitch-card .avatar").evaluate("e => e.offsetWidth") == 46, "avatar"
            assert page.locator("#twitch-card .row").evaluate("e => getComputedStyle(e).display") == "flex", "row"
        if name.split("/")[-1] in ("wishlist", "gamelist"):
            page.wait_for_selector("#empty-state:not(.hidden)")
            assert page.locator("#game-list, #wish-list").evaluate("e => !e.offsetHeight"), "empty list gap"
        if name == "wrapped":
            page.wait_for_function("document.querySelector('#kpi-watched').textContent === '42'")
            assert bool(page.locator("#kpi-vods").count()) == enabled, "wrapped VOD"
        page.evaluate("document.fonts.ready.then(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))))")
        if page.evaluate("document.documentElement.scrollWidth > innerWidth + 1"):
            errors.append(key + ": horizontal overflow")
        raw = page.screenshot(full_page=True, animations="disabled")
        image = Image.open(BytesIO(raw)).convert("RGB")
        image.thumbnail((width // 2, 12000))
        compare(key, image, args.update, errors)
        if name == "danonsha":
            card = page.locator("#twitch-card").screenshot()
            compare(key + "-card", Image.open(BytesIO(card)).convert("RGB"), args.update, errors)
    except Exception as exc:
        errors.append(key + ": " + str(exc)[:180])
    finally:
        page.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--page", choices=PAGES)
    args = parser.parse_args()
    OUTPUT.mkdir(exist_ok=True)
    BASE.mkdir(exist_ok=True)
    errors = []
    count = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_PATH"))
        for slug in [args.page] if args.page else PAGES:
            for width in (375, 1440):
                for enabled in ((False, True) if slug.split("?")[0] in VARIANTS else (False,)):
                    check(browser, slug, width, enabled, args, errors)
                    count += 1
        browser.close()
    print(count, "page cases,", len(errors), "failures")
    for error in errors:
        print(error)
    sys.exit(bool(errors))
