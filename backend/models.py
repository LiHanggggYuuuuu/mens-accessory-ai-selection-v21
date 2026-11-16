from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    mode: Literal['history', 'online'] = 'history'
    categories: list[str] = Field(min_length=1, max_length=52)
    history_tags: list[str] = Field(default_factory=list, max_length=50)
    source: Literal['yiwugo'] = 'yiwugo'
    per_category: int = Field(default=5, ge=1, le=30)
    request_limit: int = Field(default=20, ge=1, le=200)
    model_limit: int = Field(default=6, ge=0, le=100)
    repeats: int = Field(default=3, ge=1, le=3)
    search_queries: int = Field(default=4,ge=1,le=4)
    search_pages: int = Field(default=2,ge=1,le=3)
    candidate_pool: int = Field(default=60,ge=10,le=180)
    strategy_version: Literal['quality-v2'] = 'quality-v2'
    taxonomy_version: Literal['taxonomy-v2-open37'] = 'taxonomy-v2-open37'
    exploration_ratio: int = Field(default=30,ge=0,le=60)
    timeout_minutes: int = Field(default=30, ge=1, le=120)
    request_key: str = Field(min_length=8, max_length=100, pattern=r'^[a-zA-Z0-9_-]+$')

    @field_validator('categories', 'history_tags')
    @classmethod
    def safe_names(cls, values):
        if len(values) != len(set(values)):
            raise ValueError('不能重复选择')
        if any(not v or len(v) > 80 or any(c in v for c in '/\\\x00') or v in ('.', '..') for v in values):
            raise ValueError('无效的品类或批次名称')
        return values

