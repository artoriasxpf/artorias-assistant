"""Same-origin account bridge for the configured Cloud service."""
from dataclasses import dataclass, field
from functools import partial
import os
import secrets
from time import monotonic
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from artorias_device.enrollment import service_url
from artorias_shared.cloud_accounts import Login, Registration
from artorias_shared.workspace import ConnectorUnavailable

from .cloud_device import DirectoryGrant

COOKIE = 'artorias_cloud_session'
DEFAULT_CLOUD = 'http://127.0.0.1:18765'


@dataclass(frozen=True)
class AccountSession:
    api_url: str
    user: dict
    token: str = field(repr=False)
    expires: float


def cloud_url():
    url = service_url(os.getenv('ARTORIAS_LOCAL_CLOUD_URL', DEFAULT_CLOUD).strip())
    if urlsplit(url).path:
        raise ValueError('ARTORIAS_LOCAL_CLOUD_URL 必须指向云端服务首页')
    return url


def gateway_url(api_url):
    default = 'http://127.0.0.1:18769' if api_url == DEFAULT_CLOUD else api_url
    return service_url(os.getenv('ARTORIAS_LOCAL_GATEWAY_URL') or default)


async def cloud_request(api_url, path, body=None, *, token=None, authenticated=True):
    headers = {'Authorization': 'Bearer ' + token} if authenticated and token else {}
    try:
        async with httpx.AsyncClient(base_url=api_url, timeout=15, trust_env=False) as client:
            reply = await client.request('GET' if body is None else 'POST', path, json=body, headers=headers)
    except httpx.RequestError as error:
        raise ConnectorUnavailable('无法连接已配置的云端服务') from error
    try:
        result = reply.json()
    except ValueError as error:
        raise ConnectorUnavailable('云端服务返回了无法识别的响应') from error
    if not reply.is_success:
        detail = result.get('detail') if isinstance(result, dict) else None
        if reply.status_code in (400, 401, 403, 409, 422):
            raise HTTPException(reply.status_code, detail if isinstance(detail, str) else '云端未接受此请求')
        raise ConnectorUnavailable(f'云端服务返回 HTTP {reply.status_code}')
    return result


def cloud_account_router(device):
    router = APIRouter(prefix='/api/cloud-account')
    sessions: dict[str, AccountSession] = {}

    def active(request):
        key = request.cookies.get(COOKIE, '')
        account = sessions.get(key)
        if account is not None:
            if account.expires > monotonic():
                return account
            sessions.pop(key, None)
        return None

    def require(request):
        account = active(request)
        if account is None:
            raise HTTPException(401, '请先登录云端账户')
        return account

    @router.get('')
    def current(request: Request, response: Response):
        account = active(request)
        response.headers['Cache-Control'] = 'no-store'
        return {'user': account.user if account else None}

    @router.post('/register', status_code=201)
    async def register(form: Registration):
        reply = await cloud_request(cloud_url(), '/api/auth/register', form.model_dump())
        return {'user': reply['user']}

    @router.post('/login')
    async def login(form: Login, request: Request, response: Response):
        api_url = cloud_url()
        reply = await cloud_request(api_url, '/api/auth/login', form.model_dump())
        now = monotonic()
        for key in list(sessions):
            if sessions[key].expires <= now:
                sessions.pop(key)
        sessions.pop(request.cookies.get(COOKIE, ''), None)
        key = secrets.token_urlsafe(32)
        lifetime = reply['expires_in']
        sessions[key] = AccountSession(api_url, reply['user'], reply['access_token'], now + lifetime)
        response.set_cookie(COOKIE, key, max_age=lifetime, httponly=True, samesite='strict',
                            secure=request.url.scheme == 'https', path='/api/cloud-account')
        response.headers['Cache-Control'] = 'no-store'
        return {'user': reply['user']}

    @router.post('/logout')
    def logout(request: Request, response: Response):
        sessions.pop(request.cookies.get(COOKIE, ''), None)
        response.delete_cookie(COOKIE, path='/api/cloud-account', httponly=True, samesite='strict')
        return {'user': None}

    @router.get('/devices')
    async def devices(request: Request):
        account = require(request)
        try:
            registered = await cloud_request(account.api_url, '/api/devices', token=account.token)
        except HTTPException as error:
            if error.status_code == 401:
                sessions.pop(request.cookies.get(COOKIE, ''), None)
            raise
        return {'devices': registered, 'local': device.status(account.user['id'], account.api_url)}

    @router.post('/devices/bind')
    async def bind(request: Request):
        account = require(request)
        remote = partial(cloud_request, account.api_url, token=account.token)
        return await device.pair(account.api_url, gateway_url(account.api_url), account.user['id'], remote)

    @router.post('/devices/workspace')
    async def publish(form: DirectoryGrant, request: Request):
        account = require(request)
        return await device.publish(form, account.user['id'], account.api_url)

    @router.post('/devices/{action}')
    async def connection(action: str, request: Request):
        if action not in ('start', 'stop'):
            raise HTTPException(404)
        account = require(request)
        return await device.set_running(account.user['id'], account.api_url, action == 'start')

    return router
