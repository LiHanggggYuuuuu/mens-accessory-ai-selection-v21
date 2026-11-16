"""Broad retrieval, bounded round-robin assessment, then selective refinement."""
import hashlib
import json
import statistics
import time
from v2 import yiwugo,taxonomy
from backend.quality import VERSION,queries_for,diversify,budget_order,prompt_for
from backend.services.selection_service import review_product,deduplicate
from backend.services.online import BudgetSession,BudgetExceeded,load_visual,assess_remote,visual_failure
from backend.open_taxonomy import classify,MAJOR_OF,explore_queries,VERSION as TAXONOMY_VERSION

def run(settings,task,repo):
    p,tid=task['params'],task['id']
    directory=settings.web_root/'jobs'/tid
    directory.mkdir(parents=True,exist_ok=True)
    transport=yiwugo.new_session();session=BudgetSession(transport,p['request_limit'])
    visual=load_visual() if p['model_limit'] else None
    groups={};evidence={};snapshots={};used=0;failures=0;search_report=[]
    def save(sub,raw):
        row=review_product(raw,evidence.get(raw['product_key'],[]),sub)
        repo.save_results(tid,[row])
        filename=hashlib.sha256(raw['product_key'].encode()).hexdigest()+'.json'
        (directory/filename).write_text(json.dumps(raw,ensure_ascii=False),encoding='utf-8')
        return row
    try:
        count=len(p['categories'])
        exploration=p.get('exploration_ratio',0)
        reserve=p['request_limit']*exploration//100
        normal_budget=p['request_limit']-reserve
        quotas={sub:normal_budget//count+(i<normal_budget%count) for i,sub in enumerate(p['categories'])}
        if reserve:quotas['开放探索']=reserve
        if exploration and not reserve:repo.event(tid,'总请求额度过小，本轮没有可分配的探索请求')
        for index,(sub,quota) in enumerate(quotas.items()):
            repo.progress(tid,f'多词采集 {sub}',index)
            # Each category receives its own source-request share; unused shares remain unused.
            session.ceiling=min(session.limit,session.used+quota)
            pool=[];query_groups={}
            query_list=(explore_queries(list(dict.fromkeys(MAJOR_OF.get(c,'') for c in p['categories']))) if sub=='开放探索' else queries_for(sub,p.get('search_queries',4)))[:p.get('search_queries',4)]
            if quota<2:
                failures+=1
                repo.event(tid,f'{sub}：请求份额不足，未执行搜索')
                continue
            try:
                csrf=yiwugo.bootstrap(session,sub)
                searched=False
                for query in query_list:
                    query_groups[query]=[]
                    for page in range(1,p.get('search_pages',2)+1):
                        # Keep enough room for detail requests; discovery never silently consumes all.
                        if session.used>=session.ceiling-p['per_category']:break
                        result=yiwugo.search(session,query,pages=1,start_page=page,page_size=20,csrf=csrf)
                        searched=True
                        search_report.append({'category':sub,'query':query,'page':page,'returned':len(result['items'])})
                        if result.get('errors'):failures+=1
                        query_groups[query].extend(x for x in result['items'] if classify(x.get('title',''),sub)['classification_state']!='EXCLUDED')
                        time.sleep(.3)
                pool=diversify([item for _,item in budget_order(query_groups)],p.get('candidate_pool',60))
                if not searched:
                    failures+=1
                    repo.event(tid,f'{sub}：请求份额不足以支持搜索与详情，未执行搜索，请减少品类/每类详情数或增加请求额度')
                chosen=diversify(pool,p['per_category'])
                groups[sub]=[]
                for item in chosen:
                    raw=dict(item);raw['product_key']='yiwugo:'+str(item['product_id'])
                    if any(raw['product_key']==r['product_key'] for g in groups.values() for r in g):
                        continue
                    raw['product_url']=yiwugo.product_page_url(str(item['product_id']))
                    try:raw.update(yiwugo.detail(session,str(item['product_id']),csrf=csrf))
                    except yiwugo.YiwugoError:
                        failures+=1;raw['availability']={'state':'UNKNOWN'}
                    if classify(raw.get('title',''),sub)['classification_state']=='EXCLUDED':
                        continue
                    raw['discovery_channel']='exploration' if sub=='开放探索' else 'directed'
                    raw.update(visual_status='missing',visual_score=None,visual_samples=[],style_samples=[],visual_attempts=0,
                               rubric_version=VERSION,visual_reason='尚未分配视觉额度',visual_reason_code='MODEL_BUDGET_EXHAUSTED')
                    evidence[raw['product_key']]=[{'field':'availability','value':raw.get('availability',{}),
                           'captured_at':raw.get('detail_observed_at'),'source_id':'yiwugo','reference':raw['product_url']}]
                    groups[sub].append(raw);save(sub,raw);time.sleep(.3)
                repo.event(tid,f'{sub}：多词去重得到 {len(pool)} 个候选，本轮详情 {len(chosen)} 件')
            except BudgetExceeded:
                failures+=1;repo.event(tid,f'{sub}：来源请求份额不足，未完成采集')
            except Exception:
                failures+=1;repo.event(tid,f'{sub}：来源失败，保留已保存候选')
            repo.progress(tid,f'完成采集 {sub}',min(index+1,count))
        session.ceiling=None
        def assess(sub,raw):
            nonlocal used,failures
            if visual is None or used+2>p['model_limit']:return False
            used+=2;raw['visual_attempts']+=1
            repo.progress(tid,f'风格评估 {sub} · 预留 {used}/{p["model_limit"]}',len(p['categories']))
            info=classify(raw.get('title',''),sub)
            context=info['category'] if info['classification_state']=='KNOWN' else info['major']
            result=assess_remote(visual,raw,directory/'images',question=prompt_for(context,snapshots.get(context,[])))
            # Missing images never reach the model; unused category examples remain eligible for validation.
            if result.get('model_invoked',result.get('status')=='ok'):
                repo.record_calibration(tid,{context:snapshots.get(context,[])})
            if result.get('status')=='ok':
                raw['visual_samples'].append(result['visual_score'])
                raw['style_samples'].append(result['style_match'])
                raw['visual_score']=statistics.median(raw['visual_samples'])
                raw['style_match']=statistics.median(raw['style_samples'])
                raw['visual_status']='ok';raw['visual_reason_code']=None
                raw['visual_reason']=str(result.get('reason') or '按品类风格标准完成评分')[:300]
                raw['accessory_scope']=result.get('accessory_scope','uncertain')
                raw['suggested_category']=result.get('suggested_category','')
            else:
                failures+=1;code,message=visual_failure(result)
                raw['visual_reason_code']=code;raw['visual_reason']=message
                repo.event(tid,f'{sub} {raw["product_key"]}：{message}（{code}）')
            save(sub,raw);return True
        order=budget_order(groups)
        for sub,raw in order:
            info=classify(raw.get('title',''),sub)
            context=info['category'] if info['classification_state']=='KNOWN' else info['major']
            snapshots[context]=(repo.reference_examples(context)+repo.examples(context))[:8]
        # First pass serves every category before any repeat consumes extra calls.
        for sub,raw in order:
            if not assess(sub,raw):break
        # Only promising/borderline items get additional assessment.
        finalists=sorted([(sub,raw) for sub,raw in order if (raw.get('visual_score') or 0)>=10],
                         key=lambda pair:pair[1]['visual_score'],reverse=True)
        for sub,raw in finalists:
            for _ in range(1,p['repeats']):
                if not assess(sub,raw):break
        rows=[]
        for sub,raw in order:
            if not raw['visual_samples']:
                failures+=1
                if raw['visual_attempts']==0:
                    raw['visual_reason']='本轮初筛额度不足，尚未评估；可减少候选或增加模型额度'
            raw['assessment_stage']='refined' if len(raw['visual_samples'])>1 else 'initial' if raw['visual_samples'] else 'unassessed'
            rows.append(save(sub,raw))
        deduplicate(rows);repo.save_results(tid,rows)
        manifest={'params':p,'rubric_version':VERSION,'taxonomy_version':TAXONOMY_VERSION,'request_quotas':quotas,'source_requests':session.used,'model_reserved':used,
                  'queries':search_report,'calibration_examples':snapshots,'candidate_counts':{s:len(x) for s,x in groups.items()}}
        (directory/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
        repo.event(tid,f'完成：{len(rows)} 件；初筛已评分 {sum(r.get("visual_status")=="ok" for r in rows)} 件；模型预留 {used}/{p["model_limit"]}')
        return ('PARTIAL' if rows else 'FAILED') if failures else 'SUCCEEDED'
    finally:transport.close()
