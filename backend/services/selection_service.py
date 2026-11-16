"""Read-only legacy inputs -> current selection rules -> web result snapshots."""
import hashlib
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit
from v2 import config_v2, selection, taxonomy, pricing, identity
from backend.catalog import inside, validate_task
from backend.open_taxonomy import classify,legacy_names


def safe_url(value):
    value = str(value or '')
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ('http','https') and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return None


def review_product(raw, evidence, sub):
    title = str(raw.get('title') or '')
    # Explicit markers and existing title filters retain domain hard gates.
    from scripts.pilot_no_shopme import audience_flags
    female, audience_review = audience_flags(title)
    classification=classify(title,sub)
    quality = taxonomy.evidence_quality(title, sub)
    cfg = config_v2.v2_config()
    product = {
        'product_key':raw.get('product_key') or 'yiwugo:' + str(raw.get('product_id') or ''),
        'platform':'yiwugo', 'title':title, 'subcategory_id':classification['category'],
        'classification_status':'QUERY_TARGET' if classification['classification_state']=='KNOWN' else 'PROPOSED',
        'image_url':safe_url(raw.get('image_url')), 'observed_at':raw.get('observed_at'),
        'visual':{'status':raw.get('visual_status','missing'), 'visual_score':raw.get('visual_score')},
        'audience_female_only':female, 'audience_needs_review':audience_review,
        # The Web classifier checks the product subject, not garment words in an accessory title.
        'is_apparel':classification['classification_reason']=='商品主体属于服装或鞋类', 'dedup_status':identity.DEDUP_UNIQUE,
    }
    outcome = selection.evaluate_selection(product,evidence,cfg)
    if classification['classification_state']=='EXCLUDED':
        outcome['selection_status']='REJECTED'
        outcome['selection_reason']=classification['classification_reason']
        outcome['rule_results']['SCOPE']={'status':'FAIL','reason':classification['classification_reason']}
    if raw.get('accessory_scope')=='no':
        outcome['selection_status']='REJECTED'
        outcome['selection_reason']='图像评估显示主体不属于目标穿搭配饰，需人工核对'
        outcome['rule_results']['SCOPE']={'status':'FAIL','reason':outcome['selection_reason']}
    economics = pricing.retail_economics(raw.get('price_low'),raw.get('price_high'))
    if economics.get('contribution') is not None:
        economics['contribution'] = asdict(economics['contribution'])
    return {'product_key':product['product_key'],**classification,'original_category':sub,'title':title,
            'source':'yiwugo','product_url':safe_url(raw.get('product_url')),
            'image_url':product['image_url'],'price_low':raw.get('price_low'), 'price_high':raw.get('price_high'),
            'pricing':economics,
            **outcome, 'sourcing_status':'NEEDS_REVIEW', 'purchase_ready':False,
            'approval_status':'PENDING', 'sample_status':'NOT_REQUESTED',
            'original_selection_status':raw.get('selection_status'),
            'visual_status':raw.get('visual_status'), 'visual_reason':raw.get('visual_reason'),
            'visual_reason_code':raw.get('visual_reason_code'), 'visual_attempts':raw.get('visual_attempts'),
            'rubric_version':raw.get('rubric_version'), 'style_match':raw.get('style_match'),
            'assessment_stage':raw.get('assessment_stage'),
            'discovery_channel':raw.get('discovery_channel','history'),
            'accessory_scope':raw.get('accessory_scope'), 'suggested_category':raw.get('suggested_category'),
            'style_cluster':identity.style_cluster_key(title,product['image_url']),
            'evidence':[{k:e.get(k) for k in ('field','value','captured_at','source_id','reference')} for e in evidence]}


def evidence_for(settings, tag):
    root = settings.source_root / 'data/full_coverage/db'
    path = inside(root,root / f'coverage_{tag}.db')
    if not path.is_file():
        return {}
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        result = {}
        for row in db.execute("SELECT product_key,field,value,captured_at,source_id,reference FROM v2_evidence WHERE field IN ('availability','visual_review') ORDER BY captured_at DESC"):
            item = dict(row)
            try:
                item['value'] = json.loads(item['value'])
            except (ValueError,TypeError):
                continue
            result.setdefault(item['product_key'],[]).append(item)
        return result
    finally:
        db.close()


def deduplicate(rows):
    best = {}
    rank = {'SELECTED':3,'NEEDS_REVIEW':2,'REJECTED':1}
    for row in sorted(rows,key=lambda r:(rank.get(r['selection_status'],0),r.get('visual_score') or -1),reverse=True):
        key = row['style_cluster']
        if key in best and row['selection_status'] == 'SELECTED':
            row['selection_status'] = 'NEEDS_REVIEW'
            row['selection_reason'] = '同款已有代表商品，此链接不重复计入选款'
        best[key] = True


def run_selection(settings,task,repo):
    params, tid = task['params'],task['id']
    validate_task(settings,params)
    if params['mode'] == 'online':
        from backend.services.online import run_online
        return run_online(settings,task,repo)
    job = settings.web_root / 'jobs' / tid
    job.mkdir(parents=True,exist_ok=True)
    snapshots, all_rows, failed = [], {}, 0
    for index,sub in enumerate(params['categories']):
        repo.progress(tid,f'复核 {sub}',index)
        for tag in params['history_tags']:
            root = settings.source_root / 'data/full_coverage/work'
            paths=[inside(root,root/tag/f'{old}.json') for old in legacy_names(sub)]
            for path in paths:
                if not path.exists():
                    continue
                try:
                    data = path.read_bytes()
                    raw = json.loads(data)
                    incomplete = raw.get('status') in ('DEFERRED','FAILED','PARTIAL','ERROR','NO_VISUAL') or any(q.get('errors') or q.get('error') for q in raw.get('queries',[]) if isinstance(q,dict))
                    if incomplete:
                        failed += 1
                        repo.event(tid,f'{tag}/{sub}：原批次未完成，保留为未完成记录')
                    records = raw.get('products')
                    if not isinstance(records,list):
                        raise ValueError('历史批次缺少完整候选记录')
                    evmap = evidence_for(settings,tag)
                    snapshots.append({'batch':tag,'category':sub,'original_category':path.stem,'sha256':hashlib.sha256(data).hexdigest()})
                    (job/f'{tag}_{sub}__{path.stem}.json').write_bytes(data)
                    for item in records:
                        row = review_product(item,evmap.get(item.get('product_key'),[]),sub)
                        row['original_category']=path.stem
                        row['history_tag'] = tag
                        old = all_rows.get(row['product_key'])
                        if not old or str(row.get('observed_at') or '') > str(old.get('observed_at') or ''):
                            all_rows[row['product_key']] = row
                except (ValueError,OSError,sqlite3.DatabaseError,TypeError,KeyError):
                    failed += 1
                    repo.event(tid,f'{tag}/{sub}：输入损坏或证据库不可读，未将其当作空结果')
        repo.save_results(tid,list(all_rows.values()))
        repo.progress(tid,f'完成 {sub}',index+1)
    rows = list(all_rows.values())
    deduplicate(rows)
    repo.save_results(tid,rows)
    (job/'manifest.json').write_text(json.dumps({'inputs':snapshots,'rule_version':selection.RULE_VERSION,'params':params},ensure_ascii=False,indent=2),encoding='utf-8')
    repo.event(tid,f'历史复核结束：{len(rows)} 件商品；全程未请求网络或模型')
    return ('PARTIAL' if rows else 'FAILED') if failed else 'SUCCEEDED'
