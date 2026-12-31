"""按市场复查指定商品页和其他卖家的新品报价。只输出隔离证据，不触碰正式目录。"""
import argparse
import asyncio
import csv
import json
import re
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from catalog_scrape.adapters import amazon as am
from amazon_source_limits import retry_until, source_scope
from amazon_artifact_gate import parse_time, validated_limit
from amazon_offer_country_receipt import public_record

MARKETS = {m.code:m for m in [am.AMAZON_GB, am.AMAZON_ES, am.AMAZON_IT, am.AMAZON_DE]}
# 限定购买区，不从推荐区、划线价、配送费或分期月供取价。
DETAIL = r"""() => {
 const q = (s,e=document)=>e?.querySelector(s);
 const txt = e=> (e?.innerText || '').replace(/\s+/g,' ').trim();
 const vis = e=> !!(e && e.getClientRects().length && getComputedStyle(e).visibility!='hidden');
 const first = (s,e=document)=>[...(e?.querySelectorAll(s)||[])].find(vis);
 const box = first('#buybox') || first('#desktop_buybox');
 const btn = first('#add-to-cart-button',box);
 const form = btn?.closest('form');
 const total = (name)=> q('input[name="items[0.base][customerVisiblePrice]['+name+']"]',form)?.value || '';
 const cond = txt(first('#conditionInfoFeature_feature_div,#usedBuySection,#dynamicConditionInfoFeature_feature_div,#newAccordionRow .a-accordion-row',box));
 const prices = [...(box?.querySelectorAll('.priceToPay,.a-price:not(.a-text-price)')||[])].filter(vis)
    .map(p=>q('.a-offscreen',p)?.textContent?.trim()).filter(Boolean);
 const pattern=/\b(?:unavailable|cannot be shipped|nicht verfügbar|nicht auf Lager|no disponible|non disponibile|no se puede enviar|nicht .*geliefert|esaurito)\b/i;
 const avail = txt(first('#availability',box))||txt(first('#availability'));
 const title=txt(q('#productTitle'));
 return {title,
   condition_fields:[...document.querySelectorAll('[itemprop=itemCondition], [data-condition], [data-a-offer-condition],input[name*=condition i]')].filter(e=>e.closest('#buybox,#apex_desktop,#centerCol,#dp-container')&&!e.closest('#sims-consolidated-2_feature_div')).map(e=>[e.id,e.name,e.getAttribute('href')||e.content||e.getAttribute('data-condition')||e.getAttribute('data-a-offer-condition')||e.value]).filter(x=>x[2]&&x[2].length<80).slice(0,8),
   main_indicators:[...document.querySelectorAll('#buybox [id],#buybox [class],#buybox input[name]')].filter(e=>/newbuy|newprice|buynew|newAccordion|new_offer|newoffer|condition|usedbuy|usedOnly|renewed/i.test((e.id||'')+' '+e.className+' '+e.name)).map(e=>[e.id,vis(e),txt(e).slice(0,40)]).slice(0,20),
   schema_new:[...document.querySelectorAll('script[type="application/ld+json"]')].some(e=>e.textContent.includes('NewCondition')),
   doc_title:document.title.slice(0,420),
   loc:txt(q('#glow-ingress-line2'))||txt(q('#glow-ingress-block')),
   selected_size:txt(first('#inline-twister-expanded-dimension-text-size_name,#variation_size_name .selection,#variation_size_name .a-button-selected')),
   selected_style:txt(first('#inline-twister-expanded-dimension-text-style_name,#variation_style_name .selection')),
   dom_asin:(q('#ASIN')?.value||q('input[name="ASIN"]',box)?.value||'').trim(),
   form_asin:q('input[name="items[0.base][asin]"],input[name="ASIN"]',form)?.value||'',
   form_amount:total('amount'),form_currency:total('currencyCode'),form_price:total('displayString'),
   condition:cond, used:!!btn?.closest('#used_buybox_desktop,#usedOnlyBuybox,#usedbuyBox,#usedAccordionRow')||!!first('#usedOnlyBuybox,#usedBuySection',box),
   new_section:!!btn?.closest('#newAccordionRow,#newBuyBox,#new_buybox_desktop')||!!first('#newBuyBoxPrice',box),
   prices, buy:!!btn && !btn.disabled, availability:avail, unavailable:pattern.test(avail),
   seller:txt(first('#sellerProfileTriggerId,#merchantInfoFeature_feature_div .offer-display-feature-text-message,#merchant-info',box)),
   merchant:txt(first('#merchantInfoFeature_feature_div',box)).slice(0,120),
   condition_summary:txt(first('#aod-ingress-link')).slice(0,140),
   summary:txt(box).slice(0,650),
   challenge:!!q('#captchacharacters,form[action*="validateCaptcha"]')||/robot check|captcha/i.test(document.title),
   other:!!first('#buybox-see-all-buying-choices a, #aod-ingress-link')
 };
}"""

PANEL = r"""() => {
 const q=(s,e=document)=>e?.querySelector(s), txt=e=>(e?.innerText||'').replace(/\s+/g,' ').trim();
 const vis=e=>e && e.getClientRects().length && getComputedStyle(e).visibility!='hidden';
 const pathAsin=s=>String(s||'').match(/\/(?:dp|gp\/product)\/([A-Z0-9]{10})/i)?.[1]||'';
 let p=q('#aod-container'), rows=[];
 for (let el of p?.querySelectorAll('#aod-offer, #aod-pinned-offer')||[]) {
    if(!vis(el) || el.parentElement.closest('#aod-offer,#aod-pinned-offer'))continue;
    let cart=[...el.querySelectorAll('input[type=submit],button,[role=button],.a-button-input')].find(e=>vis(e)&&!e.disabled&&/add to (basket|cart)|carrello|carrito|einkaufswagen|aod-atc|add-to-cart/i.test([e.id,e.name,e.className,e.getAttribute('aria-label'),e.value,txt(e)].join(' ')));
    let actual=cart?.closest('form');
    let asinEl=q('input[name*="asin" i]',actual||el);
    let formIds=[...el.querySelectorAll('input[name*="asin" i]')].map(x=>x.value).filter(x=>/^[A-Z0-9]{10}$/.test(x));
    let ids=[...el.querySelectorAll('[data-asin]')].map(e=>e.dataset.asin).filter(z=>/^[A-Z0-9]{10}$/.test(z));
    let price=q('.a-price:not(.a-text-price) .a-offscreen',el)?.textContent?.trim();
    rows.push({condition:txt(q('#aod-offer-heading',el))||el.innerText.trim().split('\n')[0],
      raw_price:price || '',seller:txt(q('#aod-offer-soldBy a,#aod-offer-soldBy .a-col-right,#aod-offer-soldBy .a-col-right span',el)),
      action:cart?.getAttribute('aria-label')||cart?.value||'',buy:!!cart,
      asin:asinEl?.value||ids[0]||'',ids:[...new Set([...ids,...formIds])],
      summary:el.innerText.slice(0,640)});
 }
 return {title:txt(q('#aod-asin-title-text')),asin:pathAsin(q('#aod-asin-block-asin a[href*="/dp/"]')?.href)||q('#aod-asin-block-asin')?.getAttribute('data-asin')||'',rows};
}"""


def check_url(url, market, asin):
    parsed = urlsplit(url)
    return (parsed.scheme == 'https' and parsed.netloc == urlsplit(market.base_url).netloc
            and bool(re.fullmatch(r'[A-Z0-9]{10}', asin))
            and bool(re.search(r'/(?:dp|gp/product)/'+asin+r'(?:/|$)', parsed.path)))


def utcnow():
    return datetime.now(UTC).isoformat(timespec='seconds')


def checkpoint(path, data):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False) + '\n', encoding='utf8')
    temp.replace(path)


def retain_limit(path, limit):
    until=parse_time(validated_limit(limit)['notBefore'])
    if not path.exists() or until>parse_time(validated_limit(json.loads(path.read_bytes()))['notBefore']):
        checkpoint(path,limit)


async def observe(page, m, asin):
    url = m.base_url + '/dp/' + asin
    point = dict(country=m.code, asin=asin, url=url, observed_at=utcnow(), offers=[])
    try:
        resp = await page.goto(url, wait_until='domcontentloaded', timeout=38000)
        status = resp.status if resp else 0
        point['status'] = status
        if status in (401, 403, 429, 503):
            if check_url(getattr(resp,'url',''),m,asin):
                observed=datetime.now(UTC)
                until=retry_until(status,resp.headers.get('retry-after'),observed)
                if until:
                    point['sourceLimit']=dict(status=status,scope='target_document',observedAt=observed.isoformat(),
                                              notBefore=until.isoformat())
            return dict(point, state='http_stop')
        if status != 200:
            return dict(point, state='http_error')
        detail = await page.evaluate(DETAIL)
        if not detail['title']:
            # 站点可能是无输入框的单按钮导航，也可能要求人工验证。复用生产适配器，
            # 不以表单路径替代可见内容判断；验证码、重复入口或验证未完成都不采价。
            try:
                await am._checked_page_state(page, m, status, stage='catalog_detail', target_url=url, asin=asin)
                await page.locator('#productTitle').first.wait_for(timeout=4000)
            except am.AmazonCatalogIncomplete as err:
                state=await page.evaluate(am._JS_SEARCH_STATE)
                reason=am._page_rejection_reason(status,state)
                return dict(point,state='challenge' if reason in ('access_challenge','continue_shopping_interstitial') else 'unverified_landing',
                            rejection=reason or type(err).__name__,heading=(await page.title())[:80])
        await page.wait_for_timeout(450)
        detail = await page.evaluate(DETAIL)
        verified = am._delivery_postcode_matches(detail.pop('loc'), m)
        point.update(final_url=page.url.partition('?')[0],delivery_verified=verified,observed_at=utcnow(),
                     title=detail['title'],dom_asin=detail['dom_asin'],selected_size=detail['selected_size'],
                     raw=detail)
        if detail['challenge']:
            return dict(point,state='challenge')
        if not check_url(page.url,m,asin) or detail['dom_asin'] != asin:
            return dict(point,state='identity')
        if not verified:
            return dict(point,state='postcode')
        if not detail['title']:
            return dict(point,state='no_title')
        point['state']='ok'
        if detail['other']:
            save_main=vars(page).get('_offer_main_checkpoint')
            if save_main:
                save_main(point)
            try:
                # 等商品页脚本就绪后打开站点卖家面板。绝不点击下单按钮。
                link=page.locator('#buybox-see-all-buying-choices a:visible, #aod-ingress-link:visible').first
                await page.wait_for_timeout(1900)
                await link.click(timeout=10500)
                await page.locator('#aod-container #aod-offer:visible, #aod-container #aod-pinned-offer:visible').first.wait_for(state='visible',timeout=11000)
                await page.wait_for_timeout(400)
                panel=await page.evaluate(PANEL)
                fresh=await page.evaluate(DETAIL)
                if (not fresh['challenge'] and check_url(page.url,m,asin) and fresh['dom_asin']==asin and
                        fresh['title']==detail['title'] and am._delivery_postcode_matches(fresh['loc'],m)):
                    point['panel']=panel
                else:
                    if fresh['challenge']:
                        point['stop_after']='challenge'
                    elif not am._delivery_postcode_matches(fresh['loc'],m):
                        point['stop_after']='postcode'
                    point['panel_error']='identity_or_postcode'
            except Exception as err:
                point['panel_error']=type(err).__name__
                point['panel_step']=str(err).splitlines()[0][:110]
                point['panel_landed']=page.url.partition('?')[0][:115]
        return point
    except Exception as e:
        return dict(point,state='request_error',error=type(e).__name__)


def tasks(file):
    pool = {}
    with file.open(encoding='utf-8-sig',newline='') as f:
        for item in csv.DictReader(f):
            c,a=item['country'],item['asin']
            if not check_url(item['url'],MARKETS[c],a):
                raise ValueError('商品链接或市场不匹配')
            key=(c,a)
            priority=(int(item['rank']),item['reason']!='recent_price_missing',a)
            pool[key]=min(pool.get(key,priority),priority)
    return sorted(pool,key=pool.get)


async def run_market(browser,m,ids,args):
    outfile=args.directory/(m.code+'.jsonl')
    progress_path=args.directory/(m.code+'.progress.json')
    limit_path=args.directory/(m.code+'.limit.json')
    progress=dict(day=args.day,country=m.code,startedAt=utcnow(),finished=False,active=[])
    for folder in [args.directory, *(args.prior or [])]:
        prior_limit=folder/(m.code+'.limit.json')
        if prior_limit.is_file() and parse_time(validated_limit(json.loads(prior_limit.read_bytes()))['notBefore'])>datetime.now(UTC):
            raise RuntimeError('当前国家尚在本地记录的冷却期')
    done=set()
    if outfile.exists():
        for line in outfile.read_text(encoding='utf8').splitlines():
            old=json.loads(line)
            if old['observed_at'][:10]!=utcnow()[:10] or old['country']!=m.code:
                raise ValueError('只能在同一观测日和站点续跑')
            done.add(old['asin'])
    if args.prior:
        for path in args.prior:
            src=path/(m.code+'.jsonl')
            if src.exists():
                for row in src.read_text(encoding='utf-8').splitlines():
                    item=json.loads(row)
                    if item['country']!=m.code or item['observed_at'][:10]!=utcnow()[:10]:
                        raise ValueError("不能跨日续跑")
                    done.add(item['asin'])
    ids=[a for a in ids if a not in done]
    if not ids:
        progress.update(finished=True,finishedAt=utcnow())
        checkpoint(progress_path,progress)
        return
    if args.day!=utcnow()[:10]:
        raise ValueError("必须在计划当天进行观察")
    print(utcnow(),m.code,'queued',len(ids),flush=True)
    checkpoint(progress_path,progress)
    ctx=await browser.new_context(locale=m.locale,timezone_id=m.timezone)
    stopped=asyncio.Event()
    active={}
    close_task=None

    def stop(reason, asin=None, status=None):
        nonlocal close_task
        if not stopped.is_set():
            stopped.set()
            progress['stop']=dict(reason=reason,observedAt=datetime.now(UTC).isoformat())
            if asin:
                progress['stop']['asin']=asin
            if isinstance(status,int):
                progress['stop']['httpStatus']=status
            if close_task is None:
                close_task=asyncio.create_task(ctx.close())
            checkpoint(progress_path,progress)

    def record_response(response):
        status=response.status
        if status not in (401,403,429,503):
            return
        scope=source_scope(response,urlsplit(m.base_url).hostname.removeprefix('www.'))
        if not scope:
            return
        observed=datetime.now(UTC)
        until=retry_until(status,response.headers.get('retry-after'),observed)
        # 只保存最严格的解禁时刻；不落请求头、用户地址、完整URL或会话。
        if until:
            retain_limit(limit_path,dict(status=status,scope=scope,observedAt=observed.isoformat(),notBefore=until.isoformat()))
        try:
            asin=active.get(response.request.frame.page)
        except Exception:
            asin=None
        stop('http_stop',asin,status)

    ctx.on('response',record_response)
    try:
        # 依靠原生浏览器缓存保证卖家列表的脚本完整加载。
        page=await ctx.new_page()
        good=await am.set_amazon_market_location(page,m)
        receipt=vars(page).get('_amazon_popup_delivery_summary',{})
        if not good and receipt.get('result')=='state_read_error':
            # 弹窗关闭时旧文档可能已经卸载。只等当前导航完成，既不重复提交也不切换邮区。
            try:
                await page.wait_for_load_state('domcontentloaded',timeout=15000)
                await page.locator('#glow-ingress-line2:visible').first.wait_for(timeout=7000)
                state=await page.evaluate(am._JS_SEARCH_STATE)
                good=(not am._page_rejection_reason(None,state) and am._normal_market_page(state,m)
                      and am._delivery_postcode_matches(state.get('deliveryText'),m))
            except Exception:
                good=False
        if not good:
            stop('postcode')
            print(m.code,'delivery unverified',receipt.get('result','unconfirmed'),flush=True)
            raise RuntimeError(f'{m.code} 配送地未确认')
        await page.close()
        queue=asyncio.Queue()
        for a in ids: queue.put_nowait(a)
        counts=Counter()
        lock=asyncio.Lock()
        async def worker():
            pg=await ctx.new_page()
            def save_main(point):
                if stopped.is_set() or point['observed_at'][:10]!=args.day:
                    return
                record,has_price=public_record(point)
                if has_price:
                    folder=args.directory/(m.code+'.main')
                    folder.mkdir(exist_ok=True)
                    checkpoint(folder/(point['asin']+'.json'),record)
            vars(pg)['_offer_main_checkpoint']=save_main
            while not stopped.is_set() and not queue.empty():
                async with lock:
                    if queue.empty() or stopped.is_set():break
                    asin=queue.get_nowait()
                    await asyncio.sleep(3.0)
                if stopped.is_set():break
                if args.day != utcnow()[:10]:
                    stop('day_changed',asin)
                    break
                active[pg]=asin
                progress['active']=sorted(active.values())
                checkpoint(progress_path,progress)
                row=await observe(pg,m,asin)
                if row.get('sourceLimit'):
                    retain_limit(limit_path,row['sourceLimit'])
                if stopped.is_set():
                    break
                if row['observed_at'][:10] != args.day or utcnow()[:10] != args.day:
                    stop('day_changed',asin)
                    break
                # 不归档邮编、会话、调试属性或站点中转页。仅保留本市场购买区证据。
                for name in ('panel_landed','panel_step','heading'):
                    row.pop(name,None)
                if 'raw' in row:
                    for name in ('condition_fields','schema_new','main_indicators'):
                        row['raw'].pop(name,None)
                if row['state']!='ok':
                    row={key:row[key] for key in ('country','asin','observed_at','status','state','rejection') if key in row}
                counts[row['state']]+=1
                with outfile.open('a',encoding='utf-8',newline='') as fp:
                    fp.write(json.dumps(row,ensure_ascii=False)+'\n')
                active.pop(pg,None)
                progress['active']=sorted(active.values())
                checkpoint(progress_path,progress)
                n=sum(counts.values())
                if n%5==0 or n<=2 or row['state']!='ok':
                    print(utcnow(),m.code,n,len(ids),dict(counts),flush=True)
                if row['state'] in ('http_stop','challenge','postcode'):
                    stop(row['state'],asin,row.get('status'))
                elif row.get('stop_after') in ('challenge','postcode'):
                    stop(row['stop_after'],asin,row.get('status'))
            await pg.close()
        await asyncio.gather(*(worker() for _ in range(args.parallel)))
        if stopped.is_set() or not queue.empty():
            raise RuntimeError(f'{m.code} 任务未完整，未访问 {queue.qsize()}')
        progress.update(finished=True,finishedAt=utcnow())
        checkpoint(progress_path,progress)
    finally:
        if close_task is None:
            await ctx.close()
        else:
            await close_task


async def main(args):
    args.directory.mkdir(exist_ok=True,parents=True)
    jobs=tasks(args.targets)
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        try:
            jobs_by_site=[run_market(browser,m,[a for c,a in jobs if c==m.code][:args.limit],args)
                          for m in MARKETS.values() if m.code in args.countries]
            results=await asyncio.gather(*jobs_by_site,return_exceptions=True)
            if any(isinstance(e,BaseException) for e in results):
                raise RuntimeError([(type(e).__name__,str(e)[:120]) for e in results if isinstance(e,BaseException)])
        finally:
            await browser.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day',default=utcnow()[:10],help='当日 UTC 日期，跨日停止')
    parser.add_argument('--targets',type=Path,required=True)
    parser.add_argument('--directory',type=Path,required=True)
    parser.add_argument('--prior',type=Path,nargs='+')
    parser.add_argument('--parallel',type=int,choices=[1,2],default=1)
    parser.add_argument('--limit',type=int)
    parser.add_argument('--countries',nargs='+',choices=MARKETS,default=list(MARKETS))
    asyncio.run(main(parser.parse_args()))
