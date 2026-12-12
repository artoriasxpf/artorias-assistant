"""Authenticated model management routes. Credentials never leave the provider store."""
import json
import sqlite3
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, HttpUrl, model_validator
from artorias_runtime.model_provider.settings import default_local_model


class ModelForm(BaseModel):
    model: str = Field(min_length=1)
    protocol: Literal['chat_completions', 'responses', 'anthropic_messages']
    context_window_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    supports_reasoning: bool = False
    reasoning_levels: list[Literal['none','minimal','low','medium','high','xhigh','max']] = []
    body_mode: Literal['none','json_object','json_schema']
    tool_mode: Literal['none','strict']

    @model_validator(mode='after')
    def validate_modes(self):
        if self.reasoning_levels and not self.supports_reasoning:
            raise ValueError('启用推理后才能指定档位')
        if self.protocol == 'anthropic_messages' and self.body_mode == 'json_object':
            raise ValueError('Anthropic Messages 的结构化正文使用 JSON Schema')
        if self.protocol == 'anthropic_messages' and 'minimal' in self.reasoning_levels:
            raise ValueError('Anthropic 不支持 minimal')
        if self.model.startswith('deepseek-') and set(self.reasoning_levels)-{'none','low','high','max'}:
            raise ValueError('DeepSeek 档位为 none、low、high、max')
        return self


class ProviderForm(BaseModel):
    name: str = Field(min_length=1)
    base_url: HttpUrl
    api_key: str | None = None


class ProviderCreate(ProviderForm):
    models: list[ModelForm] = []


class Selection(BaseModel):
    model_id: str | None = None
    reasoning_level: str | None = None


def save_model(db, provider_id, model, identity):
    db.execute("""INSERT INTO model_metadata(provider,model,provider_id,model_id,protocol,
        context_window_tokens,max_output_tokens,supports_reasoning,reasoning_levels,body_mode,tool_mode)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(model_id) DO UPDATE SET model=excluded.model,protocol=excluded.protocol,
        context_window_tokens=excluded.context_window_tokens,max_output_tokens=excluded.max_output_tokens,
        supports_reasoning=excluded.supports_reasoning,reasoning_levels=excluded.reasoning_levels,
        body_mode=excluded.body_mode,tool_mode=excluded.tool_mode""",
        (provider_id, model.model, provider_id, identity, model.protocol, model.context_window_tokens,
         model.max_output_tokens, int(model.supports_reasoning), json.dumps(model.reasoning_levels),
         model.body_mode, model.tool_mode))
    update = 'UPDATE sessions SET reasoning_level=NULL WHERE selected_model=?'
    if model.reasoning_levels:
        placeholders = ','.join('?' for _ in model.reasoning_levels)
        update += f' AND reasoning_level NOT IN ({placeholders})'
    db.execute(update, (identity, *model.reasoning_levels))


def catalog_management_router(store, *, authorize=None):
    integrity_errors = (sqlite3.IntegrityError,)
    try:
        from psycopg import IntegrityError
    except ImportError:
        pass
    else:
        integrity_errors += (IntegrityError,)

    def catalog_errors():
        try:
            yield
        except integrity_errors as exc:
            raise HTTPException(409, '名称或模型 ID 已存在，或字段不符合要求') from exc

    cloud = authorize is not None
    dependencies = [Depends(catalog_errors)]
    if cloud:
        dependencies.insert(0, Depends(authorize))
    router = APIRouter(prefix='/api', dependencies=dependencies)

    def validate_provider_key(body):
        if cloud and body.api_key is not None:
            raise HTTPException(422, '请通过「配置 Key」保存个人 Provider API Key')

    @router.post('/providers')
    def create(body: ProviderCreate):
        validate_provider_key(body)
        identity = uuid4().hex
        with store.tx() as db:
            db.execute('INSERT INTO model_provider(id,name,base_url,api_key) VALUES(?,?,?,?)',
                       (identity,body.name,str(body.base_url),body.api_key or ''))
            for model in body.models:
                save_model(db, identity, model, uuid4().hex)
        return {'id':identity}

    @router.post('/providers/{pid}')
    def edit(pid:str, body:ProviderForm):
        validate_provider_key(body)
        url = str(body.base_url)
        with store.tx() as db:
            provider = db.execute('SELECT base_url FROM model_provider WHERE id=?', (pid,)).fetchone()
            if provider is None:
                raise HTTPException(404, '记录不存在')
            if cloud:
                previous_url = provider['base_url']
                try:
                    previous_url = str(HttpUrl(previous_url))
                except ValueError:
                    pass  # An older catalog may contain an unvalidated URL.
                if previous_url != url:
                    db.execute('DELETE FROM user_model_credentials WHERE provider_id=?', (pid,))
            db.execute('UPDATE model_provider SET name=?,base_url=?,api_key=coalesce(?,api_key) WHERE id=?',
                       (body.name,url,body.api_key,pid))
        return {}

    @router.post('/providers/{pid}/delete')
    def remove(pid:str):
        with store.tx() as db:
            require(db,'model_provider','id',pid)
            if cloud:
                db.execute('DELETE FROM user_model_credentials WHERE provider_id=?', (pid,))
            db.execute('UPDATE sessions SET selected_model=NULL,reasoning_level=NULL WHERE selected_model IN (SELECT model_id FROM model_metadata WHERE provider_id=?)',(pid,))
            db.execute('DELETE FROM model_metadata WHERE provider_id=?',(pid,))
            db.execute('DELETE FROM model_provider WHERE id=?',(pid,))
        return {}

    @router.post('/providers/{pid}/models')
    def add_model(pid:str, body:ModelForm):
        with store.tx() as db:
            require(db,'model_provider','id',pid)
            save_model(db,pid,body,uuid4().hex)
        return {}

    @router.post('/models/{mid}')
    def edit_model(mid:str, body:ModelForm):
        with store.tx() as db:
            require(db,'model_metadata','model_id',mid)
            pid=db.execute('SELECT provider_id FROM model_metadata WHERE model_id=?',(mid,)).fetchone()[0]
            save_model(db,pid,body,mid)
        return {}

    @router.post('/models/{mid}/delete')
    def remove_model(mid:str):
        with store.tx() as db:
            require(db,'model_metadata','model_id',mid)
            db.execute('UPDATE sessions SET selected_model=NULL,reasoning_level=NULL WHERE selected_model=?',(mid,))
            db.execute('DELETE FROM model_metadata WHERE model_id=?',(mid,))
        return {}
    return router


def require(db, table, column, identity):
    if not db.execute(f'SELECT 1 FROM {table} WHERE {column}=?',(identity,)).fetchone():
        raise HTTPException(404, '记录不存在')


def catalog_router(store):
    router = APIRouter(prefix='/api')

    @router.get('/providers')
    def providers():
        rows = store.query("""SELECT id,name,base_url,CASE WHEN api_key='' THEN '' ELSE '••••••••' END AS masked_key
                              FROM model_provider ORDER BY name""")
        models = store.query("""SELECT model_id,provider_id,model,protocol,context_window_tokens,max_output_tokens,
                                supports_reasoning,reasoning_levels,body_mode,tool_mode FROM model_metadata ORDER BY model""")
        for m in models:
            m['reasoning_levels'] = json.loads(m['reasoning_levels'])
        for row in rows:
            row['models'] = [m for m in models if m['provider_id']==row['id']]
        return rows

    @router.get('/sessions/{sid}/model')
    def session_model(sid: str):
        rows = store.query('SELECT selected_model,reasoning_level FROM sessions WHERE id=?', (sid,))
        if not rows:
            raise HTTPException(404, '会话不存在')
        default = default_local_model(store) or {}
        return {**rows[0], 'default_model': default.get('model_id'),
                'default_name': default.get('model')}

    @router.post('/sessions/{sid}/model')
    def select(sid:str, body:Selection):
        with store.tx() as db:
            require(db,'sessions','id',sid)
            if body.model_id:
                require(db,'model_metadata','model_id',body.model_id)
            if body.reasoning_level:
                row = db.execute("""SELECT reasoning_levels FROM model_metadata
                    WHERE model_id=? AND supports_reasoning=1""", (body.model_id,)).fetchone()
                if not row or body.reasoning_level not in json.loads(row['reasoning_levels']):
                    raise ValueError('所选模型未启用该推理档位')
            db.execute('UPDATE sessions SET selected_model=?,reasoning_level=? WHERE id=?',
                       (body.model_id,body.reasoning_level,sid))
        return {}
    return router
