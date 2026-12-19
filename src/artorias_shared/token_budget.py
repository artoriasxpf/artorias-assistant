"""Provider-independent context estimates shared by Runtime and Device."""
import re

_SEGMENTS = re.compile(
    r'[A-Za-z]+|[0-9]+|[\u3400-\u4dbf\u4e00-\u9fff]+|[ \t]+|\n+|[\x00-\x7f]|[^\x00-\x7f]'
)


def estimate_tokens(text: str) -> int:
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


def token_limits(window: int, max_output: int) -> tuple[int, int]:
    """Return output reserve and usable input after safety margin."""
    output = min(window * 15 // 100, max_output)
    safety = max(512, window // 50)
    return output, window - output - safety
