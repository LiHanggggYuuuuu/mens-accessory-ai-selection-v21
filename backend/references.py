"""User-supplied link references; never fetch arbitrary external pages."""
import hashlib
import re
import sqlite3
from urllib.parse import urlsplit,parse_qs,parse_qsl,urlencode,urlunsplit
from typing import Literal
from pydantic import BaseModel,Field,ConfigDict,field_validator
from fastapi import APIRouter,HTTPException
from backend.open_taxonomy import CATEGORIES,MAJOR_OF

def normalize_url(url):
    try:
        p=urlsplit(url)
        port=p.port
    except ValueError:raise ValueError('链接无效')
    if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or any(c.isspace() for c in url):
        raise ValueError('只接受不含账号密码的完整 http/https 商品链接')
    host=p.hostname.lower()
    if ':' in host:host='['+host+']'
    if port and (p.scheme,port) not in (('https',443),('http',80)):host+=':'+str(port)
    return urlunsplit((p.scheme,host,p.path,p.query,''))

def reference_key(url):
    p=urlsplit(normalize_url(url));host=(p.hostname or '').lower()
    if host=='yiwugo.com' or host.endswith('.yiwugo.com'):
        match=re.search(r'/product/(?:detail/)?(\d+)(?:\.html)?',p.path)
        if match:return 'yiwugo:'+match[1]
    if host in ('item.taobao.com','detail.tmall.com'):
        pid=parse_qs(p.query).get('id',[''])[0]
        if pid.isdigit():return 'taobao:'+pid
    if host=='detail.1688.com':
        match=re.search(r'/offer/(\d+)',p.path)
        if match:return '1688:'+match[1]
    if host=='item.jd.com':
        match=re.fullmatch(r'/(\d+)\.html',p.path)
        if match:return 'jd:'+match[1]
    tracking={'spm','scm','spm_id_from','share_token','share_source','share_from','share_channel','share_scene'}
    query=sorted((k,v) for k,v in parse_qsl(p.query,keep_blank_values=True)
                 if not k.lower().startswith('utm_') and k.lower() not in tracking)
    identity=urlunsplit((p.scheme,p.netloc,p.path,urlencode(query),''))
    return 'link:'+hashlib.sha256(identity.encode()).hexdigest()

class ReferenceInput(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    major:str=Field(min_length=1,max_length=40)
    category:str=Field(default='',max_length=40)
    title:str=Field(min_length=1,max_length=120)
    url:str=Field(min_length=8,max_length=4096)
    sentiment:Literal['like','dislike']='like'
    reason:str=Field(min_length=1,max_length=500)
    role:Literal['calibration','validation']='calibration'
    active:bool=True
    @field_validator('url')
    @classmethod
    def valid_url(cls,value):return normalize_url(value)

def mount_references(app,repo):
    router=APIRouter(prefix='/api/references')
    def checked(body):
        data=body.model_dump()
        if body.major not in CATEGORIES or body.category and MAJOR_OF.get(body.category)!=body.major:
            raise HTTPException(422,'请选择匹配的大类和小类')
        data['product_key']=reference_key(body.url);data['content_status']='未读取页面'
        return data
    @router.get('')
    def listing():return {'items':repo.references(),'majors':list(CATEGORIES)}
    @router.post('',status_code=201)
    def create(body:ReferenceInput):
        try:return repo.save_reference(checked(body))
        except sqlite3.IntegrityError:raise HTTPException(409,'此大类中已有该链接，请编辑已有样例')
    @router.put('/{rid}')
    def update(rid:str,body:ReferenceInput):
        if not repo.get_reference(rid):raise HTTPException(404,'样例不存在')
        try:return repo.save_reference(checked(body),rid)
        except sqlite3.IntegrityError:raise HTTPException(409,'此大类中已有该链接')
    app.include_router(router)
