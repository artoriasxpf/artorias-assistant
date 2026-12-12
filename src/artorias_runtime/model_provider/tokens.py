"""Local token estimate for the model request, including protocol fields."""
import json
import re
from dataclasses import dataclass

from langchain_core.messages import BaseMessage

INPUT_TOKEN_COUNT_METHOD = 'estimated'
_SEGMENTS = re.compile(
    r'[A-Za-z]+|[0-9]+|[\u3400-\u4dbf\u4e00-\u9fff]+|[ \t]+|\n+|[\x00-\x7f]|[^\x00-\x7f]'
)


@dataclass(frozen=True)
class InputTokenCount:
    tokens: int
    request_bytes: int
    method: str = INPUT_TOKEN_COUNT_METHOD


def _estimate(text: str) -> int:
    tokens = 0
    for match in _SEGMENTS.finditer(text):
        segment = match.group()
        first = segment[0]
        length = len(segment)
        if 'A' <= first <= 'Z' or 'a' <= first <= 'z':
            tokens += (length + 3) // 4
        elif '0' <= first <= '9':
            tokens += (length + 2) // 3
        elif first in ' \t':
            tokens += (length + 7) // 8
        elif '\u3400' <= first <= '\u9fff':
            tokens += (length * 3 + 1) // 2
        elif first.isascii():
            tokens += length
        else:
            tokens += (len(segment.encode('utf-8')) + 1) // 2
    return tokens


def count_input_tokens(messages, envelope=None) -> InputTokenCount:
    """Estimate the input for ledger and preflight without invoking the provider."""
    payload = {**(envelope or {}), 'messages': [
        message.model_dump(exclude={'id', 'artifact', 'usage_metadata', 'response_metadata'},
                           exclude_defaults=True)
        if isinstance(message, BaseMessage) else message for message in messages
    ]}
    serialized = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=str)
    # A small allowance covers role delimiters and other adapter framing.
    return InputTokenCount(_estimate(serialized) + 32 + 4 * len(messages),
                           len(serialized.encode('utf-8')))
