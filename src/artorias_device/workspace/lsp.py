"""Language-server navigation for workspace code (Python, Java, TypeScript).

The client speaks JSON-RPC over stdio, keeps one server process per
(workspace root, language), and uses transient document open/close for every
query so results reflect the current file content.  It only reads files under
the workspace root and keeps no persistent index.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

from artorias_shared.symbols import decode_symbol_id, encode_symbol_id, language_for

LANGUAGE_EXTENSIONS = {
    '.py': ('python', 'python'),
    '.pyi': ('python', 'python'),
    '.java': ('java', 'java'),
    '.ts': ('typescript', 'typescript'),
    '.tsx': ('typescriptreact', 'typescript'),
    '.mts': ('typescript', 'typescript'),
    '.cts': ('typescript', 'typescript'),
    '.js': ('javascript', 'typescript'),
    '.jsx': ('javascriptreact', 'typescript'),
    '.mjs': ('javascript', 'typescript'),
    '.cjs': ('javascript', 'typescript'),
}
DEFAULT_COMMANDS = {
    'python': [['pyright-langserver', '--stdio'], ['pylsp']],
    'java': [['jdtls']],
    'typescript': [['typescript-language-server', '--stdio']],
}
SUPPORTED_LANGUAGES = tuple(DEFAULT_COMMANDS)
MAX_MESSAGE_BYTES = 32_000_000
DEFAULT_REQUEST_TIMEOUT = 20.0
DEFAULT_INIT_TIMEOUT = 60.0
DEFAULT_MAX_DOCUMENT_BYTES = 1_000_000

_SYMBOL_KINDS = {
    1: 'file', 2: 'module', 3: 'namespace', 4: 'package', 5: 'class', 6: 'method',
    7: 'property', 8: 'field', 9: 'constructor', 10: 'enum', 11: 'interface',
    12: 'function', 13: 'variable', 14: 'constant', 15: 'string', 16: 'number',
    17: 'boolean', 18: 'array', 19: 'object', 20: 'key', 21: 'null',
    22: 'enum_member', 23: 'struct', 24: 'event', 25: 'operator', 26: 'type_parameter',
}


class LspError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.code = code
        self.message = message


def language_id_for(path: str) -> str:
    return LANGUAGE_EXTENSIONS.get(Path(path).suffix.lower(), (None, None))[1]


def detect_language(files) -> str | None:
    counts: dict[str, int] = {}
    for name in files:
        family = language_for(name)
        if family:
            counts[family] = counts.get(family, 0) + 1
    return max(counts, key=counts.get) if counts else None


def _state_dir() -> Path:
    configured = os.getenv('ARTORIAS_DATA')
    root = (Path(configured).resolve() if configured else Path(tempfile.gettempdir())) / 'lsp'
    root.mkdir(parents=True, exist_ok=True)
    return root


def _resolve_executable(candidate: list[str], root: str) -> list[str] | None:
    found = shutil.which(candidate[0])
    if found:
        return [found, *candidate[1:]]
    local = Path(root) / 'node_modules' / '.bin' / candidate[0]
    if local.is_file():
        return [str(local), *candidate[1:]]
    return None


def command_for(language: str, root: str) -> list[str] | None:
    override = os.getenv(f'ARTORIAS_LSP_{language.upper()}_COMMAND')
    if override:
        return shlex.split(override)
    for candidate in DEFAULT_COMMANDS.get(language, ()):
        command = _resolve_executable(candidate, root)
        if command is None:
            continue
        if language == 'java' and Path(command[0]).name == 'jdtls' and '-data' not in command:
            digest = hashlib.sha1(str(Path(root).resolve()).encode()).hexdigest()[:12]
            command += ['-data', str(_state_dir() / 'jdtls' / digest)]
        return command
    return None


def _timeout() -> float:
    return float(os.getenv('ARTORIAS_LSP_TIMEOUT', str(DEFAULT_REQUEST_TIMEOUT)))


def _init_timeout() -> float:
    return float(os.getenv('ARTORIAS_LSP_INIT_TIMEOUT', str(DEFAULT_INIT_TIMEOUT)))


def _max_document_bytes() -> int:
    return int(os.getenv('ARTORIAS_LSP_MAX_DOCUMENT_BYTES', str(DEFAULT_MAX_DOCUMENT_BYTES)))


def file_uri(path: str) -> str:
    return Path(path).resolve().as_uri()


def path_from_uri(uri: str | None) -> Path | None:
    if not uri:
        return None
    parsed = urlparse(uri)
    if parsed.scheme != 'file':
        return None
    return Path(unquote(parsed.path))


def _position(value: dict | None) -> dict:
    value = value or {}
    return {'line': int(value.get('line', 0)) + 1, 'character': int(value.get('character', 0)) + 1}


def _range(value: dict | None) -> dict:
    value = value or {}
    return {'start': _position(value.get('start')), 'end': _position(value.get('end'))}


def _symbol_kind(value) -> str:
    if isinstance(value, int):
        return _SYMBOL_KINDS.get(value, 'unknown')
    return str(value or 'unknown').lower()


def _symbol(path: Path | None, name: str, kind: str, container: str | None,
            detail: str, value: dict | None) -> dict:
    rng = _range(value)
    qualified = f'{container}.{name}' if container else name
    relative = None
    return {
        'name': name, 'qualified_name': qualified, 'kind': kind,
        'detail': detail or '', 'path': str(path) if path else None,
        'relative_path': relative,
        'start_line': rng['start']['line'], 'start_character': rng['start']['character'],
        'end_line': rng['end']['line'], 'end_character': rng['end']['character'],
    }


def _document_symbols(result) -> list[dict]:
    items: list[dict] = []

    def walk(node, container):
        if not isinstance(node, dict):
            return
        name = node.get('name') or ''
        kind = _symbol_kind(node.get('kind'))
        detail = node.get('detail') or ''
        if 'location' in node:
            location = node.get('location') or {}
            items.append(_symbol(path_from_uri(location.get('uri')), name, kind,
                                 node.get('containerName') or container, detail,
                                 location.get('range')))
            return
        items.append(_symbol(None, name, kind, container, detail,
                             node.get('selectionRange') or node.get('range')))
        for child in node.get('children') or []:
            walk(child, name)

    for node in result or []:
        walk(node, None)
    return items


def _workspace_symbols(result) -> list[dict]:
    items = []
    for node in result or []:
        if not isinstance(node, dict):
            continue
        location = node.get('location') or {}
        items.append(_symbol(
            path_from_uri(location.get('uri') or node.get('uri')),
            node.get('name') or '', _symbol_kind(node.get('kind')),
            node.get('containerName'), node.get('detail') or '',
            location.get('range') or node.get('range'),
        ))
    return items


def _locations(result) -> list[dict]:
    items = result if isinstance(result, list) else ([result] if result else [])
    locations = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if 'targetUri' in item:
            uri, rng = item.get('targetUri'), item.get('targetSelectionRange') or item.get('targetRange')
        else:
            uri, rng = item.get('uri'), item.get('range')
        path = path_from_uri(uri)
        value = _range(rng)
        locations.append({
            'path': str(path) if path else None, 'uri': uri,
            'start_line': value['start']['line'], 'start_character': value['start']['character'],
            'end_line': value['end']['line'], 'end_character': value['end']['character'],
        })
    return locations


def _hover(result) -> dict | None:
    if not isinstance(result, dict):
        return None
    contents = result.get('contents')
    if isinstance(contents, str):
        text = contents
    elif isinstance(contents, dict):
        text = contents.get('value') or ''
    elif isinstance(contents, list):
        text = '\n'.join(item.get('value') if isinstance(item, dict) else str(item) for item in contents)
    else:
        text = ''
    return {'contents': text, 'range': _range(result['range']) if result.get('range') else None}


async def _read_message(stream: asyncio.StreamReader) -> dict | None:
    headers: dict[bytes, bytes] = {}
    while True:
        line = await stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        key, _, value = line.partition(b':')
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get(b'content-length', b'0'))
    if length <= 0 or length > MAX_MESSAGE_BYTES:
        raise ValueError('invalid LSP message length')
    body = await stream.readexactly(length)
    return json.loads(body)


class _Session:
    def __init__(self, command: list[str], root: str, language: str):
        self.command, self.root, self.language = command, str(Path(root).resolve()), language
        self.proc: asyncio.subprocess.Process | None = None
        self.loop = asyncio.get_running_loop()
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._reader: asyncio.Task | None = None
        self._stderr: list[str] = []

    async def start(self):
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.command, cwd=self.root,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, ValueError) as exc:
            raise LspError('LSP_SPAWN_FAILED', f'无法启动语言服务器 {self.command[0]}：{exc}') from exc
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        params = {
            'processId': os.getpid(),
            'clientInfo': {'name': 'artorias-assistant'},
            'rootUri': Path(self.root).as_uri(),
            'rootPath': self.root,
            'workspaceFolders': [{'uri': Path(self.root).as_uri(), 'name': Path(self.root).name}],
            'capabilities': {
                'textDocument': {
                    'definition': {}, 'references': {}, 'implementation': {},
                    'hover': {'contentFormat': ['markdown', 'plaintext']},
                    'documentSymbol': {'hierarchicalDocumentSymbolSupport': True},
                },
                'workspace': {'symbol': {}, 'workspaceFolders': True, 'configuration': True},
                'general': {'positionEncodings': ['utf-16']},
            },
            'initializationOptions': {},
        }
        try:
            await self.request('initialize', params, timeout=_init_timeout())
            await self.notify('initialized', {})
        except Exception:
            await self.stop()
            raise

    async def _drain_stderr(self):
        if self.proc is None or self.proc.stderr is None:
            return
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self._stderr.append(line.decode('utf-8', 'replace').rstrip())
            del self._stderr[:-20]

    async def _read_loop(self):
        try:
            while self.proc and self.proc.stdout:
                message = await _read_message(self.proc.stdout)
                if message is None:
                    break
                if 'id' in message and 'method' in message:
                    await self._respond(message)
                elif 'id' in message:
                    future = self._pending.pop(message['id'], None)
                    if future is None or future.done():
                        continue
                    if 'error' in message:
                        future.set_exception(LspError('LSP_SERVER_ERROR', json.dumps(
                            message['error'], ensure_ascii=False)))
                    else:
                        future.set_result(message.get('result'))
        except (asyncio.IncompleteReadError, ConnectionError, ValueError, asyncio.CancelledError):
            pass
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(LspError('LSP_SERVER_EXITED', '语言服务器已退出'))
            self._pending.clear()

    async def _respond(self, message):
        method = message.get('method')
        if method == 'workspace/configuration':
            result = [{} for _ in (message.get('params') or {}).get('items', [])]
        elif method == 'workspace/applyEdit':
            result = {'applied': False, 'failureReason': 'unsupported'}
        else:
            result = None
        async with self._write_lock:
            await self._write({'jsonrpc': '2.0', 'id': message['id'], 'result': result})

    async def _write(self, payload):
        if self.proc is None or self.proc.stdin is None:
            raise LspError('LSP_SERVER_EXITED', '语言服务器不可用')
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.proc.stdin.write(b'Content-Length: %d\r\n\r\n' % len(body) + body)
        await self.proc.stdin.drain()

    async def notify(self, method: str, params):
        async with self._write_lock:
            await self._write({'jsonrpc': '2.0', 'method': method, 'params': params})

    async def request(self, method: str, params, timeout: float | None = None):
        future = self.loop.create_future()
        async with self._write_lock:
            self._id += 1
            request_id = self._id
            self._pending[request_id] = future
            await self._write({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params})
        try:
            return await asyncio.wait_for(future, timeout or _timeout())
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            raise LspError('LSP_TIMEOUT', f'{method} 超过 {timeout or _timeout():.0f} 秒未响应') from None

    async def stop(self):
        if self.proc is None:
            return
        try:
            if self.proc.returncode is None:
                try:
                    await self.request('shutdown', None, timeout=5)
                except Exception:
                    pass
                try:
                    await self.notify('exit', None)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(self.proc.wait(), 5)
                except asyncio.TimeoutError:
                    self.proc.kill()
        finally:
            if self._reader is not None:
                self._reader.cancel()
            if getattr(self, '_stderr_task', None) is not None:
                self._stderr_task.cancel()
            self.proc = None


class LspManager:
    def __init__(self):
        self.sessions: dict[tuple[str, str], _Session] = {}
        self.lock = asyncio.Lock()

    async def session(self, root: str, language: str) -> _Session:
        key = (str(Path(root).resolve()), language)
        loop = asyncio.get_running_loop()
        async with self.lock:
            session = self.sessions.get(key)
            if session is not None:
                if session.loop is not loop:
                    self._kill(session)
                    self.sessions.pop(key, None)
                elif session.proc is not None and session.proc.returncode is None:
                    return session
                else:
                    self.sessions.pop(key, None)
            command = command_for(language, root)
            if command is None:
                raise LspError(
                    'LSP_UNAVAILABLE',
                    f'未找到 {language} 语言服务器；请安装并加入 PATH，或设置 '
                    f'ARTORIAS_LSP_{language.upper()}_COMMAND',
                )
            session = _Session(command, root, language)
            await session.start()
            self.sessions[key] = session
            return session

    async def close_all(self):
        async with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for session in sessions:
            try:
                await session.stop()
            except Exception:
                self._kill(session)

    @staticmethod
    def _kill(session):
        try:
            if session.proc is not None and session.proc.returncode is None:
                session.proc.kill()
        except Exception:
            pass


manager = LspManager()


async def symbols(workspace_root: str, *, file: str | None, text: str | None, language: str,
                  query: str = '', kind: str | None = None,
                  max_tokens: int = 4000, cursor: str | None = None) -> dict:
    if language not in SUPPORTED_LANGUAGES:
        raise LspError('LSP_UNAVAILABLE', f'不支持的语言：{language}；支持 python、java、typescript')
    root = Path(workspace_root).resolve()
    if not file and not query:
        raise LspError('LSP_INVALID_QUERY', '需要 path（文档符号）或 query（工作区符号）')
    session = await manager.session(str(root), language)
    external = 0
    if file:
        relative = Path(file).as_posix()
        target = (root / relative).resolve()
        document = {'uri': target.as_uri(), 'languageId': language_id_for(relative),
                    'version': 1, 'text': text or ''}
        if len(document['text'].encode('utf-8')) > _max_document_bytes():
            raise LspError('LSP_TOO_LARGE', '文件超过语言服务器文档上限')
        await session.notify('textDocument/didOpen', {'textDocument': document})
        try:
            result = await session.request('textDocument/documentSymbol', {'textDocument': {'uri': document['uri']}})
        finally:
            try:
                await session.notify('textDocument/didClose', {'textDocument': {'uri': document['uri']}})
            except Exception:
                pass
        items = _document_symbols(result)
        for item in items:
            item['path'] = str(target)
            item['relative_path'] = Path(relative).as_posix()
    else:
        result = await session.request('workspace/symbol', {'query': query or ''})
        items = _workspace_symbols(result)
        kept = []
        for item in items:
            path = Path(item['path']).resolve() if item.get('path') else None
            if path is None or not path.is_relative_to(root):
                external += 1
                continue
            item['path'] = str(path)
            item['relative_path'] = path.relative_to(root).as_posix()
            kept.append(item)
        items = kept
    if kind:
        wanted = str(kind).lower()
        items = [item for item in items if item.get('kind') == wanted]
    items.sort(key=lambda item: (item.get('relative_path') or '', item.get('start_line', 0),
                                 item.get('start_character', 0), item.get('name') or ''))
    start = int(cursor) if cursor else 0
    if start < 0:
        raise LspError('LSP_INVALID_CURSOR', 'cursor 必须是非负整数')
    selected, size = [], 0
    for index, item in enumerate(items):
        if index < start:
            continue
        encoded = json.dumps(item, ensure_ascii=False)
        if selected and size + len(encoded) > max_tokens * 4:
            break
        selected.append(item)
        size += len(encoded)
    truncated = start + len(selected) < len(items)
    return {
        'language': language, 'root': str(root), 'symbols': selected,
        'count': len(selected), 'total': len(items), 'truncated': truncated,
        'next_cursor': str(start + len(selected)) if truncated else None,
        'coverage': {'external': external, 'truncated_by_tokens': truncated},
    }


async def query(workspace_root: str, *, file: str, text: str, language: str, operation: str,
                line: int, character: int, include_declaration: bool = True,
                max_results: int = 100) -> dict:
    if language not in SUPPORTED_LANGUAGES:
        raise LspError('LSP_UNAVAILABLE', f'不支持的语言：{language}；支持 python、java、typescript')
    if operation not in ('definition', 'references', 'implementation', 'hover'):
        raise LspError('LSP_UNSUPPORTED_OPERATION', f'不支持的操作：{operation}')
    if line < 1 or character < 1:
        raise LspError('LSP_INVALID_POSITION', 'line 和 character 必须从 1 开始')
    root = Path(workspace_root).resolve()
    relative = Path(file).as_posix()
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise LspError('LSP_FILE_OUTSIDE_WORKSPACE', '源文件不在工作空间内')
    if len(text.encode('utf-8')) > _max_document_bytes():
        raise LspError('LSP_TOO_LARGE', '文件超过语言服务器文档上限')
    session = await manager.session(str(root), language)
    uri = target.as_uri()
    position = {'line': line - 1, 'character': character - 1}
    await session.notify('textDocument/didOpen', {'textDocument': {
        'uri': uri, 'languageId': language_id_for(relative), 'version': 1, 'text': text,
    }})
    try:
        if operation == 'references':
            result = await session.request('textDocument/references', {
                'textDocument': {'uri': uri}, 'position': position,
                'context': {'includeDeclaration': include_declaration},
            })
        elif operation == 'hover':
            result = await session.request('textDocument/hover', {
                'textDocument': {'uri': uri}, 'position': position,
            })
            return {'operation': operation, 'hover': _hover(result), 'coverage': {}}
        else:
            result = await session.request(f'textDocument/{operation}', {
                'textDocument': {'uri': uri}, 'position': position,
            })
    finally:
        try:
            await session.notify('textDocument/didClose', {'textDocument': {'uri': uri}})
        except Exception:
            pass
    locations = _locations(result)
    external = 0
    kept = []
    for location in locations:
        path = Path(location['path']).resolve() if location.get('path') else None
        if path is None or not path.is_relative_to(root):
            external += 1
            continue
        location['path'] = str(path)
        location['relative_path'] = path.relative_to(root).as_posix()
        kept.append(location)
    truncated = len(kept) > max_results
    kept = kept[:max_results]
    return {
        'operation': operation, 'locations': kept, 'count': len(kept),
        'external': external, 'truncated': truncated,
        'coverage': {'external': external, 'max_results': max_results},
    }
