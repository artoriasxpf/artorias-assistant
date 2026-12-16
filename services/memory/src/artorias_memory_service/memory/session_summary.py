"""Merge evidenced topic changes and select stored summaries for a prompt."""
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from ..engine.tokenizer import Tokenizer
from .schemas import SummaryDraft, TopicSummary


def instant(value):
    if isinstance(value, datetime):
        dt = value
    elif value:
        dt = datetime.fromisoformat(value)
    else:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def cited(topic):
    return list(dict.fromkeys([*topic['message_ids'], *(
        ref for item in topic['items'] for ref in item['message_ids'])]))


def absorb(target, other):
    target['items'] = list({i['item_id']: i for i in target['items'] + other['items']}.values())
    target['message_ids'] = list(dict.fromkeys(target['message_ids'] + other['message_ids']))
    for key, choose in [('started_at', min), ('updated_at', max)]:
        times = [instant(t[key]) for t in (target, other) if t.get(key)]
        if times:
            target[key] = choose(times).isoformat()
    target['created_ordinal'] = min(t.get('created_ordinal') or t['updated_ordinal'] for t in (target, other))
    target['updated_ordinal'] = max(target['updated_ordinal'], other['updated_ordinal'])


def merge(previous, draft, message_ids, ordinal, *, pairs=(), visible=None):
    lookup = {row[k]: row for row in pairs for k in ('user_id', 'assistant_id')}
    if previous and previous.get('schema_version') != 2:
        raise ValueError('Legacy summary requires a rebuild')
    draft = SummaryDraft.model_validate(draft)
    topics = {topic['topic_id']: topic for topic in previous['topics']} if previous else {}
    constraints = previous['session_constraints'] if previous else []

    def evidence(refs, old_refs):
        if not set(refs).intersection(message_ids) or not set(refs) <= message_ids.union(old_refs):
            raise ValueError('Summary change must cite this batch and only known evidence')

    def update_items(items, updates):
        result = {item['item_id']: item for item in items}
        seen = set()
        for update in updates:
            current = result.get(update.item_id) if update.item_id else None
            if update.item_id and (not current or update.item_id in seen):
                raise ValueError('Unknown or repeated summary item ID')
            if current and update.kind != current['kind']:
                raise ValueError('Preserve the item kind and create a separate item for a new decision')
            evidence(update.message_ids, current['message_ids'] if current else [])
            item_id = update.item_id or uuid4().hex
            seen.add(item_id)
            result[item_id] = dict(update.model_dump(), item_id=item_id, updated_ordinal=ordinal)
        return list(result.values())

    seen = set()
    for change in draft.topics:
        current = topics.get(change.topic_id) if change.topic_id else None
        if visible is not None and any(i not in visible for i in [change.topic_id, *change.merge_topic_ids] if i):
            raise ValueError('Hidden or sealed topic')
        if change.topic_id and (not current or change.topic_id in seen):
            raise ValueError('Unknown or repeated summary topic ID')
        if not current and (not change.title or not change.overview):
            raise ValueError('A new topic requires a title and overview')
        topic_id = change.topic_id or uuid4().hex
        seen.add(topic_id)
        topic = dict(current) if current else {'topic_id': topic_id, 'items': []}
        for source in change.merge_topic_ids:
            if not current or source in seen or source not in topics:
                raise ValueError('Invalid merge source')
            seen.add(source)
            absorb(topic, topics.pop(source))
        if change.title is not None or change.overview is not None:
            evidence(change.message_ids, topic.get('message_ids', []))
            topic.update(title=change.title or topic['title'], overview=change.overview or topic['overview'],
                         message_ids=list(dict.fromkeys(topic.get('message_ids', []) + change.message_ids)))
        elif change.message_ids:
            raise ValueError('Unexpected topic evidence without a title or overview change')
        if change.merge_topic_ids or change.items or change.title is not None or change.overview is not None:
            # Keep supporting IDs when a revised item replaces its old evidence.
            old_ids = cited(topic)
            topic['items'] = update_items(topic['items'], change.items)
            retained = set(cited(topic))
            topic['message_ids'] = [*topic['message_ids'], *(i for i in old_ids if i not in retained)]
            rows = [lookup[i] for i in cited(topic) if i in lookup]
            orders = [r['ordinal'] for r in rows] or [topic.get('updated_ordinal', ordinal) if lookup else ordinal]
            topic['created_ordinal'] = min([topic.get('created_ordinal') or topic.get('updated_ordinal', ordinal), *orders])
            topic['updated_ordinal'] = max([topic.get('updated_ordinal', 0), *orders])
            for field, key, choose in [('started_at', 'user_created_at', min), ('updated_at', 'assistant_created_at', max)]:
                times = [instant(x) for x in [topic.get(field), *(r.get(key) for r in rows)] if x]
                if times:
                    topic[field] = choose(times).isoformat()
            topics[topic_id] = topic
    return TopicSummary(
        schema_version=2, covered_ordinal=ordinal, version=previous['version'] + 1 if previous else 1,
        topics=list(topics.values()), session_constraints=update_items(constraints, draft.session_constraints),
    ).model_dump()


def window():
    return timedelta(days=max(0, int(os.getenv('ARTORIAS_MEMORY_TOPIC_ACTIVE_DAYS', '7'))))


def outside_window(first, last):
    start, end = (instant(row.get('assistant_created_at')) for row in (first, last))
    return bool(start and end and end - start > window())


def skeleton_topic(topic):
    return dict(topic, items=[], items_omitted=topic.get('items_omitted', 0) + len(topic['items']),
                message_ids=cited(topic))


def project(summary, query, budget, *, for_update=False, reference_time=None):
    cutoff = (instant(reference_time) or datetime.now(timezone.utc)) - window()
    tokenizer = Tokenizer()
    terms = set(tokenizer.tokenize(query, for_index=True))
    result = dict(summary, topics=[], session_constraints=[])

    def size(value):
        return len(json.dumps(value, ensure_ascii=False))

    remaining = budget - size(result)
    if remaining < 0:
        return {}
    for item in sorted(summary['session_constraints'], key=lambda i: -i['updated_ordinal']):
        if not for_update and item['status'] == 'superseded':
            continue
        cost = size(item) + (2 if result['session_constraints'] else 0)
        if cost <= remaining:
            result['session_constraints'].append(item)
            remaining -= cost

    ranked = []
    for topic in summary['topics']:
        updated = instant(topic.get('updated_at'))
        active = updated is not None and updated >= cutoff
        if for_update and not active:
            continue
        items = [i for i in topic['items'] if for_update or i['status'] != 'superseded']
        hit = False
        if terms and not active:
            text = ' '.join([topic['title'], topic['overview'], *(i['text'] for i in items)])
            hit = bool(terms.intersection(tokenizer.tokenize(text, for_index=True)))
        if for_update:
            # A long-running single topic can itself exceed the entire prior.
            # Sample only the model view, never the durable evidence or a runtime skeleton.
            topic = dict(topic, message_ids=topic['message_ids'][-8:])
            items = sorted(items, key=lambda i: (bool(terms.intersection(
                tokenizer.tokenize(i['text'], for_index=True))), i['updated_ordinal']), reverse=True)[:12]
        ranked.append(((active or hit, updated or datetime.min.replace(tzinfo=timezone.utc),
                        topic['updated_ordinal']), dict(topic, items=items)))

    # Reserve skeletons before expanding details. An oversized skeleton must
    # never exclude every following topic or overflow the request.
    expandable = []
    for (full, *_), topic in sorted(ranked, key=lambda row: row[0], reverse=True):
        skeleton = skeleton_topic(topic) if topic['items'] else topic
        if for_update and topic['items'] and size(topic) > remaining:
            kept = []
            for item in topic['items']:
                if size(dict(topic, items=kept + [item])) + 2 <= remaining:
                    kept.append(item)
            topic = dict(topic, items=kept)
            skeleton = topic
        if full and size(topic) <= size(skeleton):
            skeleton = topic
        cost = size(skeleton) + (2 if result['topics'] else 0)
        if cost > remaining:
            continue
        if full and skeleton is not topic:
            expandable.append((len(result['topics']), topic, size(skeleton)))
        result['topics'].append(skeleton)
        remaining -= cost
    for index, topic, base in expandable:
        extra = size(topic) - base
        if extra <= remaining:
            result['topics'][index] = topic
            remaining -= extra
    return result
