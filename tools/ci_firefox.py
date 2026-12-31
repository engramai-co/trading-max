"""Exercise the offline preview with a stock Firefox WebDriver session."""

import os
import re
import sys
from pathlib import Path

import httpx


def check_preview(driver: httpx.Client, version: str) -> None:
    capabilities = {
        "browserName": "firefox",
        "moz:firefoxOptions": {
            "binary": str(Path(os.environ["RUNNER_TEMP"]) / "firefox/firefox"),
            "args": ["-headless"],
        },
        "timeouts": {"implicit": 15000},
    }
    response = driver.post("/session", json={"capabilities": {"alwaysMatch": capabilities}})
    if response.is_error:
        raise RuntimeError(f"Firefox session failed: {response.text}")
    session = response.json()["value"]
    base = "/session/" + session["sessionId"]

    def command(path, payload=None):
        response = driver.request("GET" if payload is None else "POST", base + path, json=payload)
        if response.is_error:
            raise RuntimeError(f"{path} {payload}: {response.text}")
        return response.json()["value"]

    def element(selector):
        ref = command("/element", {"using": "css selector", "value": selector})
        return "/element/" + ref["element-6066-11e4-a52e-4f735466cecf"]

    def expect_text(selector, pattern):
        text = command(element(selector) + "/text")
        if not re.search(pattern, text):
            raise AssertionError(f"{selector} expected {pattern}, got {text!r}")

    def press(selector, key):
        command(element(selector) + "/value", {"text": key})

    try:
        actual = session["capabilities"]["browserVersion"]
        print(f"WebDriver reports Firefox {actual}", flush=True)
        if actual != version:
            raise AssertionError(f"Expected Firefox {version}, got {actual}")
        command("/window/rect", {"width": 1440, "height": 960})
        command("/url", {"url": os.environ["PLAYWRIGHT_BASE_URL"] + "/?range=1M"})
        chart = element('.mx-overview-history [data-tm-chart-ready="true"]')
        rect = command(chart + "/rect")
        if min(rect["width"], rect["height"]) <= 0:
            raise AssertionError(f"Empty portfolio chart: {rect}")
        expect_text(".mx-overview-totals .mx-metric-large", r"账户价值\s*£\d{1,3}(,\d{3})+\.\d{2}")
        print("Overview account value and history chart passed", flush=True)

        primary = 'nav[aria-label="主导航"] '
        tab, enter = "\ue004", "\ue007"
        press(primary + 'a[href="/"][aria-current="page"]', tab)
        press(primary + 'a[href="/holdings"]:focus-visible', enter)
        expect_text("main .mx-holdings-active", "AAPL")
        print("Keyboard navigation to Holdings passed", flush=True)

        press('nav[aria-label="工作区管理"] a[href="/settings"]', enter)
        expect_text('.mx-settings-page [role="tablist"]', "账户与数据")
        print("Settings account tab passed")
    finally:
        driver.delete(base).raise_for_status()


if __name__ == "__main__":
    with httpx.Client(
        base_url="http://127.0.0.1:4444", transport=httpx.HTTPTransport(retries=4), timeout=60
    ) as driver:
        check_preview(driver, sys.argv[1])
