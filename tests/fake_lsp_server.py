#!/usr/bin/env python3
"""Minimal stdio LSP server used by tests to exercise the client and tools."""
import json
import re
import sys
from pathlib import Path

_OPEN = {}
_PATTERNS = [
    (re.compile(r'\bclass\s+([A-Za-z_]\w*)'), 5, 'class'),
    (re.compile(r'\binterface\s+([A-Za-z_]\w*)'), 11, 'interface'),
    (re.compile(r'\benum\s+([A-Za-z_]\w*)'), 10, 'enum'),
    (re.compile(r'\bdef\s+([A-Za-z_]\w*)'), 12, 'function'),
    (re.compile(r'\bfunction\s+([A-Za-z_]\w*)'), 12, 'function'),
    (re.compile(r'\b(?:const|let|var)\s+([A-Za-z_]\w*)\s*[=:(]'), 12, 'function'),
]


def _read():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        key, _, value = line.partition(b':')
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get(b'content-length', b'0'))
    return json.loads(sys.stdin.buffer.read(length))


def _write(payload):
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    sys.stdout.buffer.write(b'Content-Length: %d\r\n\r\n' % len(body) + body)
    sys.stdout.buffer.flush()


def _symbols(text):
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        for pattern, kind, label in _PATTERNS:
            match = pattern.search(line)
            if match:
                found.append({'name': match.group(1), 'kind': kind,
                              'line': number - 1, 'end': len(line)})
                break
    return found


def _range(line, character=0, end=None):
    return {'start': {'line': line, 'character': character},
            'end': {'line': line, 'character': end if end is not None else character + 1}}


def _uri(path):
    return Path(path).resolve().as_uri()


def _document_symbols(uri):
    text = _OPEN.get(uri, '')
    return [{'name': item['name'], 'kind': item['kind'],
             'range': _range(item['line'], 0, item['end']),
             'selectionRange': _range(item['line'], 0, item['end']),
             'children': []} for item in _symbols(text)]


def _workspace_symbols(query):
    result = []
    for path in sorted(Path.cwd().rglob('*')):
        if path.suffix not in {'.py', '.java', '.ts', '.tsx'} or not path.is_file():
            continue
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        for item in _symbols(text):
            if query and query.lower() not in item['name'].lower():
                continue
            result.append({'name': item['name'], 'kind': item['kind'],
                           'location': {'uri': _uri(path),
                                        'range': _range(item['line'], 0, item['end'])}})
    return result


def _location(uri, line):
    return {'uri': uri, 'range': _range(line, 0, 1)}


def main():
    while True:
        message = _read()
        if message is None:
            return
        method = message.get('method')
        request_id = message.get('id')
        params = message.get('params') or {}
        if request_id is None:
            if method == 'exit':
                return
            if method == 'textDocument/didOpen':
                document = params.get('textDocument') or {}
                _OPEN[document.get('uri')] = document.get('text') or ''
            elif method == 'textDocument/didClose':
                _OPEN.pop((params.get('textDocument') or {}).get('uri'), None)
            continue
        if method == 'initialize':
            result = {'capabilities': {
                'definitionProvider': True, 'referencesProvider': True,
                'implementationProvider': True, 'hoverProvider': True,
                'documentSymbolProvider': True, 'workspaceSymbolProvider': True,
            }}
        elif method == 'shutdown':
            result = None
        elif method == 'textDocument/documentSymbol':
            result = _document_symbols((params.get('textDocument') or {}).get('uri'))
        elif method == 'workspace/symbol':
            result = _workspace_symbols(params.get('query') or '')
        elif method in {'textDocument/definition', 'textDocument/implementation'}:
            uri = (params.get('textDocument') or {}).get('uri')
            position = params.get('position') or {}
            result = [_location(uri, max(0, int(position.get('line', 0))))]
        elif method == 'textDocument/references':
            uri = (params.get('textDocument') or {}).get('uri')
            result = [_location(uri, 0), _location(uri, 1)]
        elif method == 'textDocument/hover':
            uri = (params.get('textDocument') or {}).get('uri')
            line = int((params.get('position') or {}).get('line', 0))
            text = _OPEN.get(uri, '').splitlines()
            value = text[line] if line < len(text) else ''
            result = {'contents': {'kind': 'plaintext', 'value': 'hover:' + value}}
        else:
            _write({'jsonrpc': '2.0', 'id': request_id,
                    'error': {'code': -32601, 'message': 'unsupported'}})
            continue
        _write({'jsonrpc': '2.0', 'id': request_id, 'result': result})


if __name__ == '__main__':
    main()
