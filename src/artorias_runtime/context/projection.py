"""Request projections keep authorized references when removing long previews."""
import json
import logging
from collections import defaultdict
from dataclasses import replace

from . import label_content, unlabel_content
from .archetypes import empty_with_ref, head_tail, skeleton_task, summary_steps, task_shell
from .budget import Reduction, ReductionPriority, fit_context

logger = logging.getLogger(__name__)


def _without_preview(record, field, marker):
    return {**record, field: '', **marker} if record.get(field) else record


def snapshot_reductions(body):
    for field, text, priority in (
        ('source_results', 'content', ReductionPriority.PREVIEW),
        ('source_messages', 'content', ReductionPriority.DEPENDENCY),
        ('dependency_results', 'preview', ReductionPriority.DEPENDENCY),
        ('history', 'content', ReductionPriority.PREVIEW),
    ):
        records = body.get(field, [])
        order = reversed(range(len(records))) if field in ('history', 'source_results') else range(len(records))
        for index in order:
            record = records[index]
            ref = record.get('result_ref')
            message = record.get('message_ref')
            if not ref and not message:
                continue
            key = message or f"{ref['run_id']}:{ref.get('step_key', '')}"
            for phase, operation in enumerate((head_tail, empty_with_ref), 1):
                def apply(value, field=field, index=index, text=text, operation=operation):
                    rows = list(value[field])
                    rows[index] = operation(rows[index], text)
                    return {**value, field: rows}
                yield Reduction(field, priority, apply, (key,), phase)
    history = defaultdict(set)
    for record in body.get('history', []):
        if not record.get('result_ref'):
            history[record['run_id']].add(record['message_id'])
    if history:
        yield Reduction('history', ReductionPriority.RECENT, lambda value: dict(value, history=[
            item if item.get('result_ref') else head_tail(item) for item in value['history']]))
    for ids in history.values():
        yield Reduction('history', ReductionPriority.RECENT, lambda value, ids=ids: {
            **value, 'history': [item for item in value['history'] if item['message_id'] not in ids],
        }, phase=2)
    if body.get('previous_attempt'):
        yield Reduction('previous_attempt', ReductionPriority.PREVIEW, skeleton_task)
    if body.get('task'):
        for phase, operation in enumerate((skeleton_task, task_shell), 1):
            yield Reduction('task_summary', ReductionPriority.PREVIEW,
                lambda value, op=operation: dict(value, task=op(value['task'])), (body['task']['id'],), phase)


def _optional_groups(sections):
    groups = defaultdict(list)
    for section in sections:
        if section.priority != ReductionPriority.REQUIRED and section.group is not None:
            groups[(section.priority, section.group)].append(section)
    for (priority, group), batch in groups.items():
        for section in batch:
            if section.kind == 'interaction':
                def truncate(messages, section=section):
                    def shorten(msg):
                        if msg.id != section.source_position or not isinstance(msg.content, str):
                            return msg
                        prefix, separator, text = msg.content.partition('\n')
                        if not separator or not prefix.startswith('[Historical message_ref:'):
                            return msg
                        row = head_tail({'content': text, 'message_ref': section.name})
                        if not row.get('truncated'):
                            return msg
                        return msg.model_copy(update={'content': prefix + separator + row['content'],
                            'response_metadata': {**msg.response_metadata, **{k:row[k] for k in (
                                'truncated', 'total_chars', 'next_offset')}}})
                    return [shorten(msg) for msg in messages]
                yield Reduction('recent', priority, truncate)
            if section.wire_name == 'artorias_session_summary' and '{' in section.content:
                prefix = section.content.split('{', 1)[0]
                for step in summary_steps(json.loads(section.content[len(prefix):])):
                    def reduce_summary(messages, step=step, section=section, prefix=prefix):
                        remaining = list(messages)
                        for index, msg in enumerate(messages):
                            if msg.id == section.source_position and msg.name == section.wire_name:
                                raw = unlabel_content(msg.name, msg.content)
                                value = step.apply(json.loads(raw.removeprefix(prefix)))
                                text = label_content(msg.name, prefix + json.dumps(value, ensure_ascii=False))
                                remaining[index] = msg.model_copy(update={'content': text})
                        return remaining
                    yield replace(step, apply=reduce_summary)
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
        yield Reduction(batch[0].name if len(batch) == 1 else 'recent', priority, omit, phase=2)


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
            }, tuple(dependencies), phase=2)] if dependencies else []
            if dependencies:
                reductions.insert(0, Reduction('unit_dependencies', ReductionPriority.DEPENDENCY,
                    lambda value: dict(value, dependency_results={
                        k: head_tail(v, 'preview', tool='read_work_unit_result', args={'key': k})
                        for k, v in value['dependency_results'].items()})))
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



def fit_messages(messages, sections, fits, extra=()):
    if fits(messages):
        return messages, []
    return fit_context(messages, [*_optional_groups(sections), *_named_projections(messages), *extra], fits)
