"""Explicitly bounded access to existing yiwugo and visual assessment primitives."""
import importlib.util
import json
import statistics
import time
from backend.settings import ROOT
from backend.services.selection_service import review_product, deduplicate, safe_url
import hashlib
from v2 import yiwugo, taxonomy


class BudgetExceeded(RuntimeError):
    pass


class BudgetSession:
    def __init__(self,session,limit):
        self.session,self.limit,self.used = session,limit,0

    @property
    def cookies(self):
        return self.session.cookies

    def get(self,*args,**kwargs):
        if self.used >= min(self.limit,getattr(self,'ceiling',None) or self.limit):
            raise BudgetExceeded('来源请求次数达到上限')
        self.used += 1
        # No requests automatic retry adapter: each request is counted explicitly.
        kwargs['allow_redirects'] = False
        response = self.session.get(*args,**kwargs)
        if 300 <= getattr(response,'status_code',200) < 400:
            raise BudgetExceeded('来源返回重定向，已停止以保持请求上限')
        return response


def load_visual():
    spec = importlib.util.spec_from_file_location('web_visual',ROOT/'skills/product-scorecard/scripts/visual_assess.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def assess_remote(visual,raw,cache,question=None):
    url=safe_url(raw.get('image_url'))
    if not url:
        return {'status':'missing','reason':'图片地址无效，未调用视觉工具'}
    return visual.assess_one({'product_name':raw['title'],'image_url':url},cache_dir=str(cache),**({'question':question} if question else {}))


def visual_failure(result):
    reason=str(result.get('reason') or '')
    code=result.get('reason_code')
    if code in ('IMAGE_RATE_LIMITED','IMAGE_FETCH_FAILED'):
        return code,'图片下载失败或被限流'
    if '图片地址无效' in reason:
        return 'IMAGE_INVALID','图片地址无效'
    if '401' in reason or '403' in reason or 'API Key' in reason:
        return 'MODEL_AUTH_FAILED','视觉接口授权失败，请检查模型配置'
    if '404' in reason or 'Model not exist' in reason:
        return 'MODEL_NOT_FOUND','视觉模型或接口地址不可用'
    if '超时' in reason:
        return 'MODEL_TIMEOUT','视觉评估超时'
    if '无法解析' in reason:
        return 'MODEL_INVALID_RESPONSE','视觉结果格式不符合评分要求'
    return 'MODEL_CALL_FAILED','视觉工具调用失败，未得到有效评分'


def run_online(settings,task,repo):
    from backend.services.online_quality import run
    return run(settings,task,repo)
