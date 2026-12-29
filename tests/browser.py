"""Loopback Chromium smoke test. No raw frames or screenshots in distributable artifacts."""

import asyncio
import shutil
from unittest.mock import AsyncMock

from playwright.async_api import async_playwright, expect

from .lab import LAN, TEST_PASSWORD, Lab
from .test_control import MGMT


async def run():
    async with Lab() as lab, async_playwright() as pw:
        await lab.agent.handle(MGMT, LAN.gateway)
        settings = {
            "lte.1.auth": "CHAP",
            "lte.1.status": "enabled",
            "lte.1.externalantenna": "enabled",
            "lte.1.poepassthrough": "disabled",
            "lte.1.username": "do-not-display",
            "lte.1.password": "private-example",
            "lte.1.apn": "test.example",
            "lte.1.roaming": "enabled",
            "lte.datalimit.hard": "2147483648",
            "lte.datalimit.soft": "1073741824",
            "lte.datalimit.threshold.1": "50",
            "lte.datasaving.limit.monthly": "1700000000",
            "lte.datasaving.throttle.tx": "128",
            "lte.datasaving.throttle.rx": "512",
        }
        await lab.agent.handle(
            {
                "_type": "setparam",
                "cfgversion": "2",
                "system_cfg": "\n".join(f"{k}={v}" for k, v in settings.items()),
            },
            LAN.gateway,
        )
        await lab.agent.handle({"_type": "noop"}, LAN.gateway)
        lab.agent.network.status["shaping"] = {
            "triggers": ["monthly"],
            "tx": {"rate": 128, "algorithm": "tbf", "degraded": True, "reason": "cake_unavailable"},
            "rx": {"rate": 512, "algorithm": "nftables", "degraded": True, "reason": "queue_in_use"},
        }
        browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1440, "height": 1150})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(5000)
        await page.add_init_script("Object.defineProperty(crypto,'randomUUID',{value:undefined})")
        await page.goto(lab.url + "/oled")
        await expect(page.locator("#preview")).to_be_visible()
        await expect(page.locator("#password")).to_have_count(0)
        if lab.console.panel.ready:
            await expect(page.locator("#previewCaption")).to_be_hidden()
            canvas = "document.getElementById('preview').toDataURL()"
            initial = await page.evaluate(canvas)
            lab.agent.modem.command("signal", "0", "guest-weak")
            await page.wait_for_function("first => " + canvas + "!==first", arg=initial)
            lab.agent.modem.command("signal", "4", "guest-restore")
        else:
            await expect(page.locator("#previewCaption")).to_contain_text("尚未导入")
        assert not await page.context.cookies()
        await page.goto(lab.url)
        await expect(page.locator("#preview")).to_be_visible()
        await expect(page.locator("#dashboard")).not_to_be_visible()
        await page.fill("#password", TEST_PASSWORD)
        await page.click("#login button")
        await expect(page.locator("#scene")).to_have_text("待命")
        assert await page.evaluate("bytes(12345)") == "12.06 KiB"
        await expect(page.locator("#profile")).to_contain_text("CHAP")
        await expect(page.locator("#profile")).not_to_contain_text("do-not-display")
        await expect(page.locator("#profile")).not_to_contain_text("private-example")
        await expect(page.locator("#hardware")).to_contain_text("外置天线开启")
        await expect(page.locator("#hardware")).to_contain_text("PoE 直通关闭")
        await expect(page.locator("#limits")).to_contain_text("2.00 GiB")
        await expect(page.locator("#limits")).to_contain_text("上行目标128 kbit/s")
        for text in ("已降级", "月度用量", "CAKE 不可用", "已有自定义队列", "TBF", "nftables"):
            await expect(page.locator("#tunnel")).to_contain_text(text)
        await expect(page.locator("#limitNotice")).to_be_visible()
        await expect(page.locator("#reportState")).to_have_text("等待事件")
        if lab.console.panel.ready:
            await expect(page.locator("#screen")).to_be_hidden()
        for width, height in [(1440, 1150), (900, 1000), (375, 820)]:
            await page.set_viewport_size({"width": width, "height": height})
            assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            if lab.console.panel.ready:
                assert await page.evaluate("""Array.from(document.getElementById('panel')
                    .getContext('2d').getImageData(0,0,64,128).data).some(x=>x>0)""")
                await page.screenshot(path=f".local/oled/check-{width}.png", full_page=True)
        await page.fill("#informAddress", "set-inform http://controller.example:8080/inform")
        await page.click("#applyInform")
        await expect(page.locator("#controller")).to_contain_text("controller.example")
        await expect(page.locator("#autoInform")).to_be_visible()
        assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        await page.click("#autoInform")
        await expect(page.locator("#autoInform")).to_be_hidden()
        await expect(page.locator("#informAddress")).to_have_value("")
        # The test lab has no inform loop. Emulate the successful reconnect after restore.
        await lab.agent.handle({"_type": "noop"}, LAN.gateway)
        await page.click("#resetUsage")
        await expect(page.locator("#nextLimit")).to_contain_text("50%")
        await page.click("#advance")
        await expect(page.locator("#usageText")).to_contain_text("0.50 GiB")
        await expect(page.locator("#reportState")).to_have_text("等待上报")
        lab.agent.exchange = AsyncMock(return_value=(200, {"_type": "noop"}))
        await lab.agent.report_once(None)
        await expect(page.locator("#reportState")).to_have_text("控制器已应答")
        await expect(page.locator("#reportTotals")).to_contain_text("提醒 50%")
        await page.click("#advance")
        await expect(page.locator("#limitNotice")).to_contain_text("达到提醒值")
        await expect(page.locator("#nextLimit")).to_contain_text("超额区间中点")
        await page.click("#advance")
        await expect(page.locator("#nextLimit")).to_contain_text("达到用量上限")
        await page.click("#advance")
        await expect(page.locator("#scene")).to_have_text("额度耗尽")
        await expect(page.locator("#advance")).to_be_disabled()
        await expect(page.locator("#limitNotice")).to_contain_text("会话已停用")
        assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        await page.click("#resetUsage")
        await expect(page.locator("#scene")).to_have_text("待命")
        await expect(page.locator("#usageText")).to_contain_text("0.00 GiB")
        await page.select_option("#scenario", "pin")
        await page.click("[data-action=wrong_pin]")
        await expect(page.locator("#modem")).to_contain_text("剩余 2 次")
        await page.click("[data-action=repeat]")
        await expect(page.locator("#modem")).to_contain_text("剩余 2 次")
        await page.click("[data-action=unlock]")
        await expect(page.locator("#modem")).to_contain_text("就绪")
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
        print(
            "Chromium passed guest OLED, HTTP login, 3 viewports, alerts, controls, SSE, Locate and logout"
        )
        await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
