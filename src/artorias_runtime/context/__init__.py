"""Ordered, provider-independent input sections."""
import json
from dataclasses import dataclass, field
from typing import Literal

from .budget import ReductionPriority


@dataclass(frozen=True)
class ContextSection:
    name: str
    kind: str
    content: object
    priority: ReductionPriority = ReductionPriority.REQUIRED
    role: str = 'system'
    wire_name: str | None = None
    group: str | None = None
    json_content: bool = False

    @property
    def source_position(self):
        # History uses its persisted message ID. Named runtime blocks have
        # one position per envelope, independent of their current list index.
        if self.group is None:
            return None
        return f'artorias-context:{self.group}:{self.name}'



@dataclass
class ContextEnvelope:
    mode: Literal['conversation', 'execution', 'planner']
    sections: list[ContextSection] = field(default_factory=list)
    instructions: str = ''


def render_message(section):
    content = json.dumps(section.content, ensure_ascii=False) if section.json_content else section.content
    message = {'role': section.role, 'content': content}
    if section.wire_name:
        message['name'] = section.wire_name
        message['content'] = label_content(section.wire_name, content)
    if section.source_position is not None:
        message['id'] = section.source_position
    return message


def render(envelope):
    return [render_message(section) for section in envelope.sections]


def label_content(name, content):
    return f'{name}\n{content}'


def unlabel_content(name, content):
    prefix = f'{name}\n'
    return content.removeprefix(prefix)
