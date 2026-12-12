"""Request projections keep authorized references when removing long previews."""
import json
import logging
from collections import defaultdict
from dataclasses import replace

from . import label_content, unlabel_content
from .budget import Reduction, ReductionPriority, fit_context

logger = logging.getLogger(__name__)


def _without_preview(record, field, marker):
    return {**record, field: '', **marker} if record.get(field) else record


def snapshot_reductions(body):
    for field, text_field, marker, priority in (
        ('source_results', 'content', {'has_more': True}, ReductionPriority.PREVIEW),
        ('source_messages', 'content', {'next_offset': 0}, ReductionPriority.DEPENDENCY),
        ('dependency_results', 'preview', {'has_more': True}, ReductionPriority.DEPENDENCY),
    ):
        if not body.get(field):
            continue
        refs = tuple(record.get('message_ref') or
                     f"{record['result_ref']['run_id']}:{record['result_ref']['step_key']}"
                     for record in body[field])
        yield Reduction(field, priority, lambda value, field=field, text=text_field, marker=marker: {
            **value, field: [_without_preview(record, text, marker) for record in value[field]],
        }, refs)
    history = defaultdict(set)
    for record in body.get('history', []):
        if record.get('result_ref'):
            ref = record['result_ref']
            message_id = record['message_id']

            def omit_preview(value, message_id=message_id):
                return {**value, 'history': [
                    _without_preview(item, 'content', {'has_more': True})
                    if item['message_id'] == message_id else item for item in value['history']
                ]}

            yield Reduction('history', ReductionPriority.PREVIEW, omit_preview, (f"{ref['run_id']}:{ref['step_key']}",))
        else:
            history[record['run_id']].add(record['message_id'])
    for ids in history.values():
        yield Reduction('history', ReductionPriority.RECENT, lambda value, ids=ids: {
            **value, 'history': [item for item in value['history'] if item['message_id'] not in ids],
        })
    if (body.get('previous_attempt') or {}).get('steps') is not None:
        from artorias_runtime.tasks.attempts import attempt_overview

        attempt = body['previous_attempt']
        yield Reduction('previous_attempt', ReductionPriority.PREVIEW, lambda value: {
            **value, 'previous_attempt': attempt_overview(value['previous_attempt']),
        }, (attempt['run'],))
    if body.get('task', {}).get('summary'):
        yield Reduction('task_summary', ReductionPriority.PREVIEW, lambda value: {
            **value, 'task': {**value['task'], 'summary': ''},
        }, (body['task']['id'],))


def _optional_groups(sections):
    groups = defaultdict(list)
    for section in sections:
        if section.priority != ReductionPriority.REQUIRED and section.group is not None:
            groups[(section.priority, section.group)].append(section)
    for (priority, group), batch in groups.items():
        def omit(messages, batch=batch, group=group):
            remaining = list(messages)
            for section in batch:
                role = {'user': 'human', 'assistant': 'ai', 'system': 'system'}[section.role]
                matches = [
                    index for index, message in enumerate(remaining)
                    if message.id == section.source_position
                    and message.type == role and message.name == section.wire_name
                    and not getattr(message, 'tool_calls', None)
                ]
                if len(matches) != 1:
                    logger.warning('context reduction skipped group=%s section=%s matches=%d',
                                   group, section.name, len(matches))
                    return messages
                del remaining[matches[0]]
            return remaining
        yield Reduction(batch[0].name if len(batch) == 1 else 'recent', priority, omit)


def _named_projections(messages):
    for message in messages:
        if message.type != 'system' or message.name not in {'artorias_task_snapshot', 'artorias_work_unit'}:
            continue
        body = json.loads(unlabel_content(message.name, message.content))
        if message.name == 'artorias_task_snapshot':
            reductions = snapshot_reductions(body)
        else:
            dependencies = body['dependency_results']
            reductions = [Reduction('unit_dependencies', ReductionPriority.DEPENDENCY, lambda value: {
                **value, 'dependency_results': {
                    key: _without_preview(record, 'preview', {'has_more': True})
                    for key, record in value['dependency_results'].items()
                },
            }, tuple(dependencies))] if dependencies else []
        for reduction in reductions:
            def apply(current, name=message.name, reduction=reduction):
                for index, previous in enumerate(current):
                    if previous.type == 'system' and previous.name == name:
                        original = json.loads(unlabel_content(name, previous.content))
                        reduced = reduction.apply(original)
                        if reduced == original:
                            break
                        content = label_content(name, json.dumps(reduced, ensure_ascii=False))
                        return [*current[:index], previous.model_copy(update={'content': content}), *current[index + 1:]]
                return current

            yield replace(reduction, apply=apply)



def fit_messages(messages, sections, fits):
    if fits(messages):
        return messages, []
    return fit_context(messages, [*_optional_groups(sections), *_named_projections(messages)], fits)
