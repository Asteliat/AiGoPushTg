"""Optional browser regression against FastAPI, SQLite and an in-memory queue.

Run explicitly with pytest after installing Playwright and its Chromium build.
No external URL, Telegram delivery, model provider or live database is used.
"""

import asyncio
import os

from playwright.async_api import async_playwright, expect
from tests.test_panel_api import SECRET

pytest_plugins = ["tests.test_panel_api"]


async def test_panel_workflow(panel):
    panel.http.headers.clear()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=os.getenv("PANEL_TEST_BROWSER") or None,
            headless=True,
        )
        page = await browser.new_page(viewport={"width": 1366, "height": 900})
        page.set_default_timeout(8000)
        errors = []
        polled = asyncio.Event()

        async def handle(route):
            req = route.request
            assert req.url.startswith("http://127.0.0.1:8080/")
            r = await panel.http.request(
                req.method, req.url, headers=req.headers, content=req.post_data_buffer
            )
            if req.method == "GET" and "/v1/panel/compare/" in req.url:
                polled.set()
            if r.status_code >= 400:
                errors.append((r.status_code, req.method, req.url))
            await route.fulfill(status=r.status_code, headers=dict(r.headers), body=r.content)

        await page.route("**/*", handle)
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def act(a):
            await page.locator('[data-act="' + a + '"]:visible').first.click()

        async def section(name):
            await page.locator('nav a[href="#' + name + '"]').click()
            await page.wait_for_selector("#view h1")

        try:
            await page.goto("http://127.0.0.1:8080/")
            await page.fill("#secret", SECRET)
            await page.click("#login button")
            await page.wait_for_selector("#plot")
            await section("drafts")
            await act("edit")
            await page.fill("#editText", "<b>Обновлённый текст</b>")
            await act("moderate:edit")
            await page.wait_for_selector("#modal", state="hidden")
            await page.wait_for_selector("#draftDetail .mine")
            assert "<b>Обновлённый текст</b>" in await page.inner_text(".mine")
            assert not await page.locator(".mine b").count()
            await act("approve")
            await act("moderate:approve")
            await page.wait_for_selector("#modal", state="hidden")
            await page.wait_for_selector("#draftDetail")
            assert "В очереди" in await page.inner_text("#draftDetail")
            await section("budget")
            await act("limit:0")
            await page.fill("#daily_usd", "12,35")
            await act("saveBudget:0")
            await page.wait_for_selector("#modal", state="hidden")
            await page.wait_for_selector(".hero")
            assert "12,35" in await page.inner_text(".hero")
            await section("sim")
            await act("simulate")
            assert "вымышленное сообщение" in await page.inner_text("#notice")
            await page.select_option("select[name=reply_mode]", "automatic")
            await page.select_option(".target", "chat:8")
            await page.fill(".incoming", "Я могу уточнить время доставки?")
            await page.fill(".caseName", "Доставка")
            await page.fill(".moment", "2026-12-27T15:40")
            await act("saveSuite")
            await page.fill("#name", "Тест")
            await page.check("#fiction")
            await act("createSuite")
            await page.wait_for_selector("#modal", state="hidden")
            await page.wait_for_selector('#suite option[value="1"]', state="attached")
            await page.select_option("#suite", "1")
            await act("simulate")
            await page.wait_for_selector("#modal[open]")
            assert "Доставка" in await page.inner_text("#modal")
            await act("apply")
            await page.wait_for_selector("#modal", state="hidden")
            await page.wait_for_selector("#suite")
            assert await page.input_value("select[name=reply_mode]") == "automatic"
            await expect(page.locator("#suite")).to_have_value("1")
            await page.select_option("#source", "version_id:1")
            await act("simulate")
            await act("apply")
            await page.wait_for_selector("#modal", state="hidden")
            await page.wait_for_selector("#suite")
            assert await page.input_value("select[name=reply_mode]") == "manual"
            await section("compare")
            await page.check("#consent")
            await act("runCompare")
            await page.wait_for_selector("#result .waiting")
            await asyncio.wait_for(polled.wait(), timeout=8)
            assert not errors, errors
        finally:
            await browser.close()
