"""真实Chromium合成页面回归：强制离线，验证实际JS/主文档导航，不模拟检测flags。"""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from monitor_prices.adapters.currys import CurrysAdapter, CurrysPdpGuard, currys_navigation_state, track_currys_document, wait_currys_automatic_check
from monitor_prices.adapters import currys as monitor_module
from monitor_prices.prices_io import FrozenPriceHistory
from monitor_prices import run_daily
from catalog_scrape.adapters import currys as catalog_module

PRODUCT = 'https://www.currys.co.uk/products/lg-tv-10284267.html'
CATALOG = 'https://www.currys.co.uk/tv-and-audio/televisions/tvs?start=50&sz=50'
NORMAL_PRODUCT = '''<title>LG television</title><meta property="product:price:amount" content="100.00">
<meta property="product:price:currency" content="GBP"><h1>LG television</h1>
<label><input type="checkbox">Compare this television</label><label><input type="checkbox">Add soundbar bundle</label>'''
NORMAL_CATALOG = '''<title>TVs | Currys</title><h1>TVs</h1><label><input type="checkbox">Brand filter</label>
<div class="product-item-element"><a href="/products/lg-tv-10284267.html">LG 55 television</a>
<span class="price"><span class="sales"><span class="value">£100.00</span></span></span></div>'''


def automatic(script='', extra=''):
    return ("<title>Just a moment...</title><h1>Bear with us!</h1>"
            "<h2>We're just checking the security of your connection before letting you onto our site.</h2>"
            "<p>Please give us up to 5 seconds to complete this check</p>" + extra + script)


async def make_fixture(playwright, mode, *, kind='product', timing=None):
    from playwright.async_api import Error
    try:
        browser = await playwright.chromium.launch(headless=True)
    except Error as exc:
        if "Executable doesn't exist" in str(exc):
            pytest.skip('离线真实DOM回归需要预装Chromium；此环境尚未安装')
        raise
    context = await browser.new_context(offline=True, service_workers='block')
    page = await context.new_page()
    url = PRODUCT if kind == 'product' else CATALOG
    normal = NORMAL_PRODUCT if kind == 'product' else NORMAL_CATALOG
    traffic = {'documents': 0, 'subresources': 0, 'external_allowed': 0}

    async def route_handler(route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.hostname != 'www.currys.co.uk':
            await route.abort()
            return
        if request.resource_type != 'document':
            traffic['subresources'] += 1
            if parsed.path == '/delay.js':
                await asyncio.sleep(0.3)
            if parsed.path == '/late.js':
                if timing:
                    await timing.finish_script.wait()
                else:
                    await asyncio.sleep(1.0)
            try:
                await route.fulfill(status=200, content_type='text/javascript', body='/* offline fixture */')
            except Error:
                pass  # 原文档已被自然导航替换。
            return
        traffic['documents'] += 1
        number = traffic['documents']
        if mode in {'normal', 'normal_captcha', 'normal_turnstile', 'normalized_catalog'} or (number > 1 and mode in {'automatic', 'delayed_dom', 'retry', 'wrong_target', 'delayed_200', 'late_dom', 'in_flight_retry'}):
            status, body = 200, normal
            if timing and number > 1:
                timing.request_started.set()
                await timing.release_document.wait()
            elif number > 1 and mode in {'delayed_200', 'in_flight_retry'}:
                await asyncio.sleep(0.6)
            if number > 1 and mode == 'late_dom':
                body += '<script src="/late.js"></script>'
            if mode == 'normalized_catalog':
                body = body.replace('TVs | Currys', 'TVs - Cheap Television Deals | Currys - Page 4')
                body += '<script>history.replaceState({},"","?page=4&sz=48&token=do-not-save-this-value")</script>'
            if mode == 'normal_captcha':
                body += '<label>Entry<input name="captcha_code" type="text"></label>'
            if mode == 'normal_turnstile':
                body += '<div class="cf-turnstile" style="width:200px;height:50px">Entry</div>'
        elif mode == 'hard_block':
            status, body = 403, '<title>Attention Required!</title><h1>Sorry, you have been blocked</h1>'
        elif mode == 'manual':
            status, body = 403, automatic(extra='<label><input type="checkbox">Verify you are human</label>')
        elif mode == 'connection_checkbox':
            status, body = 403, automatic(extra='<label><input type="checkbox">Continue</label>')
        elif mode == 'rate_limited':
            status, body = 429, '<title>Too many requests</title>'
        else:
            script = ''
            if timing:
                script = '<script>addEventListener("fixture:next",()=>location.reload(),{once:true})</script>'
            elif mode == 'automatic':
                script = '<script>setTimeout(()=>location.reload(),80)</script>'
            elif mode in {'delayed_200', 'late_dom', 'in_flight_retry'}:
                script = '<script>setTimeout(()=>location.reload(),160)</script>'
            elif mode == 'delayed_dom':
                script = '<script>setTimeout(()=>location.reload(),80)</script><script src="/delay.js"></script>'
            elif mode == 'wrong_target':
                destination = '/products/another-tv-10289999.html' if kind == 'product' else '/tv-and-audio/televisions/tvs?start=0&sz=50'
                script = f'<script>setTimeout(()=>location.replace({destination!r}),80)</script>'
            elif mode == 'dom_only':
                script = '<script>setTimeout(()=>{document.title="LG television";document.body.innerHTML="<h1>LG TV £100</h1>"},50)</script>'
            elif mode == 'subresource_only':
                script = '<script>fetch("/resource").then(()=>{document.title="LG television";document.body.innerHTML="<h1>LG TV £100</h1>"})</script>'
            status, body = 403, automatic(script)
        await route.fulfill(status=status, content_type='text/html; charset=utf-8', body=body)
    await context.route('**/*', route_handler)
    return browser, context, page, url, traffic


@pytest.mark.parametrize('kind,mode,verified,documents', [
    ('product', 'automatic', True, 2), ('product', 'delayed_dom', True, 2),
    ('product', 'dom_only', False, 1), ('product', 'subresource_only', False, 1),
    ('product', 'wrong_target', False, 2), ('product', 'manual', False, 1),
    ('product', 'hard_block', False, 1), ('product', 'rate_limited', False, 1),
    ('product', 'normal', True, 1), ('product', 'connection_checkbox', False, 1),
    ('product', 'normal_captcha', False, 1), ('product', 'normal_turnstile', False, 1),
    ('catalog', 'automatic', True, 2), ('catalog', 'wrong_target', True, 2),
    ('catalog', 'normal', True, 1), ('catalog', 'connection_checkbox', False, 1),
])
def test_real_dom_requires_new_main_200_and_exact_target(tmp_path, monkeypatch, kind, mode, verified, documents):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('FAILURE_EVIDENCE_DIR', str(tmp_path / 'failures'))
    async def exercise():
        async with async_playwright() as playwright:
            browser, context, page, url, traffic = await make_fixture(playwright, mode, kind=kind)
            try:
                response = await page.goto(url, wait_until='commit')
                report = await wait_currys_automatic_check(page, requested_url=url, initial_status=response.status,
                                                          expected_kind=kind, timeout_seconds=0.6, remaining_navigations=1)
                assert report['target_verified'] is verified
                assert report['navigation_count'] == documents
                assert traffic['documents'] == documents and traffic['external_allowed'] == 0
                assert await page.evaluate('navigator.onLine') is False
                if verified:
                    assert report['final_status'] == 200
                if mode in {'dom_only', 'subresource_only'}:
                    assert report['final_status'] == 403
                if mode in {'manual', 'hard_block', 'rate_limited'}:
                    assert not report['retry_allowed']
                if mode == 'normal':
                    assert report['human_controls'] is False
                if mode in {'normal_captcha', 'normal_turnstile', 'connection_checkbox'}:
                    assert report['human_controls'] is True and not report['retry_allowed']
                if mode == 'automatic':
                    assert report['automatic_check']
                    assert report['outcome'] == 'recovered'
                    initial = Path(report['initial_evidence_path'])
                    assert initial.is_relative_to(tmp_path / 'failures')
                    detail = json.loads(initial.read_text(encoding='utf-8'))
                    assert detail['stage'] == 'initial_connection_check'
                    assert detail['reason'] == 'automatic_connection_check_pending'
                if kind == 'catalog' and mode == 'wrong_target':
                    assert report['pagination']['position_verified'] is False
            finally:
                await browser.close()
    asyncio.run(exercise())


@pytest.mark.parametrize('mode,success,documents', [('automatic', True, 2), ('retry', True, 2),
    ('never', False, 2), ('manual', False, 1), ('hard_block', False, 1), ('wrong_target', False, 2)])
def test_real_pdp_recovery_counts_only_final_sku_refusal(tmp_path, monkeypatch, mode, success, documents):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('FAILURE_EVIDENCE_DIR', str(tmp_path / 'failures'))
    monkeypatch.setenv('PRICE_ARTIFACTS_DIR', str(tmp_path / 'prices'))
    monkeypatch.setattr(run_daily.random, 'uniform', lambda *args: 0)
    real_wait = wait_currys_automatic_check
    async def short_wait(*args, **kwargs):
        return await real_wait(*args, **{**kwargs, 'timeout_seconds': 0.4})
    monkeypatch.setattr(run_daily, 'wait_currys_automatic_check', short_wait)
    adapter = CurrysAdapter()
    adapter.wait_selectors, adapter.cookie_accept_selectors = (), ()
    monkeypatch.setattr(run_daily, 'get_adapter', lambda _: adapter)
    async def exercise():
        async with async_playwright() as playwright:
            browser, context, page, url, traffic = await make_fixture(playwright, mode)
            async def existing_context(*args, **kwargs):
                # process_sku使用自己的新page；关闭fixture预建页避免多余浏览器资源。
                return context
            monkeypatch.setattr(run_daily, '_new_context', existing_context)
            try:
                await page.close()
                hist = FrozenPriceHistory({}, {})
                hist.currys_pdp_guard = CurrysPdpGuard()
                for index in range(5):
                    hist.currys_pdp_guard.observe({'product_name': f'prior{index}', 'country': 'GB'}, http_status=403, reason='access_blocked')
                sku = {'brand': 'LG', 'product_name': '55TEST', 'country': 'GB', 'platform': 'Currys', 'url': url}
                result = await run_daily.process_sku(asyncio.Semaphore(1), browser, sku, hist)
                assert (result['Status'] == 'Success') is success
                assert traffic['documents'] == documents
                if success:
                    assert result['Price'] == 100.0
                    assert not hist.currys_pdp_guard.stopped
                    assert hist.currys_pdp_guard.report()['connection_recovery']['restored'] == 1
                    assert hist.currys_pdp_guard.report()['connection_recovery']['entries'][-1]['outcome'] == 'recovered'
                elif mode == 'wrong_target':
                    assert result['Status'] == 'Failed: redirect_unverified'
                    assert not hist.currys_pdp_guard.stopped
                else:
                    assert hist.currys_pdp_guard.stopped
                    assert hist.currys_pdp_guard.report()['outcomes']['access_blocked'] == 6
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_catalog_natural_recovery_consumes_second_navigation_budget(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('FAILURE_EVIDENCE_DIR', str(tmp_path / 'failures'))
    adapter = catalog_module.CurrysCatalogAdapter()
    real_wait = wait_currys_automatic_check
    async def short_wait(*args, **kwargs):
        return await real_wait(*args, **{**kwargs, 'timeout_seconds': 0.6})
    monkeypatch.setattr(catalog_module, 'wait_currys_automatic_check', short_wait)
    async def exercise():
        async with async_playwright() as playwright:
            browser, context, page, _, traffic = await make_fixture(playwright, 'automatic', kind='catalog')
            try:
                await page.close()
                adapter._catalog_context = context
                status, cards = await adapter._scrape_page(browser, 50, navigation_budget=2)
                assert status == 200 and len(cards) == 1
                assert traffic['documents'] == 2
                assert adapter._last_page_info['initial_http_status'] == 403
                assert adapter._last_page_info['http_status'] == 200
                assert adapter._last_page_info['navigation_count'] == 2
                assert not adapter._last_page_info['retryable']
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_catalog_final_budget_keeps_initial_evidence_before_close(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('FAILURE_EVIDENCE_DIR', str(tmp_path / 'failures'))
    adapter = catalog_module.CurrysCatalogAdapter()
    async def exercise():
        async with async_playwright() as playwright:
            browser, context, page, _, traffic = await make_fixture(playwright, 'never', kind='catalog')
            try:
                await page.close()
                adapter._catalog_context = context
                status, cards = await adapter._scrape_page(browser, 50, navigation_budget=1)
                assert status == 403 and cards == []
                assert traffic['documents'] == 1
                assert adapter._last_page_info['navigation_count'] == 1
                assert adapter._last_page_info['connection_recovery']['page_closed_for_budget']
                recovery = adapter._last_page_info['connection_recovery']
                assert recovery['outcome'] == 'unresolved'
                initial = Path(recovery['initial_evidence_path'])
                assert initial.is_relative_to(tmp_path / 'failures')
                document = json.loads(initial.read_text(encoding='utf-8'))
                assert document['stage'] == 'initial_connection_check'
                assert document['screenshot']['status'] == 'saved'
                assert (initial.parent / document['screenshot']['file']).exists()
            finally:
                await browser.close()
    asyncio.run(exercise())


@pytest.mark.parametrize('observer_available,reason,error_type', [
    (True, 'dom_read_error', 'ValueError'),
    (False, 'navigation_observer_error', 'TypeError'),
])
def test_catalog_200_read_failure_keeps_http_status_without_claiming_challenge(monkeypatch, observer_available, reason, error_type):
    adapter = catalog_module.CurrysCatalogAdapter()
    page = SimpleNamespace(
        url=CATALOG, on=MagicMock() if observer_available else AsyncMock(),
        goto=AsyncMock(return_value=SimpleNamespace(status=200)),
        wait_for_load_state=AsyncMock(), evaluate=AsyncMock(side_effect=ValueError('broken product DOM')),
        close=AsyncMock(),
    )
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    monkeypatch.setattr(adapter, '_new_context', AsyncMock(return_value=context))
    capture = AsyncMock()
    monkeypatch.setattr(catalog_module, 'capture_catalog_failure', capture)
    status, rows = asyncio.run(adapter._scrape_page(object(), 50))
    assert status == 0 and rows == []
    info = adapter._last_page_info
    assert info['http_status'] == 200 and not info['blocked']
    assert info['reason'] == reason and info['error_type'] == error_type
    assert info['connection_recovery']['outcome'] == 'unresolved'
    assert capture.await_args.kwargs['http_status'] == 200
    assert capture.await_args.kwargs['reason'] == reason
    context.close.assert_awaited_once()


@pytest.mark.parametrize('mode', ['delayed_200', 'late_dom'])
def test_real_new_200_has_independent_ready_budget_after_automatic_budget(tmp_path, monkeypatch, mode):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('FAILURE_EVIDENCE_DIR', str(tmp_path / 'failures'))
    async def exercise():
        timing = SimpleNamespace(request_started=asyncio.Event(), release_document=asyncio.Event(), finish_script=asyncio.Event())
        timeout = 0.25
        async with async_playwright() as playwright:
            browser, context, page, url, traffic = await make_fixture(playwright, mode, timing=timing)
            async def on_initial_capture(*args, **kwargs):
                # 在已记录首个本地合成文档之后才触发后续导航，避免浏览器启动与定时器抢跑。
                await page.evaluate('dispatchEvent(new Event("fixture:next"))')
                await asyncio.wait_for(timing.request_started.wait(), timeout=5)
                # 两种模式都故意在首阶段预算到期之后才交付第二份文档。
                asyncio.get_running_loop().call_later(timeout + 0.2, timing.release_document.set)
            capture = AsyncMock(side_effect=on_initial_capture)
            monkeypatch.setattr(monitor_module, 'capture_failure', capture)
            try:
                track_currys_document(page)
                response = await page.goto(url, wait_until='domcontentloaded')
                report = await wait_currys_automatic_check(page, requested_url=url, initial_status=response.status,
                    timeout_seconds=timeout, normal_ready_timeout_seconds=6, remaining_navigations=1)
                capture.assert_awaited_once()
                assert report['target_verified'] and report['final_status'] == 200, report
                assert report['navigation_count'] == report['committed_documents'] == 2
                assert traffic['documents'] == 2 and traffic['external_allowed'] == 0
                if mode == 'late_dom':
                    assert await page.evaluate('document.readyState') == 'loading', '商品已可读，无须把迟到的DOMContentLoaded当硬门槛'
                (tmp_path / 'synthetic-evidence.json').write_text(json.dumps({
                    'synthetic': True, 'mode': mode, 'context_offline': not await page.evaluate('navigator.onLine'),
                    'traffic': traffic, 'recovery': report}, ensure_ascii=False, indent=2), encoding='utf-8')
            finally:
                timing.release_document.set()
                timing.finish_script.set()
                await browser.close()
    asyncio.run(exercise())


def test_real_in_flight_auto_navigation_is_adopted_without_second_active_goto(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('FAILURE_EVIDENCE_DIR', str(tmp_path / 'failures'))
    monkeypatch.setenv('PRICE_ARTIFACTS_DIR', str(tmp_path / 'prices'))
    monkeypatch.setattr(monitor_module, 'capture_failure', AsyncMock(return_value=None))
    monkeypatch.setattr(run_daily.random, 'uniform', lambda *args: 0.3)
    real_wait = wait_currys_automatic_check
    observed = []
    async def short_wait(page, **kwargs):
        observed.append(currys_navigation_state(page))
        return await real_wait(page, **{**kwargs, 'timeout_seconds': 0.1, 'normal_ready_timeout_seconds': 1.2})
    monkeypatch.setattr(run_daily, 'wait_currys_automatic_check', short_wait)
    adapter = CurrysAdapter()
    adapter.wait_selectors, adapter.cookie_accept_selectors = (), ()
    monkeypatch.setattr(run_daily, 'get_adapter', lambda _: adapter)
    async def exercise():
        async with async_playwright() as playwright:
            browser, context, page, url, traffic = await make_fixture(playwright, 'in_flight_retry')
            try:
                await page.close()
                monkeypatch.setattr(run_daily, '_new_context', AsyncMock(return_value=context))
                hist = FrozenPriceHistory({}, {})
                hist.currys_pdp_guard = CurrysPdpGuard()
                sku = {'brand': 'LG', 'product_name': '55TEST', 'country': 'GB', 'platform': 'Currys', 'url': url}
                result = await run_daily.process_sku(asyncio.Semaphore(1), browser, sku, hist)
                assert result['Status'] == 'Success' and result['Price'] == 100
                assert traffic['documents'] == 2 and traffic['external_allowed'] == 0
                assert hist.currys_pdp_guard.report()['requests_started']['price_lookup'] == 1
                assert any(state['in_flight'] and state['navigation_count'] == 2 and state['committed_documents'] == 1 for state in observed)
                (tmp_path / 'synthetic-evidence.json').write_text(json.dumps({
                    'synthetic': True, 'mode': 'in_flight_retry', 'traffic': traffic, 'states_before_wait': observed,
                    'result': result, 'guard': hist.currys_pdp_guard.report()}, ensure_ascii=False, indent=2), encoding='utf-8')
            finally:
                await browser.close()
    asyncio.run(exercise())


def test_real_normalized_catalog_keeps_prices_and_safe_pagination_evidence(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('FAILURE_EVIDENCE_DIR', str(tmp_path / 'failures'))
    adapter = catalog_module.CurrysCatalogAdapter()
    async def exercise():
        async with async_playwright() as playwright:
            browser, context, page, _, traffic = await make_fixture(playwright, 'normalized_catalog', kind='catalog')
            try:
                await page.close()
                adapter._catalog_context = context
                status, cards = await adapter._scrape_page(browser, 150)
                assert status == 200 and cards[0]['price'] == '£100.00'
                info = adapter._last_page_info
                assert info['connection_recovery']['target_verified'] and not info['blocked']
                pagination = info['pagination']
                assert pagination['requested'] == {'start': 150, 'sz': 50, 'page': None}
                assert pagination['actual'] == {'start': None, 'sz': 48, 'page': 4}
                assert pagination['title_page'] == 4 and not pagination['position_verified']
                assert 'do-not-save-this-value' not in json.dumps(info)
                assert traffic['documents'] == 1 and traffic['external_allowed'] == 0
                (tmp_path / 'synthetic-evidence.json').write_text(json.dumps({
                    'synthetic': True, 'mode': 'normalized_catalog', 'traffic': traffic,
                    'page_info': info, 'observed_cards': cards}, ensure_ascii=False, indent=2), encoding='utf-8')
            finally:
                await browser.close()
    asyncio.run(exercise())


@pytest.mark.parametrize('priced_items,requested_items,accepted', [(300, 383, True), (299, 383, False), (300, 600, False)])
def test_unverified_weekly_position_keeps_daily_batch_under_original_gates(monkeypatch, priced_items, requested_items, accepted):
    urls = [f'https://www.currys.co.uk/products/tcl-tv-{10280000 + index}.html' for index in range(requested_items)]
    catalog = SimpleNamespace(catalog_report={'complete': False, 'blocked': False, 'rate_limited': False,
                                              'missing_pages': [], 'pagination_unverified_pages': [150, 200]})
    catalog.fetch_catalog_from_browser = AsyncMock(return_value=[
        SimpleNamespace(url=url, price_hint_eur=500.0) for url in urls[:priced_items]])
    monkeypatch.setattr(catalog_module, 'CurrysCatalogAdapter', lambda: catalog)
    monkeypatch.setenv('CURRYS_BATCH_MIN_ITEMS', '300')
    monkeypatch.setenv('CURRYS_BATCH_MIN_COVERAGE', '0.55')
    adapter = CurrysAdapter()
    prices = asyncio.run(adapter.prepare_batch_prices(object(), [{'url': url} for url in urls]))
    assert bool(prices) is accepted
    assert len(prices) == (priced_items if accepted else 0)
    assert adapter.catalog_report['complete'] is False
    assert adapter.catalog_report['pagination_unverified_pages'] == [150, 200]
