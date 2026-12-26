"""Read only: browser loads the real bundle but never sends an API request."""
import argparse
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def exercise(browser, base, build, width, lang, ms, duration, delta):
    context = browser.new_context(viewport={"width": width, "height": 860},
                                  locale=lang, service_workers="block", has_touch=width < 600)
    context.add_cookies([{"name": "time-hacker.locale", "value": lang, "url": base}])
    errors, calls = [], []
    player = {"playerId": "display-fixture", "displayName": "Fixture", "nickname": None,
              "currentLevel": 1, "totalGames": 0, "successGames": 0, "bestErrorMs": None,
              "firstSuccessAt": None, "unlockedCheats": 0}
    dashboard = {"player": player, "difficulty": 1, "maximumDifficulty": 1,
                 "daily": {"limit": 50, "attempts": 0, "remaining": 50, "resetsAt": "2030-01-01T00:00:00Z"},
                 "suggestedCheat": None, "collection": [],
                 "campaign": {"track": "FULL", "totalLevels": 100, "completedLevels": 0,
                              "currentLevelNumber": 1, "complete": False}}
    game = {"id": "sample", "durationMs": ms, "errorMs": ms - 10000, "absoluteErrorMs": abs(ms - 10000),
            "success": abs(ms - 10000) <= 10, "mode": "HACKER", "wallDurationMs": ms, "toleranceMs": 10,
            "assistanceType": None, "assignedCheat": None, "usedCheat": None}
    mocks = {"/api/player": {"player": player}, "/api/dashboard": dashboard,
             "/api/rankings": {"timeHackers": [], "cheatMasters": [], "perfectTiming": [
                 dict(game, rank=1, displayName="Fixture", completedAt="2026-01-01T00:00:00Z")]},
             "/api/playtest/events": {"ok": True}, "/api/games/start": {"game": {"id": "sample"}},
             "/api/games/sample/complete": {"game": game}}

    def handle(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc == urlsplit(base).netloc and url.scheme == urlsplit(base).scheme:
            if url.path in mocks:
                calls.append(url.path)
                return route.fulfill(json=mocks[url.path])
            if req.method == "GET" and (url.path in ("/", "/favicon.ico", "/time-hacker-icon.svg")
                                        or url.path.startswith("/_next/static/")):
                return route.continue_()
        errors.append("blocked " + req.method + " " + url.path[:65])
        return route.abort()

    context.route("**/*", handle)
    page = context.new_page()
    page.set_default_timeout(12000)
    page.on("pageerror", lambda e: errors.append(type(e).__name__))
    page.on("response", lambda response: errors.append(str(response.status)) if response.status >= 400 else None)
    page.add_init_script("""window.drawn = [];
        const draw = CanvasRenderingContext2D.prototype.fillText;
        CanvasRenderingContext2D.prototype.fillText = function(...args) {
          window.drawn.push([args[0], args[2]]);
          return draw.apply(this, args);
        };""")
    response = page.goto(base + "/", wait_until="domcontentloaded", timeout=35000)
    check(response.status == 200 and build in response.text(), "wrong deployed HTML")
    start = page.locator(".play-button")
    expect(start).to_be_enabled(timeout=25000)
    start.click()
    running = page.locator(".play-button.is-running")
    expect(running).to_be_visible()
    running.click()
    expect(page.locator(".simple-result-number b")).to_have_text(delta)
    expect(page.locator(".simple-result-number span")).to_have_text(duration + "s")
    expect(page.locator(".timer-readout span")).to_have_text(duration)
    expect(page.locator(".simple-result." + ("success" if game["success"] else "failure"))).to_be_visible()
    check(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), "horizontal overflow")
    page.locator(".simple-result button").click()
    page.wait_for_function("window.drawn.some(x => x[1] === 780)")
    drawn = page.evaluate("window.drawn")
    check([duration, 665] in drawn and any(y == 780 and text.endswith("  " + delta) for text, y in drawn),
          "share result differs")
    check(calls.count("/api/games/sample/complete") == 1 and calls.count("/api/games/start") == 1,
          "unexpected game sequence")
    page.keyboard.press("Escape")
    page.locator(".menu-button").click()
    page.locator(".drawer-nav button").filter(has=page.locator(".lucide-trophy")).click()
    expect(page.locator(".rankings-panel li em")).to_have_text("00:" + duration.zfill(5) + " · " + delta)
    context.close()
    check(not errors, str(errors))
    print(lang, width, ms, "timer, result, canvas and rankings OK", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("preview", "public"))
    parser.add_argument("build")
    arg = parser.parse_args()
    base = "http://127.0.0.1:31978" if arg.mode == "preview" else "https://timehacker.hihongrun.com"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        try:
            for case in [(390, "zh", 9999, "9.99", "早 <0.01s"), (1366, "en", 10007, "10.00", "<0.01s late"),
                         (320, "zh", 10011, "10.01", "≈+0.01s"), (1366, "en", 9990, "9.99", "−0.01s")]:
                exercise(browser, base, arg.build, *case)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
