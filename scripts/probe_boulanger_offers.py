"""少量真实页面的只读验收。运行结果写入日志，不进入价格、映射或发布流程。"""
import asyncio
import json

from playwright.async_api import Error as PlaywrightError, async_playwright

from monitor_prices.adapters.boulanger import BoulangerAdapter
from monitor_prices.boulanger_identity import is_tv_facet, product_ref
from monitor_prices.core import launch_scraper_browser, new_scraper_context


SAMPLES = (
    ("TCL", "65C8L", "TV TCL 65C89L", "1238872", True),
    ("Samsung", "65Q7F", "TV QLED SAMSUNG TQ65Q7F5", "1221676", True),
    ("LG", "48C5", "TV OLED LG 48C5", "1220720", False),
    ("LG", "50QNED85A", "TV LG 50QNED85A", "1220650", False),
    ("Samsung", "115MR95F", "TV Samsung 115MR95F", "1228825", False),
    ("Hisense", "116UXQ", "TV Hisense 116UXQ", "1229418", False),
    ("TCL", "43P6K", "TV TCL 43P6K", "1228145", False),
)


async def describe_http_error(response):
    """用固定错误类别区分请求格式、服务和访问限制，不记录网页正文或用户标识。"""
    if response is None:
        return {"error_class": "no_http_response"}
    body = (await response.body())[:12000].decode("utf-8", errors="replace").casefold()
    for category, markers in (
        ("request_headers", ("header or cookie too large", "request header fields too large",
                             "invalid header", "malformed request")),
        ("access_control", ("captcha", "access denied", "verify you are human", "security challenge",
                            "unusual traffic", "accès refusé", "robot", "incapsula")),
        ("service_unavailable", ("temporarily unavailable", "service unavailable", "maintenance")),
        ("bad_request", ("bad request", "mauvaise requête", "requête incorrecte")),
    ):
        if any(marker in body for marker in markers):
            return {"error_class": category}
    return {"error_class": "unclassified_http_error"}


async def run():
    issues = []
    adapter = BoulangerAdapter()
    async with async_playwright() as playwright:
        # 探测与正常日抓共用启动及区域配置，避免两套浏览器产生不同结果。
        browser = await launch_scraper_browser(playwright)
        context = await new_scraper_context(browser, country="FR", locale_override=adapter.locale_override)
        for brand, model, retail_title, ref, expected_offer in SAMPLES:
            url = "https://www.boulanger.com/ref/" + ref
            sku = {"brand": brand, "product_name": model, "reference_title": retail_title, "url": url}
            page = await context.new_page()
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=35000)
                if not response or not response.ok:
                    status = response.status if response else None
                    print(json.dumps({"ref": ref, "model": model, "landed": page.url,
                                      "http_status": status, "reason": "http_error",
                                      **(await describe_http_error(response))}), flush=True)
                    issues.append(f"{model}: HTTP {status}")
                    continue
                await page.locator("h1").first.wait_for(state="visible", timeout=18000)
                # 商品详情可能在 hydration 后才显示主购买区，沿用生产核价接口逐次检查。
                for attempt in range(6):
                    offer, reason = await adapter.verified_product_offer(page, sku)
                    if offer or reason == "wrong_landing_page" or attempt == 5:
                        break
                    await page.wait_for_timeout(750)
                result = {"ref": ref, "model": model, "landed": page.url, "reason": reason}
                if offer:
                    result.update(price=offer["Price"], seller=offer["Seller"],
                                  condition=offer["Condition"], availability=offer["Availability"])
                    if (product_ref(page.url) != ref or offer["Source Ref"] != ref
                            or offer["Condition"] != "new" or offer["Availability"] != "in_stock"
                            or not offer["Seller"] or not offer["Price"] > 0):
                        issues.append(f"{model}: 商品证据不完整")
                if expected_offer and not offer:
                    issues.append(f"{model}: 样本没有可核验的新品报价 ({reason})")
                if not expected_offer and (offer or reason != "wrong_landing_page" or not is_tv_facet(page.url)):
                    issues.append(f"{model}: 未能验证失效商品跳转到分类页并被拒收")
                print(json.dumps(result, ensure_ascii=False), flush=True)
            except PlaywrightError as exc:
                print(json.dumps({"ref": ref, "model": model, "landed": page.url,
                                  "reason": type(exc).__name__}), flush=True)
                issues.append(f"{model}: {type(exc).__name__}")
            finally:
                await page.close()
        await browser.close()
    if issues:
        raise SystemExit("\n".join(issues))


if __name__ == "__main__":
    asyncio.run(run())
