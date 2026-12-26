"""Optional local collector. Login remains in an isolated visible browser."""

import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import feed
import registry
import watch

root = Path("local")
urls = {
    "online": "https://discoverygc.com/forums/api_interface.php?action=players_online",
    "registry": "https://discoverygc.com/forums/showthread.php?tid=214762",
}


def snapshot(page, kind, offset):
    asked = int(time.time())
    response = page.goto(urls[kind], wait_until="domcontentloaded", timeout=30000)
    if (
        not response
        or response.status != 200
        or urlsplit(page.url).hostname != "discoverygc.com"
    ):
        raise RuntimeError("forum access stopped")
    html = page.content()
    if kind == "online":
        data = feed.decode(html)
        db = watch.connect(":memory:")
        try:
            watch.observe(db, data, int(time.time()), [])
        finally:
            db.close()
    else:
        data = json.loads(registry.parse(html, offset))
        # The bot orders registry versions by request time, not by file date.
        data["fetched_at"] = asked
    temp = root / (kind + ".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    temp.replace(root / (kind + ".json"))


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    offset = json.loads((root / "config.json").read_text(encoding="utf8"))["ags_offset"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        page = browser.new_page()
        page.goto("https://discoverygc.com/forums/")
        input("Sign in on the forum in this window. Press Enter here when ready.")
        due = 0
        while True:
            if time.monotonic() >= due:
                snapshot(page, "registry", offset)
                due = time.monotonic() + 1800
            try:
                snapshot(page, "online", offset)
                print("Updated online snapshot", time.strftime("%H:%M:%S"))
            except watch.Stale:
                print("Forum returned an outdated snapshot", time.strftime("%H:%M:%S"))
            time.sleep(60)
