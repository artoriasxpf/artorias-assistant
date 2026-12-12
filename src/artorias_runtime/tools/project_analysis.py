"""Model-facing project analysis, with bounded output and scoped continuation."""
from collections import Counter, OrderedDict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from threading import Lock
from time import monotonic
from typing import Annotated, Literal

import regex
from pydantic import BaseModel, ConfigDict, Field, model_validator

from artorias_shared.ids import uid
from artorias_shared.workspace import UnsupportedCapability, WorkspaceAnalysisEntriesPort, WorkspaceAnalysisPort
from .files import json_bytes

page_request = ContextVar("project_page_request", default=None)

OUTPUT_BYTES = 24 * 1024
TEXT_BYTES = 1_000_000
PAGE_ENTRIES = 2_000
FILESIZELIMIT = 8_000_000
PathArgument = Annotated[str, Field(min_length=1, max_length=4096)]
Glob = Annotated[str, Field(min_length=1, max_length=256)]


class Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid')


class InventoryArguments(Arguments):
    snapshot_page: bool = Field(default=False, description='Default false. Enable replayable entry pages. Only root, cursor, and include_hidden may also be set.')
    root: PathArgument = Field(default='.', description='Authorized scan directory (not a file). Defaults to the workspace root.')
    include: list[Glob] = Field(default_factory=list, max_length=20, description='Optional glob filters on relative paths or basenames. Empty includes all. Standard mode only.')
    exclude: list[Glob] = Field(default_factory=list, max_length=20, description='Optional glob exclusions. Take precedence over include. Standard mode only.')
    include_hidden: bool = Field(default=False, description='Default false. Enable to enumerate dotfiles and dot directories.')
    max_depth: int = Field(default=12, ge=1, le=32, description='Default 12. Maximum scan depth in standard mode.')
    max_entries: int = Field(default=PAGE_ENTRIES, ge=1, le=PAGE_ENTRIES, description='Default 2000. Enumeration cap per standard page, including filtered entries.')
    cursor: str | None = Field(default=None, max_length=80, description='Omit on the first page. Copy next_cursor and repeat the other arguments.')


class SearchArguments(Arguments):
    snapshot_page: bool = Field(default=False, description='Default false. Enable replayable literal search. Only query, root, cursor, and include_hidden may also be set.')
    root: PathArgument | None = Field(default=None, description='Authorized search DIRECTORY (never a file path). Defaults to the workspace root when inventory_id is omitted.')
    inventory_id: str | None = Field(default=None, max_length=80, description='Optional inventory_id from project_inventory in this execution. Reuses its scope and filters. Omit root.')
    query: str = Field(min_length=1, max_length=256, description='Required single-line expression interpreted according to mode.')
    mode: Literal['name', 'literal', 'regex'] = Field(default='literal', description='Default literal. name matches names, literal matches exact text, and regex applies a valid pattern per line.')
    include_hidden: bool | None = Field(default=None, description='Optional. Inherits the inventory setting when available, otherwise excludes hidden entries.')
    include: list[Glob] = Field(default_factory=list, max_length=20, description='Optional glob filters on relative paths or basenames in standard mode.')
    context_lines: int = Field(default=2, ge=0, le=2, description='Default 2. Lines before and after each text hit. Use 0 for the hit alone.')
    max_hits: int = Field(default=50, ge=1, le=100, description='Default 50. Maximum hits per standard page.')
    cursor: str | None = Field(default=None, max_length=80, description="Omit on the first page. Copy this search's next_cursor and repeat the other arguments.")

    @model_validator(mode='after')
    def validate_search(self):
        if self.root is not None and self.inventory_id is not None:
            raise ValueError('root 和 inventory_id 只能指定一个')
        if '\n' in self.query or '\r' in self.query:
            raise ValueError('搜索表达式必须在单行内')
        if self.mode == 'regex':
            try:
                regex.compile(self.query)
            except regex.error as error:
                raise ValueError(f'无效正则表达式: {error}') from error
        return self


class SearchFileArguments(Arguments):
    path: PathArgument = Field(description='Required authorized text file path to search by content.')
    query: str = Field(min_length=1, max_length=256, description='Required single-line expression interpreted according to mode.')
    mode: Literal['literal', 'regex'] = Field(default='literal', description='Default literal. literal matches exact text and regex applies a valid pattern per line.')
    context_lines: int = Field(default=2, ge=0, le=2, description='Default 2. Lines before and after each text hit. Use 0 for the hit alone.')
    max_hits: int = Field(default=50, ge=1, le=100, description='Default 50. Maximum hits per page.')
    cursor: str | None = Field(default=None, max_length=80, description="Omit on the first page. Copy this search's next_cursor and repeat the other arguments.")

    @model_validator(mode='after')
    def validate_search_file(self):
        if '\n' in self.query or '\r' in self.query:
            raise ValueError('搜索表达式必须在单行内')
        if self.mode == 'regex':
            try:
                regex.compile(self.query)
            except regex.error as error:
                raise ValueError(f'无效正则表达式: {error}') from error
        return self


class ReadItem(Arguments):
    path: PathArgument = Field(description='Required authorized text file path. Prefer workspace-relative paths.')
    expected_version: str | None = Field(default=None, max_length=256, description='Optional. Copy the previous version to verify continuity. A mismatch returns stale.')
    line_start: int | None = Field(default=None, ge=1, description='Optional 1-based line start. Defaults to 1 in line mode. Resume at next_start.')
    line_count: int | None = Field(default=None, ge=1, le=400, description='Optional line count. Defaults to 80 in line mode. Do not combine line fields with offset or limit.')
    offset: int | None = Field(default=None, ge=0, description='Optional 0-based Unicode character start. Defaults to 0. Resume at next_start.')
    limit: int | None = Field(default=None, ge=1, le=8000, description='Optional Unicode character count. Defaults to 2000. The batch byte budget may shorten the page.')

    @model_validator(mode='after')
    def validate_range(self):
        if (self.line_start is not None or self.line_count is not None) and (
            self.offset is not None or self.limit is not None
        ):
            raise ValueError('行范围与字符范围只能指定一种')
        return self


class ReadArguments(Arguments):
    items: list[ReadItem] = Field(min_length=1, max_length=8, description='Required. One to eight text ranges, including multiple ranges of the same file if needed.')
    max_output_bytes: int = Field(default=OUTPUT_BYTES, ge=1024, le=OUTPUT_BYTES, description='Default 24576. Byte cap for the entire JSON result, including metadata.')


class CursorCache:
    """Single-use cursors. Only inventory parameters and scan metadata are retained."""

    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def put(self, scope, kind, value):
        token = uid()
        with self.lock:
            self.entries[token] = (monotonic(), scope, kind, value)
            if len(self.entries) > 64:
                self.entries.popitem(last=False)
        return token

    def get(self, token, scope, kind, *, consume=False):
        with self.lock:
            entry = self.entries.get(token)
            if not entry or entry[1:3] != (scope, kind):
                return None
            if monotonic() - entry[0] >= 900:
                del self.entries[token]
                return None
            if consume:
                del self.entries[token]
            else:
                self.entries[token] = (monotonic(), *entry[1:])
                self.entries.move_to_end(token)
            return entry[3]


CACHED_SCANS = CursorCache()


def coverage():
    return {'enumerated': 0, 'content_files': 0, 'metadata_only': 0, 'read_bytes': 0,
            'errors': 0, 'skipped': {}, 'total_entries': None}


def skip(stats, reason, *, error=False):
    stats['skipped'][reason] = stats['skipped'].get(reason, 0) + 1
    stats['errors'] += int(error)


def stopped(reason):
    result = {'coverage': coverage(), 'truncated': True, 'stop_reason': reason, 'next_cursor': None}
    if reason == 'unsupported':
        result['error_code'] = 'unsupported_capability'
    return result


def matches(path, patterns):
    return any(fnmatchcase(path, pattern) or fnmatchcase(path.rsplit('/', 1)[-1], pattern)
               or (pattern.startswith('**/') and fnmatchcase(path, pattern[3:])) for pattern in patterns)


def resource_path(root, child):
    if root.startswith('workspace://'):
        return f"{root.rstrip('/')}/{child}"
    return str(PurePosixPath(root) / child)


TEXT_SUFFIXES = frozenset(
    '.txt .md .rst .log .csv .tsv .json .jsonl .xml .yaml .yml .toml .ini '
    '.py .js .ts .jsx .tsx .java .go .rs .sql .html .css .sh .c .cpp .h .rb .php'.split()
)
TEXT_FILENAMES = frozenset({'readme', 'license', 'makefile', 'dockerfile'})


@dataclass
class Scan:
    key: tuple
    entries: Iterator[dict]
    pending: tuple | None = None
    inventory_scan_id: str = field(default_factory=uid)
    inventory_page: int = 0


class ProjectAnalysis:
    def __init__(self, workspace, files):
        self.workspace = workspace
        self.files = files
        self.scope = tuple(getattr(workspace, field, None) for field in ('session', 'run', 'task', 'step'))

    def snapshot_page(self, args):
        options = args.model_dump(exclude_defaults=True)
        allowed = {'root', 'cursor', 'query', 'snapshot_page', 'include_hidden'}
        if options.keys() - allowed:
            raise ValueError('快照分页支持 root、cursor、include_hidden 和搜索 query；其他选项请使用普通模式')
        endpoint, path, _ = self.workspace.analysis_root(args.root or '.')
        request_id = page_request.get() or uid()
        if not isinstance(endpoint, WorkspaceAnalysisPort):
            return {'status': 'unsupported', 'error_code': 'unsupported_capability'}
        options: dict
        if isinstance(args, SearchArguments):
            read = endpoint.analysis_search_page
            options = {'query': args.query}
        else:
            read = endpoint.analysis_inventory_page
            options = {'limit': 8}
        if args.include_hidden:
            options['include_hidden'] = True
        result = read(path, request_id=request_id, cursor=args.cursor, **options)
        return dict(result, filters={'include_hidden': bool(args.include_hidden)})

    def byte_page(self, path, offset, limit, expected_version):
        if offset < 0 or not 4 <= limit <= 4096 or (offset and not expected_version):
            raise ValueError('字节分页需要有效的范围和续读版本')
        try:
            endpoint, relative = self.workspace.analysis_file(path)
        except UnsupportedCapability:
            return {'status': 'unsupported', 'error_code': 'unsupported_capability'}
        return endpoint.analysis_range(relative, offset=offset, limit=limit, expected_version=expected_version)

    def inventory_options(self, token):
        return CACHED_SCANS.get(token, self.scope, 'inventory_id')

    def _open(self, kind, root, depth, hidden, cursor, options):
        if not hasattr(self.workspace, 'analysis_root'):
            return None, 'unsupported'
        endpoint, relative, identity = self.workspace.analysis_root(root)
        if not isinstance(endpoint, WorkspaceAnalysisEntriesPort):
            return None, 'unsupported'
        key = (identity, root, depth, hidden, json_bytes(options))
        if cursor:
            existing = CACHED_SCANS.get(cursor, (self.scope, key), kind, consume=True)
            return (existing, None) if existing else (None, 'cursor_expired')
        return Scan(key, iter(endpoint.analysis_entries(relative, max_depth=depth, include_hidden=hidden))), None

    def _page(self, scan, stats, limit, deadline):
        for _ in range(limit):
            if monotonic() >= deadline:
                return 'time_limit'
            item = next(scan.entries, None)
            if item is None:
                return 'complete'
            if 'stop_reason' in item:
                return item['stop_reason'] + '_incomplete'
            stats['enumerated'] += 1
            if item.get('skip'):
                skip(stats, item['skip'], error=item.get('error', False))
                continue
            if item.get('depth_limited'):
                skip(stats, 'depth_limit')
            yield item
        return 'entry_limit'

    def _result(self, kind, scan, stats, reason, **payload):
        continuable = reason in {'entry_limit', 'time_limit', 'hit_limit', 'output_limit', 'read_limit'}
        return dict(payload, coverage=stats, truncated=reason != 'complete' or bool(stats['skipped']),
                    stop_reason=reason, next_cursor=CACHED_SCANS.put(
                        (self.scope, scan.key), kind, scan) if continuable else None)

    def inventory(self, args):
        stats = coverage()
        opts = args.model_dump(exclude={'cursor'})
        scan, error = self._open('inventory', args.root, args.max_depth, args.include_hidden, args.cursor, opts)
        if error:
            return stopped(error)
        inventory_id = CACHED_SCANS.put(self.scope, 'inventory_id', opts)
        extensions, directories, sizes, types = Counter(), Counter(), Counter(), Counter()
        samples, largest = [], []
        file_bytes = text_bytes = unknown_types = 0
        page = self._page(scan, stats, args.max_entries, monotonic() + 2)
        while True:
            try:
                item = next(page)
            except StopIteration as end:
                reason = end.value
                break
            path = item['path']
            if matches(path, args.exclude) or (args.include and not matches(path, args.include)):
                skip(stats, 'filtered')
                continue
            stats['metadata_only'] += 1
            types[item['type']] += 1
            directories[path.split('/')[0] if '/' in path or item['type'] == 'directory' else '.'] += 1
            if len(samples) < 8 and len(path.encode()) <= 512:
                samples.append(item)
            if item['type'] == 'file':
                extension = PurePosixPath(path).suffix.lower() or '(none)'
                extensions[extension[:100]] += 1
                size = item['size_bytes']
                file_bytes += size
                if extension in TEXT_SUFFIXES or PurePosixPath(path).name.lower() in TEXT_FILENAMES:
                    text_bytes += size
                else:
                    unknown_types += 1
                sizes['under_1MiB' if size < 2**20 else '1_to_100MiB' if size < 100 * 2**20 else '100MiB_plus'] += 1
                if len(path.encode()) <= 512:
                    largest = sorted([*largest, item], key=lambda row: (-row['size_bytes'], row['path']))[:8]
        scan.inventory_page += 1
        result = self._result(
            'inventory', scan, stats, reason, inventory_id=inventory_id, root=args.root,
            filters={'include_hidden': args.include_hidden, 'include': args.include,
                     'exclude': args.exclude, 'max_depth': args.max_depth},
            counts=dict(types), extensions=dict(extensions.most_common(20)),
            top_directories=dict((key[:100], count) for key, count in directories.most_common(12)),
            size_buckets=dict(sizes), samples=samples, largest=largest, counts_scope='page',
            file_bytes=file_bytes, text_candidate_bytes=text_bytes, unknown_text_type_files=unknown_types,
            scan_id=scan.inventory_scan_id, page_number=scan.inventory_page,
        )
        while len(json_bytes(result)) > OUTPUT_BYTES and (samples or largest):
            (samples if samples else largest).pop()
        return result

    def search(self, args, inventory):
        try:
            return self._search(args, inventory)
        except NotADirectoryError as error:
            raise ValueError(
                'project_search 的 root 必须是目录，不能是文件路径。'
                '已知单个文件的内容请用 project_read 或 project_read_many，'
                '或用 include 过滤到具体文件。'
            ) from error

    def _search(self, args, inventory):
        root = args.root or (inventory['root'] if inventory else '.')
        depth = inventory['max_depth'] if inventory else 12
        hidden = args.include_hidden if args.include_hidden is not None else bool(inventory and inventory['include_hidden'])
        filters = {'include_hidden': hidden, 'include': args.include, 'max_depth': depth,
                   'inventory_id': args.inventory_id}
        options = (args.model_dump(exclude={'cursor'}), inventory)
        stats = coverage()
        scan, error = self._open('search', root, depth, hidden, args.cursor, options)
        if error:
            return stopped(error)
        deadline = monotonic() + 2
        page = self._page(scan, stats, PAGE_ENTRIES, deadline)
        hits = []
        size = 0
        while True:
            if scan.pending:
                item, start_line, observation = scan.pending
                scan.pending = None
            else:
                try:
                    item = next(page)
                except StopIteration as end:
                    reason = end.value
                    break
                start_line, observation = 0, None
            path = item['path']
            if ((inventory and (matches(path, inventory['exclude']) or
                                (inventory['include'] and not matches(path, inventory['include']))))
                    or (args.include and not matches(path, args.include))):
                skip(stats, 'filtered')
                continue
            if len(path.encode()) > 1024:
                skip(stats, 'path_limit')
                continue
            target = resource_path(root, path)
            if args.mode == 'name':
                stats['metadata_only'] += 1
                found = [{'path': target, 'line': None, 'snippet': path}] if args.query.casefold() in PurePosixPath(path).name.casefold() else []
            elif item['type'] != 'file':
                stats['metadata_only'] += 1
                continue
            else:
                remaining = deadline - monotonic()
                bytes_left = FILESIZELIMIT - stats['read_bytes']
                if remaining <= 0 or bytes_left < TEXT_BYTES:
                    scan.pending = (item, start_line, observation)
                    reason = 'time_limit' if remaining <= 0 else 'read_limit'
                    break
                try:
                    response = self.workspace.analysis_search(
                        target, query=args.query, mode=args.mode, context_lines=args.context_lines,
                        max_hits=args.max_hits - len(hits), start_line=start_line,
                        observation=observation, timeout_seconds=remaining, max_bytes=TEXT_BYTES,
                    )
                except UnsupportedCapability:
                    return stopped('unsupported')
                except (OSError, ValueError, KeyError):
                    skip(stats, 'unreadable', error=True)
                    continue
                stats['read_bytes'] += response['read_bytes']
                status = response['status']
                if status != 'ok':
                    skip(stats, status, error=status in {'stale', 'regex_timeout'})
                found = [dict(hit, path=target) for hit in response.get('hits', [])]
            for hit in found:
                cost = len(json_bytes(hit)) + 1
                envelope = len(json_bytes({'root': root, 'coverage': stats}))
                if size + cost + envelope > OUTPUT_BYTES - 512:
                    if not hits:
                        skip(stats, 'output_limit')
                        continue
                    scan.pending = (item, hit['line'] - 1 if hit['line'] else 0, hit.get('observation'))
                    return self._result('search', scan, stats, 'output_limit', hits=hits, root=root, filters=filters)
                hits.append(hit)
                size += cost
            if args.mode != 'name':
                if 'next_line' in response:
                    scan.pending = (item, response['next_line'], response['observation'])
                elif response['status'] == 'ok':
                    stats['content_files'] += 1
            if len(hits) >= args.max_hits:
                reason = 'hit_limit'
                break
            if monotonic() >= deadline:
                reason = 'time_limit'
                break
        return self._result('search', scan, stats, reason, hits=hits, root=root, filters=filters)

    def search_file(self, args):
        stats = coverage()
        path = args.path
        start_line = 0
        observation = None
        if args.cursor:
            state = CACHED_SCANS.get(args.cursor, self.scope, 'search')
            if not state or state.get('path') != path:
                return stopped('cursor_expired')
            start_line = state['start_line']
            observation = state['observation']
        deadline = monotonic() + 2
        try:
            response = self.workspace.analysis_search(
                path, query=args.query, mode=args.mode, context_lines=args.context_lines,
                max_hits=args.max_hits, start_line=start_line, observation=observation,
                timeout_seconds=max(0.0, deadline - monotonic()), max_bytes=TEXT_BYTES,
            )
        except UnsupportedCapability:
            return stopped('unsupported')
        except (OSError, ValueError, KeyError):
            return stopped('unreadable')
        stats['read_bytes'] = response.get('read_bytes', 0)
        if response.get('status') != 'ok':
            return stopped(response.get('status') or 'unreadable')
        hits = [dict(hit, path=path) for hit in response.get('hits', [])]
        next_line = response.get('next_line')
        reason = 'hit_limit' if next_line is not None else 'complete'
        next_cursor = CACHED_SCANS.put(self.scope, 'search', {
            'path': path, 'start_line': next_line, 'observation': response.get('observation'),
        }) if next_line is not None else None
        return {'hits': hits, 'coverage': stats, 'truncated': reason != 'complete',
                'stop_reason': reason, 'next_cursor': next_cursor}

    @staticmethod
    def _metadata_limit(result):
        """Report item positions when their original paths exceed the output budget."""
        return dict(
            result, truncated=True, stop_reason='output_limit',
            items=[{'index': index, 'status': row['status'] if row['status'] != 'ok' else 'output_limit'}
                   for index, row in enumerate(result['items'])],
        )

    def read_many(self, args, grants):
        stats = coverage()
        result = dict(items=[], coverage=stats, truncated=False, stop_reason='complete', next_cursor=None)

        def read(path):
            allowed, grant = grants[path]
            if not allowed:
                return {'status': 'permission_denied'}, None
            if not hasattr(self.workspace, 'analysis_text'):
                return {'status': 'unsupported', 'error_code': 'unsupported_capability'}, None
            token = self.workspace.once.set(grant) if grant else None
            try:
                return self.workspace.analysis_text(path, max_bytes=TEXT_BYTES, versioned=True)
            except UnsupportedCapability:
                return {'status': 'unsupported', 'error_code': 'unsupported_capability'}, None
            except PermissionError:
                return {'status': 'permission_denied'}, None
            except FileNotFoundError:
                return {'status': 'not_found'}, None
            except (OSError, ValueError, KeyError):
                return {'status': 'unreadable'}, None
            finally:
                if token is not None:
                    self.workspace.once.reset(token)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {path: pool.submit(copy_context().run, read, path) for path in grants}
            # One physical read per requested path, including repeated ranges.
            loaded = {path: future.result() for path, future in futures.items()}
        for value, _ in loaded.values():
            stats['read_bytes'] += value.get('read_bytes', 0)
        stats['content_files'] = sum(value['status'] == 'ok' for value, _ in loaded.values())
        pages = []
        for item in args.items:
            value, key = loaded[item.path]
            status = value['status']
            version = value.get('version')
            if status == 'ok' and item.expected_version is not None and version != item.expected_version:
                status = 'stale'
            row = {'path': item.path, 'status': status}
            result['items'].append(row)
            if status != 'ok':
                skip(stats, status, error=True)
                continue
            by_line = item.line_start is not None or item.line_count is not None
            units = value['content'].splitlines(keepends=True) if by_line else value['content']
            first = (item.line_start or 1) - 1 if by_line else (item.offset or 0)
            count = (item.line_count or 80) if by_line else (item.limit or 2000)
            if first > len(units):
                row['status'] = 'invalid_range'
                skip(stats, 'invalid_range', error=True)
                continue
            unit = 'line' if by_line else 'unicode_character'
            row.update(unit=unit, start=first + int(by_line), count=0, next_start=None,
                       total=len(units), version=version, content='')
            pages.append((row, units, first, count, by_line, key))
        stats['enumerated'] = len(args.items)
        if len(json_bytes(result)) + len(pages) * 40 > args.max_output_bytes:
            return self._metadata_limit(result)
        for index, (row, units, first, count, by_line, key) in enumerate(pages):
            available = args.max_output_bytes - len(json_bytes(result)) - len(pages) * 40
            remaining = len(pages) - index
            allowance = max(0, available // remaining)
            low, high = 0, min(count, len(units) - first)
            while low < high:
                middle = (low + high + 1) // 2
                content = ''.join(units[first:first + middle])
                if len(json_bytes(content)) - 2 <= allowance:
                    low = middle
                else:
                    high = middle - 1
            end = first + low
            row.update(content=''.join(units[first:end]), count=low,
                       next_start=end + int(by_line) if end < len(units) else None)
            if not low and first < len(units):
                row['status'] = 'output_limit'
                skip(stats, 'output_limit')
            elif version := row['version']:
                self.files.observed_versions[key] = version
        result['truncated'] = bool(stats['skipped']) or any(row.get('next_start') is not None for row in result['items'])
        if result['truncated']:
            result['stop_reason'] = 'partial'
        if len(json_bytes(result)) > args.max_output_bytes:
            return self._metadata_limit(result)
        return result
