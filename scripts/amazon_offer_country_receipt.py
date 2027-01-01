"""单国、当日的可复核报价子集；不依赖其他国家就绪与否。"""
import csv
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from amazon_artifact_gate import parse_time, validated_limit
from amazon_offer_evidence import HOST, clean, main_offer, normalize, panel_offer

STATES = {'ok','http_stop','challenge','postcode','http_error','request_error','identity','no_title','unverified_landing'}
STOPS = {'http_stop','challenge','postcode','day_changed','probe_interrupted','probe_failure','incomplete_observations','invalid_records'}


def require(condition, code):
    if not condition:
        raise ValueError(code)


def public_record(row):
    public = {k:row[k] for k in ('country','asin','state','observed_at','status') if k in row}
    if row['state'] != 'ok':
        return public, False
    original = normalize(row)
    require(original['state']=='ok' and clean(row.get('title')), 'invalid_identity')
    public['offer_rejections'] = sorted(set(original['checks']))
    for k in ('title','dom_asin','selected_size','delivery_verified'):
        public[k]=row[k]
    public['url']=public['final_url']=f"https://{HOST[row['country']]}/dp/{row['asin']}"
    d=row['raw']
    raw={k:d[k] for k in ('title','doc_title','dom_asin','selected_size','selected_style','challenge') if k in d}
    currency='GBP' if row['country']=='GB' else 'EUR'
    offer,_=main_offer(d,row['asin'],currency)
    if offer:
        raw.update({k:d[k] for k in ('buy','form_asin','form_currency','form_amount','form_price','prices','seller')})
        cond=offer['condition_text']
        # 只交接已在原始购买区证实的成色及金额，不保存购买区汇总中的收件地址。
        raw['condition' if clean(d.get('condition'))==cond else 'summary']=cond
    public['raw']=raw
    panel=row.get('panel') or {}
    if panel.get('title'):
        projected=[]
        for source in panel.get('rows',[]):
            seller_offer,_=panel_offer(source,row['asin'],currency)
            if not seller_offer:
                continue
            card={k:source[k] for k in ('condition','raw_price','seller','action','buy','asin','ids') if k in source}
            if not clean(card.get('raw_price')):
                lines=[clean(x) for x in source['summary'].splitlines() if clean(x)]
                i=lines.index(clean(card['condition']))
                amount=re.match(r'^(£[\d,.]+|[\d.,]+\s*€)(?=\s|$)',lines[i+1])[1]
                card['summary']=lines[i]+'\n'+amount
            projected.append(card)
        public['panel']={k:panel[k] for k in ('title','asin') if k in panel}
        public['panel']['rows']=projected
    require(normalize(public)['offers']==original['offers'], 'changed_offer_after_redaction')
    return public,bool(original['offers'])


def read_records(path,country,day,expected,cutoff):
    rows,priced,seen,issues={},{},set(),{}
    source_stop={}
    if not path.exists() and not path.is_symlink():
        return rows,priced,issues,seen,source_stop
    require(path.is_file() and not path.is_symlink() and path.stat().st_size<=32*1024**2,'invalid_raw_file')
    with path.open('rb') as stream:
        for line in stream:
            try:
                require(line.endswith(b'\n'),'truncated_tail')
                row=json.loads(line)
                asin=row['asin']
                require(row['country']==country and asin in expected,'unplanned_record')
                moment=datetime.fromisoformat(row['observed_at'].replace('Z','+00:00'))
                require(moment.utcoffset()==UTC.utcoffset(moment) and moment.date().isoformat()==day,'wrong_utc_day')
                require(moment<=datetime.now(UTC),'future_observation')
                require(row['state'] in STATES,'unknown_state')
                require(not source_stop,'after_stop')
                require(not cutoff or moment<=cutoff,'after_stop')
                if asin in seen:
                    rows.pop(asin,None)
                    priced.pop(asin,None)
                    raise ValueError('duplicate_asin')
                seen.add(asin)
                record,has_price=public_record(row)
                rows[asin]=record
                priced[asin]=has_price
                reason=row['state'] if row['state']!='ok' else row.get('stop_after')
                if reason in ('http_stop','challenge','postcode'):
                    source_stop=dict(reason=reason,asin=asin,observedAt=row['observed_at'])
                    if type(row.get('status')) is int:
                        source_stop['httpStatus']=row['status']
            except (ValueError,TypeError,KeyError,IndexError,AttributeError) as exc:
                label=str(exc)
                if label not in {'truncated_tail','unplanned_record','wrong_utc_day','unknown_state',
                                 'after_stop','future_observation','duplicate_asin','invalid_identity','changed_offer_after_redaction'}:
                    label='invalid_record'
                issues[label]=issues.get(label,0)+1
    return rows,priced,issues,seen,source_stop


def restore_main_offers(folder,country,day,expected,cutoff,rows,priced,seen,issues):
    """进程在卖家面板前后中断时，可保留本次已完整验证的主报价。"""
    if not folder.exists():
        return 0
    require(folder.is_dir() and not folder.is_symlink(),'invalid_main_checkpoint_dir')
    restored=0
    for asin in sorted(expected):
        path=folder/(asin+'.json')
        if not path.exists():
            continue
        if asin in seen and (asin not in rows or rows[asin]['state']=='ok'):
            continue
        try:
            require(path.is_file() and not path.is_symlink() and path.stat().st_size<64*1024,'invalid_main_checkpoint')
            point=json.loads(path.read_bytes())
            moment=datetime.fromisoformat(point['observed_at'].replace('Z','+00:00'))
            require(point['asin']==asin and point['country']==country and point['state']=='ok'
                    and moment.utcoffset()==UTC.utcoffset(moment) and moment.date().isoformat()==day
                    and moment<=datetime.now(UTC) and (not cutoff or moment<=cutoff)
                    and not point.get('panel'),'invalid_main_checkpoint')
            record,has_price=public_record(point)
            require(has_price,'invalid_main_checkpoint')
            rows[asin]=record
            priced[asin]=True
            restored+=1
        except (ValueError,TypeError,KeyError,IndexError,AttributeError):
            issues['invalid_main_checkpoint']=issues.get('invalid_main_checkpoint',0)+1
    return restored


def seal_country(plan_dir,raw,out,code_sha,catalog_sha,run_id,attempt,country,outcome):
    plan=json.loads((plan_dir/'plan.json').read_bytes())
    require(country in HOST and plan.get('ready') and set(plan['counts'])=={country},'invalid_country_plan')
    require(set(plan['catalog_sha256'])=={country} and re.fullmatch('[0-9a-f]{64}',plan['catalog_sha256'][country]),'invalid_catalog_hash')
    require(all(re.fullmatch('[0-9a-f]{40}',s) for s in (code_sha,catalog_sha))
            and str(run_id).isdigit() and str(attempt).isdigit(),'invalid_run_identity')
    with (plan_dir/'targets.csv').open(encoding='utf-8-sig',newline='') as stream:
        targets=list(csv.DictReader(stream))
    expected={r['asin'] for r in targets}
    require(all(r['country']==country and re.fullmatch('[A-Z0-9]{10}',r['asin']) for r in targets)
            and len(expected)==len(targets)==plan['counts'][country], 'invalid_target_set')
    progress_path=raw/(country+'.progress.json')
    progress=json.loads(progress_path.read_bytes()) if progress_path.is_file() else {}
    require(not progress or (progress.get('country')==country and progress.get('day')==plan['day']), 'wrong_progress_identity')
    recorded=progress.get('stop') or {}
    stop={}
    if recorded:
        require(recorded.get('reason') in STOPS,'invalid_stop_reason')
        stop=dict(reason=recorded['reason'],observedAt=parse_time(recorded['observedAt']).isoformat())
        if recorded.get('asin') in expected:
            stop['asin']=recorded['asin']
        if type(recorded.get('httpStatus')) is int:
            stop['httpStatus']=recorded['httpStatus']
    cutoff=parse_time(stop['observedAt']) if stop else None
    limit_path=raw/(country+'.limit.json')
    limit=validated_limit(json.loads(limit_path.read_bytes())) if limit_path.is_file() else None
    if limit:
        limit_time=parse_time(limit['observedAt'])
        cutoff=min(cutoff,limit_time) if cutoff else limit_time
        if not stop:
            stop=dict(reason='http_stop',observedAt=limit['observedAt'],httpStatus=limit['status'])
    rows,priced,issues,seen,inline_stop=read_records(raw/(country+'.jsonl'),country,plan['day'],expected,cutoff)
    if inline_stop:
        instant=parse_time(inline_stop['observedAt'])
        cutoff=min(cutoff,instant) if cutoff else instant
        stop=stop or inline_stop
    restored=restore_main_offers(raw/(country+'.main'),country,plan['day'],expected,cutoff,rows,priced,seen,issues)
    states={}
    for row in rows.values():
        states[row['state']]=states.get(row['state'],0)+1
    good=states.get('ok',0)
    complete=(not stop and not issues and not restored and len(rows)==len(expected)==good
              and progress.get('finished') is True and outcome in (None,'success'))
    status='complete' if complete else 'partial' if good else 'failed'
    if not complete and not stop:
        reason='invalid_records' if issues else 'probe_interrupted' if not progress.get('finished') else 'incomplete_observations'
        stop={'reason':'probe_failure' if outcome not in (None,'success') and not issues else reason}
    require(not out.exists() and not out.is_symlink(),'output_already_exists')
    out.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as temporary:
        stage=Path(temporary)/'bundle'
        stage.mkdir()
        target=stage/(country+'.jsonl')
        with target.open('x',encoding='utf-8',newline='') as dest:
            for row in rows.values():
                dest.write(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n')
        manifest=dict(schema=2,country=country,status=status,day=plan['day'],code_sha=code_sha,catalog_sha=catalog_sha,
                      run_id=str(run_id),attempt=int(attempt),catalog_sha256=plan['catalog_sha256'],counts=plan['counts'],
                      attempted={country:len(rows)},verified={country:good},priced={country:sum(priced.values())},
                      states={country:states},sha256={country:hashlib.sha256(target.read_bytes()).hexdigest()},stop=stop or None,
                      history_missing=plan.get('history_missing',{}),issues=issues,sourceLimit=limit,
                      notBefore=limit['notBefore'] if limit else None,restored_main=restored)
        manifest['unfinished_asins']=sorted({a for a in progress.get('active',[]) if a in expected and a not in rows})
        (stage/'manifest.json').write_text(json.dumps(manifest,sort_keys=True,indent=2)+'\n',encoding='utf8')
        stage.rename(out)
    return manifest
