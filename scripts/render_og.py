from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
svg_path = ROOT / "static" / "og-wishsky.svg"
out_path = ROOT / "static" / "og-wishsky.png"

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 1200, "height": 630})
    page.goto(svg_path.as_uri(), wait_until="networkidle")
    page.screenshot(path=str(out_path), full_page=False)
    browser.close()