"""Loopback Chromium smoke test. No raw frames or screenshots in distributable artifacts."""

import asyncio
import shutil

from playwright.async_api import async_playwright, expect

from ulte.settings import parse_settings

from .lab import TEST_PASSWORD, Lab


async def run():
    async with Lab() as lab, async_playwright() as pw:
        lab.agent.state["settings"] = parse_settings(
            {
                "lte.1.auth": "chap",
                "lte.1.username": "do-not-display",
                "lte.1.password": "private-example",
                "lte.1.apn": "test.example",
                "lte.1.roaming": "enabled",
                "lte.datalimit.hard": "2147483648",
                "lte.datalimit.soft": "1073741824",
                "lte.datalimit.threshold.1": "50",
            }
        )
        browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
        page = await browser.new_page(
            ignore_https_errors=True, viewport={"width": 1440, "height": 1150}
        )
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(5000)
        await page.goto(lab.url)
        await page.fill("#password", TEST_PASSWORD)
        await page.click("#login button")
        await expect(page.locator("#scene")).to_have_text("待命")
        await expect(page.locator("#profile")).to_contain_text("CHAP")
        await expect(page.locator("#profile")).not_to_contain_text("do-not-display")
        await expect(page.locator("#profile")).not_to_contain_text("private-example")
        await expect(page.locator("#limits")).to_contain_text("2.00 GiB")
        await expect(page.locator("#limitNotice")).to_be_visible()
        for width, height in [(1440, 1150), (900, 1000), (375, 820)]:
            await page.set_viewport_size({"width": width, "height": height})
            assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            if lab.console.panel.ready:
                assert await page.evaluate("""Array.from(document.querySelector('canvas')
                    .getContext('2d').getImageData(0,0,64,128).data).some(x=>x>0)""")
                await page.screenshot(path=f".local/oled/check-{width}.png", full_page=True)
        await page.select_option("#scenario", "pin")
        await page.click("[data-action=wrong_pin]")
        await expect(page.locator("#modem")).to_contain_text("剩余 2 次")
        await page.click("[data-action=repeat]")
        await expect(page.locator("#modem")).to_contain_text("剩余 2 次")
        await page.click("#locate")
        await expect(page.locator("#locate")).to_have_text("停止定位")
        await page.click("#play")
        await expect(page.locator("#scene")).to_have_text("开机")
        await expect(page.locator("#scene")).to_have_text("未插卡")
        await page.click("#play")
        await expect(page.locator("#play")).to_have_text("连续回放")
        await page.click("#logout")
        await expect(page.locator("#password")).to_be_visible()
        assert not errors, errors
        print("Chromium: HTTPS login, 3 viewports, controls, SSE playback, Locate and logout OK")
        await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
