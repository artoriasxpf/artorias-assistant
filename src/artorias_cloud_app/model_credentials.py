"""Cloud user settings for credentials and selectable models."""
import json

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, SecretStr

from artorias_runtime.model_provider.user_credentials import UserModelCredentials


class CredentialForm(BaseModel):
    api_key: SecretStr
    base_url: str | None = None


class ModelSelection(BaseModel):
    model_id: str | None
    reasoning_level: str | None = None


def credentials_router(store, identities):
    router = APIRouter(prefix='/api')
    credentials = UserModelCredentials(store)

    def require_user(header):
        user_id = identities.identify(header)
        if user_id is None or not identities.is_registered(user_id):
            raise HTTPException(401, '请登录云端账户')
        return user_id

    @router.get('/model-providers')
    def providers(authorization: str = Header(default='')):
        user = require_user(authorization)
        return store.query("""SELECT p.id,p.name,CASE WHEN k.user_id IS NULL THEN 0 ELSE 1 END AS configured
            FROM model_provider p LEFT JOIN user_model_credentials k ON k.provider_id=p.id AND k.user_id=?
            WHERE EXISTS (SELECT 1 FROM model_metadata m WHERE m.provider_id=p.id)
            ORDER BY p.name""", (user,))

    @router.get('/providers')
    def catalog(authorization: str = Header(default='')):
        rows = store.query("""SELECT p.id, p.name, p.base_url, CASE WHEN k.user_id IS NULL THEN 0 ELSE 1 END AS configured,
            m.model_id, m.model, m.protocol, m.context_window_tokens, m.max_output_tokens,
            m.supports_reasoning, m.reasoning_levels, m.body_mode, m.tool_mode
            FROM model_provider p LEFT JOIN model_metadata m ON m.provider_id=p.id
            LEFT JOIN user_model_credentials k ON k.provider_id=p.id AND k.user_id=?
            ORDER BY p.name, m.model""", (require_user(authorization),))
        result = {}
        for row in rows:
            provider = {key: row.pop(key) for key in ('id', 'name', 'base_url', 'configured')}
            group = result.setdefault(provider['id'], {**provider, 'models': []})
            if row['model_id'] is None:
                continue
            levels = row['reasoning_levels'] or '[]'
            row['reasoning_levels'] = json.loads(levels) if isinstance(levels, str) else levels
            group['models'].append(row)
        return list(result.values())

    @router.put('/model-providers/{provider_id}/credential')
    def save(provider_id: str, body: CredentialForm, authorization: str = Header(default='')):
        user = require_user(authorization)
        key = body.api_key.get_secret_value().strip()
        if not key or len(key) > 4096:
            raise ValueError('Provider 凭证为空或长度无效')
        credentials.save(user, provider_id, key, expected_url=body.base_url)
        return {'provider_id': provider_id, 'configured': True}

    @router.get('/models')
    def models(authorization: str = Header(default='')):
        return credentials.available_models(require_user(authorization))

    @router.get('/sessions/{sid}/model')
    def current(sid: str, authorization: str = Header(default='')):
        user = require_user(authorization)
        rows = store.query(
            'SELECT s.selected_model,s.reasoning_level FROM sessions s JOIN session_owners o ON o.session=s.id '
            'WHERE s.id=? AND o.principal=?', (sid, user),
        )
        if not rows:
            raise KeyError(sid)
        defaults = credentials.available_models(user)
        default = defaults[0] if defaults else {}
        return {**rows[0], 'model_id': rows[0]['selected_model'],
                'default_model': default.get('model_id'), 'default_name': default.get('model')}

    @router.put('/sessions/{sid}/model')
    def choose(sid: str, body: ModelSelection, authorization: str = Header(default='')):
        credentials.select(require_user(authorization), sid, body.model_id, body.reasoning_level)
        return {'model_id': body.model_id}

    return router
