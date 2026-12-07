"""Bearer identities configured by the deployment, shared by API replicas."""
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path

principal = ContextVar('request_principal', default=None)
credential = ContextVar('request_user_credential', default=None)


class IdentityDirectory:
    def __init__(self, path):
        self.identities = json.loads(Path(path).read_text())
        if not isinstance(self.identities, dict) or not self.identities or any(
            not isinstance(user, str) or not user or not isinstance(digest, str) or
            len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)
            for digest, user in self.identities.items()
        ):
            raise ValueError('身份文件需提供 SHA-256 摘要到用户 ID 的映射')

    def identify(self, header):
        scheme, _, value = header.partition(' ')
        if scheme.lower() == 'bearer' and value:
            return self.identities.get(hashlib.sha256(value.encode()).hexdigest())
        return None
