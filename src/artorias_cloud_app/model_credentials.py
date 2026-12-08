"""Cloud user settings for credentials and selectable models."""
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, SecretStr

from artorias_runtime.model_provider.user_credentials import UserModelCredentials


class CredentialForm(BaseModel):
    api_key: SecretStr


class ModelSelection(BaseModel):
    model_id: str | None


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

    @router.put('/model-providers/{provider_id}/credential')
    def save(provider_id: str, body: CredentialForm, authorization: str = Header(default='')):
        user = require_user(authorization)
        key = body.api_key.get_secret_value().strip()
        if not key or len(key) > 4096:
            raise ValueError('Provider 凭证为空或长度无效')
        credentials.save(user, provider_id, key)
        return {'provider_id': provider_id, 'configured': True}

    @router.get('/models')
    def models(authorization: str = Header(default='')):
        return credentials.available_models(require_user(authorization))

    @router.get('/sessions/{sid}/model')
    def current(sid: str, authorization: str = Header(default='')):
        rows = store.query(
            'SELECT s.selected_model FROM sessions s JOIN session_owners o ON o.session=s.id '
            'WHERE s.id=? AND o.principal=?', (sid, require_user(authorization)),
        )
        if not rows:
            raise KeyError(sid)
        return {'model_id': rows[0]['selected_model']}

    @router.put('/sessions/{sid}/model')
    def choose(sid: str, body: ModelSelection, authorization: str = Header(default='')):
        credentials.select(require_user(authorization), sid, body.model_id)
        return {'model_id': body.model_id}

    return router
