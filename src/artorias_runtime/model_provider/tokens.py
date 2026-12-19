"""Local token estimate for the model request, including protocol fields."""
import json
from dataclasses import dataclass

from langchain_core.messages import BaseMessage

from artorias_shared.token_budget import estimate_tokens

INPUT_TOKEN_COUNT_METHOD = 'estimated'


@dataclass(frozen=True)
class InputTokenCount:
    tokens: int
    request_bytes: int
    method: str = INPUT_TOKEN_COUNT_METHOD


def count_input_tokens(messages, envelope=None) -> InputTokenCount:
    """Estimate the input for ledger and preflight without invoking the provider."""
    payload = {**(envelope or {}), 'messages': [
        message.model_dump(exclude={'id', 'artifact', 'usage_metadata', 'response_metadata'},
                           exclude_defaults=True)
        if isinstance(message, BaseMessage) else message for message in messages
    ]}
    serialized = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=str)
    # A small allowance covers role delimiters and other adapter framing.
    return InputTokenCount(estimate_tokens(serialized) + 32 + 4 * len(messages),
                           len(serialized.encode('utf-8')))
