import hashlib
import re
from pathlib import Path
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field, ConfigDict
from typing import Literal
from backend.settings import Settings, ROOT
from backend.repository import Repository, TERMINAL
from backend.models import TaskCreate
from backend.catalog import catalog, validate_task, inside
from backend.services.selection_service import safe_url
from backend.exporting import export_csv, export_markdown
from backend.worker import InstanceLock
from backend.quality import recommendation
from backend.references import mount_references


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_key: str = Field(min_length=8,max_length=100,pattern=r'^[a-zA-Z0-9_-]+$')

class FeedbackRequest(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    product_key:str=Field(min_length=1,max_length=200)
    sentiment:Literal['like','dislike','unsure']
    reason:str=Field(min_length=1,max_length=500)
    role:Literal['calibration','validation']='validation'

def ranked(rows):
    priority={'PRIORITY':4,'DISCOVERY':3,'REVIEW':2,'INCOMPLETE':1,'EXCLUDE':0}
    return sorted(rows,key=lambda r:(priority[recommendation(r)],r.get('visual_score') if r.get('visual_score') is not None else -1),reverse=True)


def create_app(settings=None):
    settings = settings or Settings.load()
    repo = Repository(settings.db)
    app = FastAPI(title='选品工作台 API',version='1.0.0')
    mount_references(app,repo)
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=['127.0.0.1','localhost','[::1]'])
    origins = {f'http://{host}:{port}' for host in ('127.0.0.1','localhost') for port in (8787,5173)}

    @app.middleware('http')
    async def local_only(request:Request, call_next):
        if request.url.path.startswith('/api') and request.method not in ('GET','HEAD','OPTIONS'):
            if request.headers.get('origin') and request.headers['origin'] not in origins:
                return JSONResponse({'detail':'仅允许从本机工作台提交'},status_code=403)
            if request.headers.get('sec-fetch-site') == 'cross-site':
                return JSONResponse({'detail':'禁止跨站请求'},status_code=403)
            if request.headers.get('content-type','').split(';')[0] != 'application/json':
                return JSONResponse({'detail':'请求须为 JSON'},status_code=415)
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        if request.url.path.startswith('/api'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    def required(tid):
        task = repo.get(tid)
        if task is None:
            raise HTTPException(404,'任务不存在')
        return task

    def image_path(tid,url):
        if not url:
            return None
        digest = hashlib.sha1(url.encode()).hexdigest()[:20]
        for root in (settings.source_root/'data/cache/visual_images',settings.web_root/'jobs'/tid/'images'):
            for ext in ('.jpg','.jpeg','.png','.webp','.gif'):
                file = inside(root,root/(digest+ext))
                if file.is_file():
                    return file
        return None

    def public_row(tid,row):
        result = dict(row)
        result['recommendation']=recommendation(row)
        result['feedback']=repo.feedbacks(tid).get(row['product_key'])
        result['product_url'] = safe_url(result.get('product_url'))
        url = safe_url(result.get('image_url'))
        file = image_path(tid,url)
        result['image_path'] = f'/api/tasks/{tid}/images/{file.name}' if file else None
        result.pop('image_url',None)
        # Evidence is exposed as an explicit public summary, never a raw external payload.
        result['evidence'] = [{'field':e.get('field'),'captured_at':e.get('captured_at'),'source_id':e.get('source_id'),
                               'state':e.get('value',{}).get('state') if isinstance(e.get('value'),dict) else None}
                              for e in result.get('evidence',[])]
        return result

    @app.get('/api/health')
    def health():
        running = False
        try:
            with InstanceLock(settings.web_root/'worker.lock'):
                pass
        except RuntimeError:
            running = True
        return {'status':'ok','worker_running':running}

    @app.get('/api/catalog')
    def get_catalog():
        return catalog(settings)

    @app.post('/api/tasks',status_code=202)
    def create_task(body:TaskCreate):
        params = body.model_dump(exclude={'request_key'})
        try:
            validate_task(settings,params)
            return repo.create(params,body.request_key)
        except ValueError as exc:
            raise HTTPException(422,str(exc))

    @app.get('/api/tasks')
    def list_tasks():
        return repo.list()

    @app.get('/api/tasks/{tid}')
    def get_task(tid:str):
        return required(tid)

    @app.get('/api/tasks/{tid}/events')
    def events(tid:str):
        required(tid)
        return repo.events(tid)

    @app.get('/api/tasks/{tid}/results')
    def results(tid:str,category:str='',status:str='',page:int=Query(1,ge=1),size:int=Query(30,ge=1,le=100)):
        required(tid)
        rows = ranked(repo.results(tid))
        counts = {'all':len(rows),'selected':sum(r.get('selection_status')=='SELECTED' for r in rows),
                  'review':sum(r.get('selection_status')=='NEEDS_REVIEW' for r in rows)}
        choices = sorted({r.get('category','') for r in rows})
        filtered = [r for r in rows if (not category or r.get('category')==category) and (not status or r.get('selection_status')==status)]
        start = (page-1)*size
        return {'items':[public_row(tid,r) for r in filtered[start:start+size]],'total':len(filtered),
                'page':page,'size':size,'counts':counts,'categories':choices}

    @app.post('/api/tasks/{tid}/feedback')
    def feedback(tid:str,body:FeedbackRequest):
        required(tid)
        row=next((r for r in repo.results(tid) if r['product_key']==body.product_key),None)
        if row is None:raise HTTPException(404,'商品不存在')
        repo.feedback(tid,row,body.model_dump())
        return {'saved':True}

    @app.get('/api/tasks/{tid}/evaluation')
    def evaluation(tid:str):
        required(tid)
        rows=ranked(repo.results(tid));feedback=repo.feedbacks(tid);out=[];seen=repo.calibrated_keys()
        for category in sorted({r.get('category','') for r in rows}):
            top=[r for r in rows if r.get('category')==category and r.get('visual_status')!='missing'][:10]
            votes=[feedback.get(r['product_key'],{}) if r['product_key'] not in seen else {} for r in top]
            liked=sum(v.get('role')=='validation' and v.get('sentiment')=='like' for v in votes)
            reviewed=sum(v.get('role')=='validation' and v.get('sentiment') in ('like','dislike') for v in votes)
            out.append({'category':category,'top_count':len(top),'reviewed':reviewed,'liked':liked,
                        'unreviewed':len(top)-reviewed,'precision':liked/reviewed if reviewed else None})
        return {'categories':out,'note':'仅使用独立验收标签；未审核及不确定样本不计满意率。尚不能代表销量。'}

    @app.get('/api/tasks/{tid}/results/{product_key:path}')
    def detail(tid:str,product_key:str):
        required(tid)
        for row in repo.results(tid):
            if row['product_key'] == product_key:
                return public_row(tid,row)
        raise HTTPException(404,'商品不存在')

    @app.get('/api/tasks/{tid}/images/{filename}')
    def image(tid:str,filename:str):
        required(tid)
        if not re.fullmatch(r'[a-f0-9]{20}\.(jpg|jpeg|png|webp|gif)',filename):
            raise HTTPException(404,'图片不存在')
        for row in repo.results(tid):
            found = image_path(tid,safe_url(row.get('image_url')))
            if found and found.name == filename:
                return FileResponse(found)
        raise HTTPException(404,'图片不存在')

    @app.post('/api/tasks/{tid}/retry',status_code=202)
    def retry(tid:str,body:RetryRequest):
        old = required(tid)
        if old['status'] not in TERMINAL:
            raise HTTPException(409,'任务仍在排队或运行')
        try:
            validate_task(settings,old['params'])
            return repo.create(old['params'],body.request_key,parent_id=tid)
        except ValueError as exc:
            raise HTTPException(422,str(exc))

    @app.get('/api/tasks/{tid}/export')
    def export(tid:str,format:str=Query('csv',pattern='^(csv|md)$')):
        required(tid)
        rows = [public_row(tid,r) for r in repo.results(tid)]
        text = export_csv(rows) if format=='csv' else export_markdown(rows)
        return Response(text,media_type='text/csv' if format=='csv' else 'text/markdown',
                        headers={'Content-Disposition':f'attachment; filename="selection-{tid}.{format}"'})

    dist = ROOT/'frontend/dist'
    if dist.is_dir():
        app.mount('/',StaticFiles(directory=dist,html=True),name='frontend')
    return app
