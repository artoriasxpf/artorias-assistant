"""LSP-backed symbol and navigation tools (Python, Java, TypeScript)."""
import asyncio
import sys
from pathlib import Path

import pytest

from artorias_local_app.bootstrap import create_workspace
from artorias_server.storage.sqlite import Store
from artorias_server.tools.registry import build_tools
from artorias_server.workspace.catalog import WorkspaceCatalog

SERVER = Path(__file__).with_name('fake_lsp_server.py')


def setup(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'a.py').write_text('import b\n\ndef alpha():\n    return beta()\n', encoding='utf-8')
    (project / 'b.py').write_text('def beta():\n    return 1\n', encoding='utf-8')
    (project / 'Main.java').write_text('public class Main {\n    void run() {}\n}\n', encoding='utf-8')
    (project / 'app.ts').write_text('export function gamma() { return 1 }\n', encoding='utf-8')
    data = tmp_path / 'data'
    data.mkdir()
    db = Store(data / 'app.sqlite')
    catalog = WorkspaceCatalog(db)
    workspace = catalog.register('project', str(project))
    sid = db.session()
    catalog.select(sid, workspace['id'])
    workspace_service = create_workspace(db, sid)
    tools = {tool.name: tool for tool in build_tools(workspace_service, lambda *args: None)}
    for language in ('python', 'java', 'typescript'):
        monkeypatch.setenv(f'ARTORIAS_LSP_{language.upper()}_COMMAND',
                           f'{sys.executable} {SERVER}')
    return workspace_service, tools


async def close_sessions():
    from artorias_device.workspace.lsp import manager
    await manager.close_all()


def test_symbols_references_and_navigation(tmp_path, monkeypatch):
    _, tools = setup(tmp_path, monkeypatch)

    async def scenario():
        try:
            symbols = await tools['project_symbols'].ainvoke({'path': 'a.py'})
            assert symbols['language'] == 'python'
            names = [item['name'] for item in symbols['symbols']]
            assert 'alpha' in names
            assert all(item['version'] for item in symbols['symbols'])
            assert all(item['symbol_id'] for item in symbols['symbols'])

            found = await tools['project_symbols'].ainvoke(
                {'root': '.', 'query': 'beta'})
            assert found['language'] == 'python'
            assert any(item['name'] == 'beta' for item in found['symbols'])
            assert any(item['relative_path'] == 'b.py' for item in found['symbols'])

            target = next(item for item in symbols['symbols'] if item['name'] == 'alpha')
            references = await tools['project_references'].ainvoke(
                {'symbol_id': target['symbol_id']})
            assert references['operation'] == 'references'
            assert references['locations']
            assert all(item['relative_path'] == 'a.py' for item in references['locations'])
            assert all(item['version'] for item in references['locations'])

            definition = await tools['project_navigate'].ainvoke(
                {'path': 'a.py', 'line': 3, 'character': 5, 'operation': 'definition'})
            assert definition['operation'] == 'definition'
            assert definition['locations']
            assert definition['locations'][0]['start_line'] == 3

            hover = await tools['project_navigate'].ainvoke(
                {'path': 'a.py', 'line': 1, 'character': 1, 'operation': 'hover'})
            assert hover['hover']['contents'].startswith('hover:')
        finally:
            await close_sessions()

    asyncio.run(scenario())


def test_java_and_typescript_symbols(tmp_path, monkeypatch):
    _, tools = setup(tmp_path, monkeypatch)

    async def scenario():
        try:
            java = await tools['project_symbols'].ainvoke({'path': 'Main.java'})
            assert java['language'] == 'java'
            assert any(item['name'] == 'Main' and item['kind'] == 'class'
                       for item in java['symbols'])

            typescript = await tools['project_symbols'].ainvoke({'path': 'app.ts'})
            assert typescript['language'] == 'typescript'
            assert any(item['name'] == 'gamma' and item['kind'] == 'function'
                       for item in typescript['symbols'])
        finally:
            await close_sessions()

    asyncio.run(scenario())


def test_missing_server_reports_unavailable(tmp_path, monkeypatch):
    _, tools = setup(tmp_path, monkeypatch)
    monkeypatch.setenv('ARTORIAS_LSP_JAVA_COMMAND', '/nonexistent/jdtls')

    async def scenario():
        try:
            with pytest.raises(Exception) as error:
                await tools['project_symbols'].ainvoke({'path': 'Main.java'})
            assert 'LSP_SPAWN_FAILED' in str(error.value)
        finally:
            await close_sessions()

    asyncio.run(scenario())


def test_unsupported_language_reports_code(tmp_path, monkeypatch):
    _, tools = setup(tmp_path, monkeypatch)
    (tmp_path / 'project' / 'notes.txt').write_text('plain text', encoding='utf-8')

    async def scenario():
        try:
            with pytest.raises(Exception) as error:
                await tools['project_symbols'].ainvoke({'path': 'notes.txt'})
            assert 'LSP_UNAVAILABLE' in str(error.value)
        finally:
            await close_sessions()

    asyncio.run(scenario())


def test_path_outside_workspace_is_denied(tmp_path, monkeypatch):
    _, tools = setup(tmp_path, monkeypatch)
    outside = tmp_path / 'outside.py'
    outside.write_text('def hidden():\n    pass\n', encoding='utf-8')

    async def scenario():
        try:
            with pytest.raises(PermissionError):
                await tools['project_symbols'].ainvoke({'path': str(outside)})
        finally:
            await close_sessions()

    asyncio.run(scenario())


def test_symbol_id_roundtrip():
    from artorias_shared.symbols import decode_symbol_id, encode_symbol_id
    value = encode_symbol_id('/tmp/a.py', 3, 5, 'alpha', 'function')
    assert decode_symbol_id(value) == {
        'path': '/tmp/a.py', 'line': 3, 'character': 5,
        'name': 'alpha', 'kind': 'function',
    }
    with pytest.raises(ValueError):
        decode_symbol_id('not-base64')
