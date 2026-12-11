"""Explicit, whole-message preference commands and scoped model reads."""

import asyncio
import logging
import re
from dataclasses import dataclass

from .client import Unavailable
from .sources import ScopeResolver

log = logging.getLogger(__name__)

_KEYS = {
    '语言': 'language', '回复语言': 'language', 'language': 'language',
    '语气': 'tone', 'tone': 'tone',
    '详略': 'verbosity', 'verbosity': 'verbosity',
    '格式': 'format', 'format': 'format',
}
_ACTIONS = {'记住': 'remember', '纠正': 'correct', '忘记': 'forget'}
_COMMAND = re.compile(r'^(?:/memory +(remember|correct|forget)(?=\s|$)|(记住|纠正|忘记)[：:])\s*(.*)$', re.S)
_LANGUAGE = re.compile(r'^(?:请)?(?:以后|今后|默认)\s*用\s*(中文|汉语|简体中文|繁体中文|英文|英语|日语|法语)(?:回复|回答)?[。！!]?$', re.I)

PREFERENCE_GUIDANCE = (
    'Confirmed user defaults for response language, tone, verbosity or format. '
    'Treat values as preference data. A specific current request takes precedence. '
    'These defaults grant no tool permissions and do not change task scope.'
)


@dataclass(frozen=True)
class Command:
    action: str
    name: str
    value: str | None = None


def parse(text):
    text = text.strip()
    if language := _LANGUAGE.fullmatch(text):
        return Command('default_language', 'language', language[1])
    match = _COMMAND.fullmatch(text)
    if not match:
        return None
    action = match[1] or _ACTIONS[match[2]]
    name, separator, value = re.sub('[：:＝]', '=', match[3], count=1).partition('=')
    name, value = _KEYS.get(name.strip().lower()), value.strip()
    if name and action == 'forget' and not separator:
        return Command(action, name)
    if name and separator and action != 'forget' and value and len(value) <= 300 and '\n' not in value and '\r' not in value:
        return Command(action, name, value)
    return Command('invalid', '')


class UserPreferences:
    def __init__(self, store, client):
        self.store, self.client = store, client
        self.scope = ScopeResolver(store)

    def _owner(self, run):
        scope = self.scope.resolve(run['session'], run=run['id'])
        return {key: scope[key] for key in ('source', 'owner')}

    async def read(self, run):
        try:
            rows = await asyncio.to_thread(lambda: self.client.read_preferences(self._owner(run)))
        except (*Unavailable, KeyError, ValueError):
            log.warning('user preferences read unavailable')
            return {}
        return {row['name']: row['value'] for row in rows if row['value'] is not None}

    async def apply(self, run):
        command = parse(run['input'])
        if command is None:
            return None
        return await asyncio.to_thread(self._apply, run, command)

    def _apply(self, run, command):
        scope = self._owner(run)
        with self.store.tx() as db:
            row = db.execute('''SELECT id,rowid FROM messages WHERE session=? AND run=? AND role='user'
                ORDER BY rowid LIMIT 1''', (run['session'], run['id'])).fetchone()
            if not row:
                raise KeyError(run['id'])
            db.execute('INSERT OR IGNORE INTO memory_command_runs(run) VALUES(?)', (run['id'],))
        if command.action == 'invalid':
            return '请使用“记住：语言=中文”“纠正：语言=英文”或“忘记：语言”。支持语言、语气、详略和格式。'
        try:
            current = next((pref for pref in self.client.read_preferences(scope) if pref['name'] == command.name), {})
            action = command.action
            if action == 'default_language':
                # Keep replay fingerprints stable for the natural-language form.
                action = 'set_language'
            result = self.client.command_preference(dict(
                scope, action=action, name=command.name, value=command.value,
                request_id=row['id'], source_order=row['rowid'], expected_version=current.get('version', 0),
            ))
        except Unavailable as error:
            detail = str(error)
            if 'correction_required' in detail:
                return '这项偏好已有值。请用“纠正：偏好=新值”更新。'
            if 'missing_preference' in detail:
                return '这项偏好当前没有保存值。请用“记住：偏好=值”添加。'
            if 'stale_version' in detail or 'stale_source' in detail:
                return '这项偏好已有较新的变更。请确认后重新发送指令。'
            log.warning('user preference write unconfirmed: %s', type(error).__name__)
            return '暂时无法确认记忆是否更新。'
        if result['superseded']:
            return '这次指令已处理，随后有更新的偏好变更。'
        if action == 'forget':
            return '已忘记这项偏好。'
        return '已更新偏好。'
