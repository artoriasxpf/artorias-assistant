"""Create first-install demo credentials. Never replaces an existing credential."""
import hashlib
import json
import os
from pathlib import Path
import secrets


def main():
    base = Path(__file__).resolve().parent
    env_file = base / '.env'
    identities = base / 'identities.json'
    if env_file.exists() or identities.exists():
        raise SystemExit('已有配置，请复用已有凭证或在新的部署目录初始化。')
    tokens = {name: secrets.token_hex(32) for name in (
        'ARTORIAS_RUNTIME_TOKEN', 'ARTORIAS_SEARCH_TOKEN', 'ARTORIAS_GATEWAY_RUNTIME_TOKEN',
        'ARTORIAS_DEVICE_TOKEN', 'ARTORIAS_DEMO_USER_TOKEN')}
    with os.fdopen(os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as env:
        for name, value in tokens.items():
            env.write(f'{name}={value}\n')
    digest = hashlib.sha256(tokens['ARTORIAS_DEMO_USER_TOKEN'].encode()).hexdigest()
    with identities.open('x') as dest:
        json.dump({digest: 'demo'}, dest)
    # The unprivileged API and Runtime containers only need the verifier.
    identities.chmod(0o644)


if __name__ == '__main__':
    main()
