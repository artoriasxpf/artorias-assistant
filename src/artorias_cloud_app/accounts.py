"""First-party Cloud accounts and short-lived account bearer credentials."""
import hashlib
import hmac
import re
import secrets
import time
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Response, status
from pydantic import BaseModel, Field, StringConstraints

from artorias_shared.ids import uid

TOKEN_LIFETIME = 8 * 60 * 60
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                            pattern=r'^[\w.-]+$')]
Password = Annotated[str, Field(min_length=1, max_length=256, repr=False)]


class Registration(BaseModel):
    username: Username
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=254,
                                            pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')]
    password: Password


class Login(BaseModel):
    identifier: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)]
    password: Password


def password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024 * 1024)


class CloudAccounts:
    def __init__(self, store, service_secret: str):
        self.store = store
        self.signing_key = hmac.digest(service_secret.encode(), b'artorias-cloud-account-v1', 'sha256')
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS users(
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                username_key TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT ''
            )""")

    def register(self, form: Registration) -> dict:
        user_id = uid()
        email = form.email.casefold()
        salt = secrets.token_bytes(16)
        stored = salt.hex() + ':' + password_digest(form.password, salt).hex()
        with self.store.tx() as db:
            inserted = db.execute(
                """INSERT OR IGNORE INTO users(id,username,username_key,email,password_hash)
                VALUES(?,?,?,?,?)""", (user_id, form.username, form.username.casefold(), email, stored)
            ).rowcount
        if not inserted:
            raise HTTPException(status.HTTP_409_CONFLICT, '用户名或邮箱已被注册')
        return self._session(user_id, form.username, email)

    def login(self, form: Login) -> dict:
        key = form.identifier.casefold()
        rows = self.store.query(
            """SELECT id,username,email,password_hash FROM users
               WHERE username_key=? OR email=?""", (key, key)
        )
        row = rows[0] if rows else None
        salt, expected = row['password_hash'].split(':') if row else ('00' * 16, '00' * 64)
        valid = hmac.compare_digest(password_digest(form.password, bytes.fromhex(salt)).hex(), expected)
        if not valid or row is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, '用户名、邮箱或密码错误')
        return self._session(row['id'], row['username'], row['email'])

    def _session(self, user_id: str, username: str, email: str) -> dict:
        expires = int(time.time()) + TOKEN_LIFETIME
        claim = f'{user_id}.{expires}.{secrets.token_hex(8)}'
        signature = hmac.digest(self.signing_key, claim.encode(), 'sha256').hex()
        return {
            'user': {'id': user_id, 'username': username, 'email': email},
            'access_token': f'acct1.{claim}.{signature}',
            'token_type': 'Bearer',
            'expires_in': TOKEN_LIFETIME,
        }

    def identify(self, header: str) -> str | None:
        scheme, _, value = header.partition(' ')
        if scheme.lower() != 'bearer':
            return None
        match = re.fullmatch(r'acct1\.([0-9a-f]{32})\.(\d{1,12})\.([0-9a-f]{16})\.([0-9a-f]{64})', value, re.ASCII)
        if match is None:
            return None
        user_id, expires, nonce, signature = match.groups()
        expected = hmac.digest(self.signing_key, f'{user_id}.{expires}.{nonce}'.encode(), 'sha256').hex()
        if not hmac.compare_digest(signature, expected) or int(expires) <= time.time():
            return None
        return user_id if self.is_registered(user_id) else None

    def is_registered(self, user_id: str) -> bool:
        return bool(self.store.query('SELECT 1 FROM users WHERE id=?', (user_id,)))

    def router(self):
        router = APIRouter(prefix='/api/auth')

        @router.post('/register', status_code=status.HTTP_201_CREATED)
        def register(form: Registration, response: Response):
            response.headers['Cache-Control'] = 'no-store'
            return self.register(form)

        @router.post('/login')
        def login(form: Login, response: Response):
            response.headers['Cache-Control'] = 'no-store'
            return self.login(form)

        @router.get('/me')
        def me(response: Response, authorization: str = Header(default='')):
            user_id = self.identify(authorization)
            if user_id is None:
                raise HTTPException(401, '请登录云端账户')
            response.headers['Cache-Control'] = 'no-store'
            return self.store.query('SELECT id,username,email FROM users WHERE id=?', (user_id,))[0]

        return router
