"""将只读的主报价和卖家面板证据转成逐卖家、逐商品的可复核记录。"""
import argparse
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit

HOST={'DE':'www.amazon.de','IT':'www.amazon.it','ES':'www.amazon.es','GB':'www.amazon.co.uk'}
NEW=r'(?:new|neu|neuware|nuevo|nueva|nuovo|nuova)'
USED=re.compile(r'used|renewed|usedlike|gebraucht|refurbish|renewal|usato|usata|seconda mano|segunda mano|2[ªaº°]\s*mano|reacondicionad|ricondizionat|wie neu|like new|como nuev|come nuov|open.box|reconditioned|usad[oa]|segunda\s*man|b.ware|generalüberholt|zweite hand|occasion', re.I)
BAD=re.compile(r'preis pro monat|al mese|per month|\/month|can.t be delivered|cannot be (?:shipped|delivered)|currently unavailable|derzeit nicht verfügbar|no disponible|non disponibile|nicht .*geliefert werden|out of stock|usualmente no disponible|non può essere spedito',re.I)


def clean(text):
    return ' '.join(unicodedata.normalize('NFKC',str(text or '')).split())


def money(raw,currency):
    """只收当地格式且带币种的独立金额，不从合计或促销说明中猜价。"""
    text=clean(raw).replace(' ','')
    if currency=='GBP':
        if not re.fullmatch(r'£(?:[1-9]\d{0,2}(?:,\d{3})+|\d+)(?:\.\d{1,2})?',text):
            return None
        text=text[1:].replace(',','')
    elif currency=='EUR':
        if not re.fullmatch(r'(?:[1-9]\d{0,2}(?:\.\d{3})+|\d+)(?:,\d{1,2})?€',text):
            return None
        text=text[:-1].replace('.','').replace(',','.')
    else:
        return None
    number=Decimal(text)
    return float(number) if 0<number<=100000 else None


def origin(raw,host,asin):
    u=urlsplit(raw)
    return (u.scheme=='https' and u.netloc==host and
            re.search(r'/(?:dp|gp/product)/'+re.escape(asin)+r'(?:/|$)',u.path) is not None)


def main_offer(d,asin,currency):
    if not d.get('buy') or d.get('unavailable') or d.get('form_asin')!=asin:
        return None,'no_matching_cart'
    if d.get('form_currency')!=currency:
        return None,'cart_currency'
    if d.get('used') or USED.search(clean(d.get('condition'))) or USED.search(clean(d.get('summary'))):
        return None,'used_main'
    if BAD.search(clean(d.get('availability'))):
        return None,'not_available'
    num=money(d.get('form_price'),currency)
    try:
        equal=num is not None and Decimal(str(num))==Decimal(d.get('form_amount',''))
    except (InvalidOperation,TypeError):
        equal=False
    if not equal or {money(t,currency) for t in d.get('prices',[])}!={num}:
        return None,'price_mismatch'
    # 主报价必须标明新品。汇总卡 “New (n) from” 不能确认哪位卖家的商品成色。
    box=clean(d.get('summary'))
    direct=re.match(r'^(?:Buy New|Neu kaufen|Acquista nuovo|Comprar nuevo|Comprar Nuevo|Compra nuevo|Compra Nuovo)\b',box,re.I)
    new_label=re.fullmatch(NEW,clean(d.get('condition')),re.I)
    if direct:
        text=direct[0]
    elif new_label:
        text=new_label[0]
    else:
        return None,'new_not_proven'
    seller=clean(d.get('seller'))
    if not seller or len(seller)>100:
        return None,'no_seller'
    return dict(offer_asin=asin,source='main',condition='new',condition_text=text,availability='available',
                seller=seller,currency=currency,price_local=num,shipping=None),''


def panel_offer(o,asin,currency):
    if o.get('asin')!=asin or set(o.get('ids') or [])-{asin}:
        return None,'other_identity'
    cond=clean(o.get('condition'))
    if not re.fullmatch(NEW,cond,re.I) or USED.search(cond):
        return None,'other_not_new'
    if not o.get('buy') or BAD.search(clean(o.get('summary'))):
        return None,'no_order_button'
    num=money(o.get('raw_price'),currency)
    action=clean(o.get('action'))
    # 卖家报价只有在同一个可购买表单内金额、商品与卖家一致时才可提交验收。
    # 卖家面板在部分国家不生成 a-offscreen。仅使用本卡成色后紧邻的价格行，
    # 并与同卡购买按钮的商品原价、卖家同时复核，避免误取划线价和运费。
    lines=[clean(x) for x in (o.get('summary') or '').splitlines() if clean(x)]
    if num is None and not clean(o.get('raw_price')) and cond in lines:
        start=lines.index(cond)+1
        if start<len(lines):
            found=re.match(r'^(£[\d,.]+|[\d.,]+\s*€)(?=\s|$)',lines[start])
            if found:num=money(found[1],currency)
    if num is None:
        return None,'other_price'
    listed=clean(o.get('seller'))
    # DOM 卖家姓名旁可附星级和反馈，先剥离明确的评级文案，再做全名比较。
    listed=re.split(r'\s+(?:Seller rating is|La puntuación del vendedor es|Die Verkäuferbewertung liegt bei|La valutazione del venditore è)\s+\d',listed,flags=re.I)[0]
    if not listed:
        return None,'other_unknown_seller'
    match=re.match(r'^(?:Add to basket from seller|In den Einkaufswagen vom Verkäufer|Aggiungi al carrello dal venditore|Añade al carrito del vendedor)\s+(.+?)\s+(?:and price|und Preis|con prezzo|por un precio de)\s*(.+)$',action,re.I)
    if match:
        if money(match[2],currency)!=num:
            return None,'other_price_mismatch'
        if listed.casefold()!=match[1].casefold():
            return None,'other_seller_mismatch'
        listed=match[1]
    else:
        return None,'other_button_unconfirmed'
    if not listed or len(listed)>100:
        return None,'other_unknown_seller'
    return dict(offer_asin=asin,source='other',condition='new',condition_text=cond,seller=listed,
                currency=currency,price_local=num,shipping=None,availability='available'),''


def normalize(point):
    obj={k:v for k,v in point.items() if k not in ('raw','panel','offers')}
    obj.update(offers=[],checks=[])
    d=point.get('raw') or {}
    c=point.get('country')
    a=point.get('asin','')
    currency='GBP' if c=='GB' else 'EUR'
    if point.get('state')!='ok':
        return obj
    if not (c in HOST and re.fullmatch('[A-Z0-9]{10}',a) and point.get('status')==200
            and point.get('delivery_verified') is True and not d.get('challenge')
            and all(origin(point.get(k,''),HOST[c],a) for k in ('url','final_url'))
            and point.get('dom_asin')==d.get('dom_asin')==a
            and point.get('title')==d.get('title') and point.get('selected_size')==d.get('selected_size')):
        obj['state']='identity_or_delivery_unverified'
        return obj
    obj['selected_style']=d.get('selected_style','')
    base=clean(d['title'])
    title=clean(re.split(r'\s*:\s*Amazon\.(?:it|co\.uk|de|es)\b', d.get('doc_title',''))[0])
    pt=clean((point.get('panel') or {}).get('title'))
    if pt.startswith(base+' | '):
        obj['title']=pt
    elif title.startswith(base+' | '):
        obj['title']=title
    if title and title!=clean(obj['title']):
        obj['document_title']=title
    if pt:
        obj['panel_title']=pt
    offer,msg=main_offer(d,a,currency)
    if offer:obj['offers'].append(offer)
    else:obj['checks'].append(msg)
    panel=point.get('panel') or {}
    if (panel.get('asin') and panel['asin']!=a) or (panel.get('rows') and
            (not clean(panel.get('title')) or clean(panel['title']).casefold()!=clean(obj['title']).casefold())):
        obj['checks'].append('other_panel_mismatch')
        return obj
    for o in panel.get('rows',[]):
        offer,msg=panel_offer(o,a,currency)
        if not offer:
            obj['checks'].append(msg)
        elif not any((v['seller'].casefold(),v['price_local'])==(offer['seller'].casefold(),offer['price_local']) for v in obj['offers']):
            obj['offers'].append(offer)
    return obj


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--raw',type=Path,nargs='+',required=True)
    p.add_argument('--out',type=Path,required=True)
    args=p.parse_args()
    with args.out.open('x',encoding='utf-8') as f:
        for file in args.raw:
            for s in file.read_text(encoding='utf-8').splitlines():
                f.write(json.dumps(normalize(json.loads(s)),ensure_ascii=False)+'\n')
