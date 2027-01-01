"""逐日补抓回执。只读取公开目录，不调整常规采集状态或发布路径。"""
import argparse
import csv
from datetime import date, datetime, UTC
import hashlib
import json
import os
from pathlib import Path
import re
from amazon_artifact_gate import parse_time, validated_limit
from amazon_offer_country_receipt import seal_country

from amazon_daily_targets import generate
from amazon_recovery import saved_evidence, file_info

COUNTRIES = ('DE', 'ES', 'GB', 'IT')


def require(test, message):
    if not test:
        raise ValueError(message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified_plan(public, day, out, country=None, prior_receipts=()):
    proven, holds = saved_evidence(public, day)
    markets = (country,) if country else COUNTRIES
    require(set(markets) <= set(COUNTRIES), '国家无效')
    for market in markets:
        c = market.lower()
        evidence = file_info(public, c, day)
        require(all(proven.get(c, {}).get(k) == v for k, v in evidence.items()),
                f'{market} 缺少与正式目录一致的当日回执')
        for path in prior_receipts:
            old = json.loads(path.read_bytes())
            require(old.get('schema') == 2 and old.get('country') in COUNTRIES, '历史补抓回执无效')
            if old['country'] == market and old.get('sourceLimit'):
                end = parse_time(validated_limit(old['sourceLimit'])['notBefore'])
                holds[c] = max(holds.get(c, end), end)
        require(c not in holds or holds[c] <= datetime.now(UTC), f'{market} 站点冷却至 {holds.get(c)}')
    plan = generate(public / 'catalog', day, out, country)
    require(plan['ready'], '所选市场目录未就绪')
    require(all(0 <= plan['counts'][c] <= 2500 for c in markets), '链接规模异常')
    return plan


def seal(plan_dir, raw, out, code_sha, catalog_sha, run_id, attempt, country=None, probe_outcome=None):
    if country:
        return seal_country(plan_dir, raw, out, code_sha, catalog_sha, run_id, attempt, country, probe_outcome)
    plan = json.loads((plan_dir / 'plan.json').read_text(encoding='utf-8'))
    require(plan['ready'] and not any(plan['history_missing'].values()), '不可交接不完整计划')
    require(all(re.fullmatch('[0-9a-f]{40}', s) for s in (code_sha, catalog_sha)), '版本无效')
    require(str(run_id).isdigit() and str(attempt).isdigit(), '任务编号无效')
    with (plan_dir / 'targets.csv').open(encoding='utf-8-sig', newline='') as f:
        targets = list(csv.DictReader(f))
    out.mkdir(parents=True, exist_ok=False)
    manifest = dict(schema=1, day=plan['day'], code_sha=code_sha, catalog_sha=catalog_sha,
                    run_id=str(run_id), attempt=int(attempt), catalog_sha256=plan['catalog_sha256'],
                    counts=plan['counts'], sha256={}, states={})
    for c in COUNTRIES:
        expected = {r['asin'] for r in targets if r['country'] == c}
        require(len(expected) == plan['counts'][c], f'{c} 计划数量不符')
        src = raw / (c + '.jsonl')
        if not src.exists() and not expected:
            src.write_bytes(b'')
        require(src.is_file() and not src.is_symlink() and src.stat().st_size < 32 * 1024**2, '原始记录无效')
        seen = set()
        states = {}
        target = out / src.name
        with src.open(encoding='utf-8') as stream, target.open('x', encoding='utf-8', newline='') as dest:
            for line in stream:
                r = json.loads(line)
                moment = datetime.fromisoformat(r['observed_at'])
                require(moment.utcoffset() == UTC.utcoffset(moment) and moment.date().isoformat() == plan['day'],
                        '拒绝跨日或非 UTC 观察')
                require(r['country'] == c and r['asin'] in expected - seen, '市场、商品号或重复记录有误')
                require(r['state'] not in ('challenge', 'http_stop', 'postcode'), '站点拒绝或配送会话失效')
                if r['state'] == 'ok':
                    require(r['delivery_verified'] is True and r['dom_asin'] == r['asin'], '来源或配送未确认')
                seen.add(r['asin'])
                states[r['state']] = states.get(r['state'], 0) + 1
                # 只交接商品区证据，不输出会话、错误详情、非商品重定向路径和邮编。
                for field in ('panel_step', 'panel_landed', 'heading', 'market_postcode'):
                    r.pop(field, None)
                if r['state'] != 'ok':
                    r = {k: r[k] for k in ('country', 'asin', 'state', 'observed_at', 'status') if k in r}
                dest.write(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n')
        require(seen == expected, f'{c} 未尝试全部计划商品')
        require(not seen or states.get('ok', 0) > 0, f'{c} 无可核实页面')
        manifest['states'][c] = states
        manifest['sha256'][c] = digest(target)
    (out / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)
    prepare = sub.add_parser('plan')
    prepare.add_argument('--public', type=Path, required=True)
    prepare.add_argument('--day', type=date.fromisoformat, required=True)
    prepare.add_argument('--prior-manifest', type=Path, action='append', default=[])
    pack = sub.add_parser('seal')
    pack.add_argument('--raw', type=Path, required=True)
    pack.add_argument('--catalog-sha', required=True)
    for step in (prepare, pack):
        step.add_argument('--plan', type=Path, required=True)
        step.add_argument('--country', choices=COUNTRIES, required=True)
    pack.add_argument('--out', type=Path, required=True)
    pack.add_argument('--probe-outcome', choices=['success','failure','cancelled','skipped'])
    a = parser.parse_args()
    if a.mode == 'plan':
        require(a.day == datetime.now(UTC).date(), '只允许当日补抓')
        result = verified_plan(a.public, a.day, a.plan, a.country, a.prior_manifest)
    else:
        result = seal(a.plan, a.raw, a.out, os.environ['GITHUB_SHA'], a.catalog_sha,
                      os.environ['GITHUB_RUN_ID'], os.environ['GITHUB_RUN_ATTEMPT'], a.country, a.probe_outcome)
    print(json.dumps(result, ensure_ascii=False))
