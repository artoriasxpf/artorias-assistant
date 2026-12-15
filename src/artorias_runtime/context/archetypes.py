"""Pure operations on request copies. References always point to the original data."""
import json

from .budget import Reduction, ReductionPriority as P


def head_tail(record, field='content', *, tool=None, args=None):
    text = record.get(field)
    if not isinstance(text, str) or len(text) <= 1200 or record.get('truncated'):
        return record
    if tool is None:
        if ref := record.get('result_ref'):
            tool, args = 'task_result_read', ref
        elif ref := record.get('message_ref') or record.get('message_id'):
            tool, args = 'read_interaction', {'message_ref': ref}
    hint = ''
    if tool:
        params = ', '.join(f'{k}={json.dumps(v, ensure_ascii=False)}' for k, v in args.items())
        limit = '' if tool in ('context_history_read', 'read_work_unit_result') else ', limit=4000'
        hint = f'，如需查看详情请调用 {tool}({params}, offset=500{limit})'
    marker = f'...[中间已裁剪 {len(text)-800} 字符{hint}]...'
    if len(marker) >= len(text) - 800:
        return record
    return {**record, field: text[:500] + marker + text[-300:], 'truncated': True,
            'total_chars': record.get('total_chars', len(text)), 'next_offset': 500, 'has_more': True}


def empty_with_ref(record, field='content'):
    if not record.get(field):
        return record
    return {**record, field: '', 'has_more': True, 'next_offset': 0}


def lift(value):
    refs = {}

    def visit(obj):
        if isinstance(obj, list):
            for child in obj:
                visit(child)
        elif isinstance(obj, dict):
            for key, child in obj.items():
                if key in ('message_ids', 'source_ids', 'result_refs', 'result_ref', 'message_ref'):
                    name = {'result_ref': 'result_refs', 'message_ref': 'message_ids'}.get(key, key)
                    bucket = refs.setdefault(name, [])
                    for ref in child if isinstance(child, list) else [child]:
                        if ref and ref not in bucket:
                            bucket.append(ref)
                else:
                    visit(child)
    visit(value)
    return refs


def skeleton_task(row):
    from artorias_runtime.tasks.attempts import attempt_overview
    result = dict(row)
    attempt = row.get('previous_attempt') or {}
    if 'steps' in attempt:
        result['previous_attempt'] = {**attempt_overview(attempt), **lift(attempt)}
    for key in ('progress', 'summary', 'recent_steps'):
        value = row.get(key)
        if isinstance(value, (dict, list)) and value:
            values = value if isinstance(value, dict) else {}
            result[key] = {**{k: v for k,v in values.items() if k in (
                'id', 'status', 'overview', 'started_at', 'updated_at', 'conclusion')},
                **lift(value), 'details_omitted': True}
    return result


def task_shell(row):
    data = {k: v for k,v in row.items() if k not in ('progress', 'summary', 'recent_steps')}
    return {**data, **lift([row.get(k) for k in ('progress', 'summary', 'recent_steps',
                                                  'message_ids', 'source_ids', 'result_refs')])}


def summary_steps(summary):
    topics = sorted(summary.get('topics', []),
                    key=lambda t: (t.get('updated_at') or '', t.get('updated_ordinal', 0)))
    for topic in topics:
        if topic.get('items'):
            def shrink(value, tid=topic['topic_id']):
                return dict(value, topics=[
                    {**t, **lift(t), 'items_omitted': len(t['items']) + t.get('items_omitted', 0), 'items': []}
                    if t['topic_id'] == tid else t for t in value['topics']])
            yield Reduction('session_summary', P.SUMMARY, shrink)
    for topic in topics:
        def drop(value, tid=topic['topic_id']):
            return dict(value, topics=[t for t in value['topics'] if t['topic_id'] != tid])
        yield Reduction('session_summary', P.SUMMARY, drop, phase=2)
