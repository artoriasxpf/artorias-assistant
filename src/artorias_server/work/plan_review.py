"""Collect bounded planning signals from completed exploration rounds."""
import json

from langchain_core.messages import AIMessage, ToolMessage

from artorias_server.runtime.budget import _request_limit
from artorias_server.tools.project_analysis import matches
from .repository import record_plan_review

EXPLORATION_TOOLS = {'project_inventory', 'project_list', 'project_read', 'project_read_many'}
FILE_THRESHOLD = 30
MAX_TRACKED_RANGES = 128


def _completed_round(messages):
    replies = {}
    for message in reversed(messages):
        if isinstance(message, ToolMessage):
            replies[message.tool_call_id] = message
        else:
            if isinstance(message, AIMessage) and message.tool_calls:
                return message.tool_calls, replies
            break
    return [], {}


def _observations(messages):
    calls, replies = _completed_round(messages)
    if not calls or any(call['id'] not in replies for call in calls):
        return None, []
    observations = []
    for call in calls:
        if call['name'] not in EXPLORATION_TOOLS:
            continue
        reply = replies[call['id']]
        if reply.status != 'success':
            continue
        try:
            payload = json.loads(reply.content)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            observations.append((call, payload))
    return calls[0]['id'], observations


class PlanReview:
    def __init__(self, store, run, workspace):
        self.store = store
        self.run = run
        self.workspace = workspace

    def _target(self, path, *, directory=False):
        space, target = self.workspace._target(path, directory=directory)
        return (space['location_id'], space.get('id')), target

    def _update_scope(self, facts, name, payload):
        if name == 'project_inventory':
            if payload.get('counts_scope') != 'page' or not payload.get('scan_id'):
                return
            scan_id, page = payload['scan_id'], payload['page_number']
            root, filters = payload['root'], payload['filters']
            count = payload['counts'].get('file', 0)
            size = payload['text_candidate_bytes']
            scope = facts.get('inventory', {})
            if scope.get('scan_id') == scan_id:
                if page != scope['page'] + 1:
                    return
                count += scope['count']
                size += scope['size']
            elif page != 1:
                return
            facts['inventory'] = dict(scan_id=scan_id, page=page, root=root, count=count,
                                      size=size, depth=filters['max_depth'],
                                      filters=filters, truncated=payload['truncated'])
        elif isinstance(payload.get('entries'), list):
            files = [row for row in payload['entries'] if row.get('type') == 'file']
            sizes = (row.get('size_bytes') for row in files)
            facts['list'] = dict(root=payload['path'], depth=1,
                                 count=len(files),
                                 size=sum(size for size in sizes if type(size) is int and size >= 0),
                                 truncated=False)

    def _reads(self, facts, name, args, payload):
        rows = payload.get('items', []) if name == 'project_read_many' else [payload]
        for row in rows:
            content = row.get('content')
            if row.get('status', 'ok') != 'ok' or not isinstance(content, str) or not content:
                continue
            path = row.get('path', args.get('path'))
            if not path:
                continue
            identity, target = self._target(path)
            unit = row.get('unit', 'unicode_character')
            start = row.get('start', row.get('offset', args.get('offset', 0)))
            length = {'byte': len(content.encode()), 'line': row.get('count', 0)}.get(unit, len(content))
            end = start + length
            ranges = facts.setdefault('read_ends', {})
            key = json.dumps([identity, str(target), unit])
            if end <= ranges.get(key, -1) or (key not in ranges and len(ranges) >= MAX_TRACKED_RANGES):
                continue
            ranges[key] = end
            more = row.get('next_start') is not None or row.get('next_offset') is not None
            yield identity, target, more

    def _in_scope(self, scope, kind, read):
        space, path, _ = read
        identity, root = self._target(scope['root'], directory=True)
        if space != identity or root not in path.parents:
            return False
        relative = path.relative_to(root)
        if len(relative.parts) > scope['depth']:
            return False
        if kind == 'list':
            return True
        filters = scope['filters']
        if not filters['include_hidden'] and any(part.startswith('.') for part in relative.parts):
            return False
        name = relative.as_posix()
        return not matches(name, filters['exclude']) and (
            not filters['include'] or matches(name, filters['include'])
        )

    def hint(self, messages):
        round_id, observations = _observations(messages)
        if not round_id:
            return None

        def update(facts):
            reads = []
            for call, payload in observations:
                try:
                    if call['name'] in {'project_inventory', 'project_list'}:
                        self._update_scope(facts, call['name'], payload)
                    else:
                        reads.extend(self._reads(facts, call['name'], call['args'], payload))
                except (KeyError, TypeError, ValueError):
                    continue
            if not facts:
                return None, None
            facts['read_rounds'] = min(3, facts.get('read_rounds', 0) + 1) if reads else 0
            for kind in ('inventory', 'list'):
                scope = facts.get(kind)
                if not scope or (scope['count'] < FILE_THRESHOLD and scope['size'] < 2 * _request_limit()):
                    continue
                try:
                    matched = any(self._in_scope(scope, kind, read) for read in reads)
                except (KeyError, TypeError, ValueError):
                    continue
                if matched:
                    size = ''
                    if scope['size']:
                        label = '文本候选' if kind == 'inventory' else '文件'
                        size = f'，已知{label}共至少 {scope["size"]} 字节'
                    coverage = '，清单有截断或跳过项' if scope['truncated'] else ''
                    return 'observed_scope', (
                        f'在已探索范围（深度 {scope["depth"]}）已看到至少 {scope["count"]} 个文件'
                        f'{size}{coverage}，当前轮取得了正文。'
                    )
            if facts['read_rounds'] >= 3 and any(more for _, _, more in reads):
                return 'continued_reads', '已连续三轮读取新的正文范围，最新一轮仍有后续页。'
            return None, None

        return record_plan_review(self.store, self.run, round_id, update)
