"""Opaque symbol references shared by workspace endpoints and model tools."""
import base64
import json
from pathlib import Path

SOURCE_EXTENSIONS = {
    '.py': 'python', '.pyi': 'python',
    '.java': 'java',
    '.ts': 'typescript', '.tsx': 'typescript', '.mts': 'typescript', '.cts': 'typescript',
    '.js': 'typescript', '.jsx': 'typescript', '.mjs': 'typescript', '.cjs': 'typescript',
}


def language_for(path: str) -> str | None:
    return SOURCE_EXTENSIONS.get(Path(path).suffix.lower())


def encode_symbol_id(path: str, line: int, character: int, name: str, kind: str) -> str:
    raw = json.dumps([str(path), int(line), int(character), name or '', kind or ''],
                     ensure_ascii=False, separators=(',', ':')).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def decode_symbol_id(value: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
        path, line, character, name, kind = json.loads(raw)
    except Exception as exc:
        raise ValueError('symbol_id 无效，请重新运行 project_symbols') from exc
    if not isinstance(path, str) or not path:
        raise ValueError('symbol_id 缺少有效路径')
    return {'path': path, 'line': int(line), 'character': int(character), 'name': name, 'kind': kind}
