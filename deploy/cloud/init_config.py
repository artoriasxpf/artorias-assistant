"""Initialize Cloud Compose settings and service credentials."""
import argparse
import os
from pathlib import Path
import secrets


def settings(content):
    values = {}
    for line in content.splitlines():
        line = line.strip().removeprefix('export ')
        key, separator, value = line.partition('=')
        if separator and not key.startswith('#'):
            values[key.strip()] = value.strip()
    return values


def initialize(base):
    env_file = base / '.env'
    template = (base / '.env.example').read_text()
    exists = env_file.exists()
    original = env_file.read_text() if exists else ''
    existing = settings(original)
    defaults = settings(template)
    generated = {}
    for key in ('ARTORIAS_RUNTIME_TOKEN', 'ARTORIAS_GATEWAY_RUNTIME_TOKEN',
                'ARTORIAS_MEMORY_TOKEN', 'ARTORIAS_MEMORY_SOURCE_TOKEN'):
        if not existing.get(key, '').strip('"\''):
            generated[key] = secrets.token_hex(32)
    # Earlier deployments encrypted with the runtime token when no vault secret was set.
    if 'ARTORIAS_RUNTIME_TOKEN' in generated and not existing.get('ARTORIAS_PROVIDER_VAULT_SECRET', '').strip('"\''):
        generated['ARTORIAS_PROVIDER_VAULT_SECRET'] = secrets.token_hex(32)

    defaults.update(generated)
    if exists:
        missing = {key: value for key, value in defaults.items() if key not in existing}
        missing.update(generated)
        if missing:
            lines = []
            for line in original.splitlines():
                key = next(iter(settings(line)), None)
                lines.append(f'{key}={missing.pop(key)}' if key in missing else line)
            lines.extend(f'{key}={value}' for key, value in missing.items())
            env_file.write_text('\n'.join(lines) + '\n')
    else:
        with os.fdopen(os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as env:
            for line in template.splitlines():
                key = next(iter(settings(line)), None)
                env.write((f'{key}={defaults[key]}' if key else line) + '\n')

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        initialize(Path(__file__).resolve().parent)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
