import importlib.util
import json
from pathlib import Path
from v2 import taxonomy
from backend.settings import ROOT
from backend.open_taxonomy import catalog_rows,canonical_names,VERSION,CATEGORIES,legacy_names


def inside(root, path):
    root, path = Path(root).resolve(), Path(path).resolve()
    if not path.is_relative_to(root):
        raise ValueError('路径越界')
    return path


def category_rows(settings):
    return catalog_rows()


def vision_script():
    return Path.home() / '.workbuddy/skills/deepseek-vision/scripts/vision.py'


def catalog(settings):
    root = settings.source_root / 'data/full_coverage/work'
    tags = []
    if root.exists():
        for path in sorted(root.iterdir()):
            if path.is_dir() and not path.is_symlink():
                tags.append({'id':path.name, 'categories':sorted({s for p in path.glob('*.json') if not p.is_symlink() for s in canonical_names(p.stem)})})
    return {'categories':category_rows(settings), 'history':tags,'taxonomy_version':VERSION,'majors':list(CATEGORIES),
            'sources':[{'id':'yiwugo','name':'义乌购', 'configured':importlib.util.find_spec('requests') is not None,
                        'live_verified':False,'note':'公开数据通道；连通性以任务实际结果为准'}],
            'vision_available':vision_script().is_file()}


def validate_task(settings, params):
    cat = catalog(settings)
    allowed = {c['id'] for c in cat['categories']}
    normalized={s for c in params.get('categories',[]) for s in canonical_names(c)}
    if not params.get('categories') or any(not canonical_names(c) for c in params['categories']) or not normalized <= allowed:
        raise ValueError('请选择目录中的有效品类')
    if params['mode'] == 'history':
        tags = params.get('history_tags', [])
        available = {t['id']:set(t['categories']) for t in cat['history']}
        if not tags or not set(tags) <= set(available):
            raise ValueError('请选择有效历史批次')
        present = set().union(*(available[t] for t in tags))
        if not normalized & present or any(not (set(canonical_names(c)) & present) for c in params['categories']):
            raise ValueError('所选历史批次不包含部分品类，请调整选择')
    elif params.get('model_limit',0) and not cat['vision_available']:
        raise ValueError('未找到原视觉模型脚本；请先配置，或将模型次数设为 0（仅采集、待评分）')

