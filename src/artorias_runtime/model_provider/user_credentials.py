"""Resolve the account's model and encrypted credential for a Cloud session."""
import base64
import hmac
import json
import os


class UserModelCredentials:
    def __init__(self, store):
        self.store = store
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS user_model_credentials(
                user_id TEXT NOT NULL, provider_id TEXT NOT NULL, ciphertext TEXT NOT NULL,
                PRIMARY KEY(user_id,provider_id)
            )""")

    @staticmethod
    def cipher():
        from cryptography.fernet import Fernet

        secret = os.environ.get('ARTORIAS_PROVIDER_VAULT_SECRET') or os.environ.get('ARTORIAS_RUNTIME_TOKEN', '')
        if len(secret) < 32:
            raise ValueError('云端 Provider 凭证存储缺少有效加密密钥')
        key = hmac.digest(secret.encode(), b'artorias-user-provider-key-v1', 'sha256')
        return Fernet(base64.urlsafe_b64encode(key))

    def save(self, user_id, provider_id, key, *, expected_url=None):
        with self.store.tx() as db:
            provider = db.execute('SELECT base_url FROM model_provider WHERE id=?', (provider_id,)).fetchone()
            if provider is None:
                raise KeyError(provider_id)
            if expected_url is not None and expected_url != provider['base_url']:
                raise ValueError('Provider 的 Base URL 已更新，请刷新页面后重新配置 API Key')
            sealed = self.cipher().encrypt(json.dumps([user_id, provider_id, key]).encode()).decode()
            db.execute("""INSERT INTO user_model_credentials(user_id,provider_id,ciphertext) VALUES(?,?,?)
                ON CONFLICT(user_id,provider_id) DO UPDATE SET ciphertext=excluded.ciphertext""",
                (user_id, provider_id, sealed))

    def available_models(self, user_id):
        return self.store.query("""SELECT m.model_id,m.provider_id,m.model,p.name AS provider_name
            FROM model_metadata m JOIN model_provider p ON p.id=m.provider_id
            JOIN user_model_credentials k ON k.provider_id=m.provider_id AND k.user_id=?
            WHERE m.context_window_tokens IS NOT NULL AND m.max_output_tokens IS NOT NULL
              AND m.body_mode IN ('json_object','json_schema') ORDER BY m.provider_id,m.model""", (user_id,))

    def select(self, user_id, session, model_id, reasoning_level=None):
        with self.store.tx() as db:
            if not db.execute('SELECT 1 FROM session_owners WHERE session=? AND principal=?',
                              (session,user_id)).fetchone():
                raise KeyError(session)
            if model_id is not None:
                model = db.execute("""SELECT m.supports_reasoning,m.reasoning_levels FROM model_metadata m
                    JOIN user_model_credentials k ON k.provider_id=m.provider_id AND k.user_id=?
                    WHERE m.model_id=? AND m.context_window_tokens IS NOT NULL AND m.max_output_tokens IS NOT NULL
                    AND m.body_mode IN ('json_object','json_schema')""", (user_id, model_id)).fetchone()
                if model is None:
                    raise ValueError('该模型不可用或未配置个人 Provider 凭证')
            else:
                model = None
            if reasoning_level:
                levels = model['reasoning_levels'] if model and model['supports_reasoning'] else []
                if isinstance(levels, str):
                    levels = json.loads(levels or '[]')
                if not isinstance(levels, list) or reasoning_level not in levels:
                    raise ValueError('所选模型未启用该推理档位')
            db.execute('UPDATE sessions SET selected_model=?,reasoning_level=? WHERE id=?',
                       (model_id, reasoning_level, session))

    def model(self, session):
        from cryptography.fernet import InvalidToken

        owners = self.store.query("""SELECT u.id,s.selected_model,s.reasoning_level
            FROM session_owners o JOIN users u ON u.id=o.principal
            JOIN sessions s ON s.id=o.session WHERE s.id=?""", (session,))
        if not owners:
            raise PermissionError('云端模型调用需要已注册账户的会话')
        owner = owners[0]
        candidates = self.store.query("""SELECT m.*,p.base_url,k.ciphertext
            FROM model_metadata m JOIN model_provider p ON p.id=m.provider_id
            JOIN user_model_credentials k ON k.provider_id=m.provider_id AND k.user_id=?
            WHERE (CAST(? AS TEXT) IS NULL OR m.model_id=?) AND m.context_window_tokens IS NOT NULL
            AND m.max_output_tokens IS NOT NULL AND m.body_mode IN ('json_object','json_schema')
            ORDER BY m.provider_id,m.model LIMIT 1""",
            (owner['id'], owner['selected_model'], owner['selected_model']))
        if not candidates:
            raise PermissionError('请先配置云端个人 Provider 凭证并选择可用模型')
        row = candidates[0]
        try:
            user, provider, key = json.loads(self.cipher().decrypt(row.pop('ciphertext').encode()))
        except (InvalidToken, ValueError) as error:
            raise PermissionError('无法读取云端 Provider 凭证，请重新登记') from error
        if (user, provider) != (owner['id'], row['provider_id']):
            raise PermissionError('云端 Provider 凭证归属不匹配')
        return dict(row, api_key=key, reasoning_level=owner['reasoning_level'])
