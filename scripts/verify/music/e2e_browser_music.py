"""音乐域真实浏览器（Headless Chromium via Browserless CDP）UI 交互自测。

覆盖 API 验收脚本无法触及的前端运行时盲区：
  - 窄屏/紧凑视口展开筛选后，列表滚动区不塌陷（回归：曾因 7 项单列置于 shrink-0 顶栏把列表挤为 0px）
  - 封面图真实解码（naturalWidth > 0）、批量管理勾选联动
  - 手工记录 UI 全生命周期（弹窗添加 → 下拉筛选 → 抽屉备注保存 → 展开年份/风格编辑并刷新 → 二次确认删除）
  - 歌单页签外链 + 点击歌单内曲目弹出详情抽屉
  - 同步源面板（/sources?tab=sync）Songloft『音乐』徽章与在库统计、凭证页（/settings?tab=credentials）录入卡与掩码
  - 穿越页（/timeline）渲染『播放』事件并点击跳 /music?q=...
  - 全程监听 pageerror / console.error / API >=400 零报错
"""
import subprocess

test_env = dict(
    l.strip().split("=", 1)
    for l in open("/opt/allin-one-music-test/.env")
    if "=" in l and not l.strip().startswith("#")
)
prod_env = dict(
    l.strip().split("=", 1)
    for l in open("/opt/allin-one/.env")
    if "=" in l and not l.strip().startswith("#")
)
api_key = test_env.get("API_KEY", "")
bw_token = prod_env.get("BROWSERLESS_TOKEN", "")
q = "timeout=180000" + (f"&token={bw_token}" if bw_token else "")
cdp_url = f"ws://127.0.0.1:3001/chromium?{q}"

SCRIPT = """
import asyncio, json, os, urllib.request
from playwright.async_api import async_playwright

BASE = "http://192.168.1.103:8002"
API_KEY = os.environ["E2E_API_KEY"]
CDP = os.environ["E2E_CDP"]

req = urllib.request.Request(BASE + "/api/music/?scope=manual&page_size=50", headers={"X-API-Key": API_KEY})
for it in json.loads(urllib.request.urlopen(req).read().decode()).get("data", []):
    if "__UI自测曲目__" in (it.get("title") or ""):
        dreq = urllib.request.Request(BASE + f"/api/music/manual/{it['content_id']}", method="DELETE", headers={"X-API-Key": API_KEY})
        urllib.request.urlopen(dreq).read()

async def run():
    errors = []
    bad_responses = []
    checks = []

    def check(name, cond, detail=""):
        print(f"{'PASS' if cond else 'FAIL'}: [Browser] {name} {detail}", flush=True)
        checks.append((name, bool(cond)))

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(CDP)
        context = await browser.new_context()
        page = await context.new_page()
        page.on("pageerror", lambda err: errors.append(f"PAGEERROR: {err}"))
        page.on("console", lambda msg: errors.append(f"CONSOLE.{msg.type}: {msg.text}") if msg.type == "error" else None)
        page.on("response", lambda res: bad_responses.append(f"{res.status} {res.url}") if res.status >= 400 and "/api/" in res.url else None)

        await page.set_viewport_size({"width": 390, "height": 844})
        await page.goto(BASE + "/login", wait_until="domcontentloaded")
        await page.evaluate("(k) => localStorage.setItem('api_key', k)", API_KEY)

        await page.goto(BASE + "/music", wait_until="networkidle")
        await page.get_by_role("button", name="筛选").click()
        await page.wait_for_timeout(300)
        scrl_h_mobile = await page.evaluate("() => document.querySelector('.main-content .overflow-y-auto.flex-1').getBoundingClientRect().height")
        check("手机视口 (390x844) 展开筛选后列表滚动区仍保留充足可视高度", scrl_h_mobile >= 260, f"height={scrl_h_mobile}px")

        await page.set_viewport_size({"width": 800, "height": 600})
        await page.wait_for_timeout(200)
        scrl_h_800 = await page.evaluate("() => document.querySelector('.main-content .overflow-y-auto.flex-1').getBoundingClientRect().height")
        check("紧凑视口 (800x600) 展开筛选后列表滚动区不塌陷 (>150px)", scrl_h_800 >= 150, f"height={scrl_h_800}px")

        await page.set_viewport_size({"width": 1440, "height": 900})
        await page.wait_for_timeout(200)

        stats_txt = await page.locator("h1:has-text('音乐库') + p").inner_text()
        check("音乐库头部统计渲染", "2154 首" in stats_txt, stats_txt)

        cards = page.locator(".grid > div.group")
        n_cards = await cards.count()
        check("首屏曲目卡片渲染 (60张)", n_cards == 60, f"count={n_cards}")

        img_loaded = await page.evaluate('''() => {
            const imgs = [...document.querySelectorAll('.grid img')].slice(0, 5);
            return imgs.length > 0 && imgs.every(i => i.complete && i.naturalWidth > 0);
        }''')
        if not img_loaded:
            await page.wait_for_timeout(1500)
            img_loaded = await page.evaluate('''() => {
                const imgs = [...document.querySelectorAll('.grid img')].slice(0, 5);
                return imgs.length > 0 && imgs.every(i => i.complete && i.naturalWidth > 0);
            }''')
        check("封面图片真实解码显示 (naturalWidth>0)", img_loaded)

        await page.get_by_role("button", name="批量管理").click()
        await cards.nth(0).click()
        bar_txt = await page.locator("text=已选 1 首").inner_text()
        check("批量管理勾选卡片联动", "已选 1 首" in bar_txt)
        await page.get_by_role("button", name="退出批量").click()

        check("筛选面板含我的标签/最低评分/库状态", (
            await page.locator("label:has-text('我的标签')").count() == 1
            and await page.locator("label:has-text('最低评分')").count() == 1
            and await page.locator("label:has-text('库状态 / 来源')").count() == 1
        ))

        await page.get_by_role("button", name="添加", exact=True).click()
        modal = page.locator("div.fixed:has(h2:has-text('添加手工记录'))")
        await modal.locator("label:has-text('标题') input").fill("__UI自测曲目__")
        await modal.locator("label:has-text('艺人') input").fill("UI艺人")
        await modal.get_by_role("button", name="添加", exact=True).click()
        await page.wait_for_timeout(600)

        await page.locator("label:has-text('库状态 / 来源') select").select_option("manual")
        await page.wait_for_timeout(600)
        check("UI 切换『手工记录』筛出刚建曲目", await cards.count() == 1)

        await cards.nth(0).click()
        drawer = page.locator("div.fixed:has(h3:has-text('我的备注'))")
        await drawer.wait_for(state="visible", timeout=5000)
        await drawer.locator("textarea").fill("UI真实浏览器输入的备注")
        await drawer.get_by_role("button", name="保存备注").click()
        await page.wait_for_timeout(500)

        await drawer.get_by_role("button", name="编辑").click()
        check("手工记录抽屉编辑展开年份与风格输入框", await drawer.locator("label:has-text('年份') input").count() == 1)
        await drawer.locator("label:has-text('年份') input").fill("2025")
        await drawer.locator("label:has-text('风格') input").fill("Post-Rock")
        await drawer.get_by_role("button", name="保存", exact=True).first.click()
        await page.wait_for_timeout(600)
        check("手工记录保存后详情即时刷新", "Post-Rock" in await drawer.inner_text() and "2025" in await drawer.inner_text())

        await drawer.get_by_role("button", name="删除手工记录").click()
        await drawer.get_by_role("button", name="确认").click()
        await page.wait_for_timeout(600)
        await page.get_by_role("button", name="清空筛选").click()
        await page.wait_for_timeout(500)

        await page.get_by_role("button", name="歌单", exact=True).click()
        await page.wait_for_selector("text=收藏", timeout=10000)
        await page.locator("div.cursor-pointer:has(p:text-is('收藏'))").first.click()
        await page.wait_for_selector("a:has-text('在 Songloft 打开')", timeout=10000)
        pl_link = await page.locator("a:has-text('在 Songloft 打开')").get_attribute("href")
        check("歌单详情外链指向 /playlists/1", pl_link == "http://192.168.1.103:58091/playlists/1", pl_link)
        await page.locator("div.cursor-pointer:has(span.tabular-nums)").first.click()
        await page.wait_for_selector("a:has-text('去 Songloft')", timeout=5000)
        check("点击歌单内曲目成功弹出详情抽屉", await page.locator("a:has-text('去 Songloft')").is_visible())

        await page.goto(BASE + "/sources?tab=sync", wait_until="networkidle")
        sl_card = page.locator("div.bg-white:has(h3:text-is('Songloft'))")
        sl_txt = await sl_card.inner_text()
        check("同步源面板 Songloft 标签为『音乐』且显示 2154 在库", "音乐" in sl_txt and "视频" not in sl_txt and "2154 在库" in sl_txt, sl_txt.replace("\\n", " ")[:120])

        await page.goto(BASE + "/settings?tab=credentials", wait_until="networkidle")
        check("凭证设置页含 Songloft 凭证录入卡", await page.locator("h4:has-text('Songloft 凭证')").count() == 1)
        check("已存 Songloft 凭证显示 username:*** 掩码", "admin:***" in await page.content())

        await page.goto(BASE + "/timeline?date=2026-12-19", wait_until="networkidle")
        has_play = await page.locator("text=播放").count() > 0
        check("穿越页渲染音乐『播放』事件", has_play)
        music_ev = page.locator("text=明月杭州夜").first
        if await music_ev.count() > 0:
            await music_ev.click()
            await page.wait_for_url("**/music?q=**", timeout=5000)
            check("穿越页点击音乐条目跳转 /music?q=...", "/music?q=" in page.url, page.url)

        check("全流程浏览器 0 Console Error / PageError", len(errors) == 0, str(errors))
        check("全流程 API 0 4xx/5xx 异常响应", len(bad_responses) == 0, str(bad_responses))
        await browser.close()

    failed = [n for n, ok in checks if not ok]
    print("\\n==== BROWSER E2E:", "ALL PASS" if not failed else f"FAILED: {failed}", f"({len(checks)-len(failed)}/{len(checks)}) ====")
    if failed:
        raise SystemExit(1)

asyncio.run(run())
"""

if __name__ == "__main__":
    res = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "host",
            "-e", f"E2E_API_KEY={api_key}",
            "-e", f"E2E_CDP={cdp_url}",
            "--entrypoint", "python3",
            "allin-one:music-test", "-c", SCRIPT,
        ],
        capture_output=True, text=True, timeout=150,
    )
    print(res.stdout)
    if res.returncode != 0:
        print("STDERR:\n", res.stderr)
        raise SystemExit(res.returncode)
