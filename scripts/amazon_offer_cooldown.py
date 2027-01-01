"""只读取本仓同站的冷却回执，主采和补抓使用同一份最晚允许时间。"""
from datetime import datetime, UTC
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
from zipfile import ZipFile

from amazon_artifact_gate import parse_time, validated_limit

REPO = 'Mrjie7205/tvrend-scraper'
SITES = ('DE', 'ES', 'GB', 'IT')


def get(path):
    return subprocess.check_output(['gh','api','--hostname','github.com',f'repos/{REPO}/actions/{path}'])


def prior(country, fetch=get):
    if country not in SITES:
        raise ValueError('不支持的站点')
    name = 'amazon-offer-limit-' + country
    listing = json.loads(fetch(f'artifacts?name={name}&per_page=100'))
    entries = listing['artifacts']
    if len(entries) < listing['total_count']:
        raise ValueError('冷却记录分页不全')
    end = None
    for a in entries:
        run = a.get('workflow_run') or {}
        if a['expired'] or a['name'] != name or run.get('head_branch') not in ('main','codex/amazon-offers-daily-20261230',os.environ.get('GITHUB_REF_NAME')):
            continue
        if not run.get('repository_id') or run['repository_id'] != run.get('head_repository_id'):
            continue
        if not 0 < a['size_in_bytes'] <= 65536:
            raise ValueError('冷却凭证异常')
        blob = fetch(f"artifacts/{int(a['id'])}/zip")
        if a['digest'] != 'sha256:'+hashlib.sha256(blob).hexdigest():
            raise ValueError('冷却凭证摘要不符')
        with ZipFile(io.BytesIO(blob)) as z:
            if z.namelist()!=['manifest.json'] or z.infolist()[0].file_size>131072:
                raise ValueError('冷却凭证成员不符')
            r = json.loads(z.read('manifest.json'))
        if (r['schema']!=2 or r['country']!=country or r['run_id']!=str(run['id'])
                or r['code_sha']!=run['head_sha']):
            raise ValueError('冷却凭证与运行不符')
        until = parse_time(validated_limit(r['sourceLimit'])['notBefore'])
        end = max(end or until, until)
    return end


def enforce(country, now):
    end = prior(country)
    if end and end>now:
        raise RuntimeError(f'{country} 暂停访问至 {end.isoformat()}')


def ready(public, country, day, manual, wanted, runid, attempt):
    if wanted not in ('', 'auto') and country.lower() not in wanted.lower().split(','):
        return False
    if manual:
        return True
    # 只接续本次真正发布的市场。晚到的其他国家随后单独触发。
    receipt = public/'catalog'/'amazon-recovery'/day/f'{runid}-{attempt}.json'
    if not receipt.is_file():
        return False
    proof=json.loads(receipt.read_bytes())
    return (proof['observationDay']==day and proof['runId']==runid and proof['runAttempt']==attempt
            and proof['markets'].get(country.lower(),{}).get('status')=='validated'
            and f"amazon_{country.lower()}_{day.replace('-','')}.csv" in proof['publishFiles'])


if __name__=='__main__':
    env=os.environ
    c=env['COUNTRY']
    now=datetime.now(UTC)
    rid=env['GITHUB_RUN_ID']
    day=parse_time(json.loads(get(f'runs/{rid}'))['created_at']).date()
    if day!=now.date():
        raise ValueError('任务已跨 UTC 日')
    ok=ready(Path('_published'),c,str(day),env['OFFERS_ONLY']=='true',
             env['WANTED'],rid,env['GITHUB_RUN_ATTEMPT'])
    if ok:
        enforce(c,now)
    with open(env['GITHUB_OUTPUT'],'a') as f:
        print(f'day={day}\nready={str(ok).lower()}',file=f)
