"""Estimate the logical request, including media, independently of HTTP encoding."""

import base64
import json
import math
import os
import struct
from dataclasses import dataclass

from artorias_shared.token_budget import estimate_tokens, token_limits


def png_size(data):
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w and h:
            return w, h
    return None, None


@dataclass(frozen=True)
class ContextBudget:
    limit: int
    output: int
    patch: int
    max_pixels: int

    @classmethod
    def resolve(cls, provider, model, *, native_qwen=True):
        flash = native_qwen and provider == "qwen" and model == "qwen3.8-flash"
        window = int(os.getenv("ARTORIAS_CUR_CONTEXT_WINDOW", "1000000" if flash else "128000"))
        maximum = int(os.getenv("ARTORIAS_CUR_MAX_OUTPUT", "131072" if flash else "8192"))
        if flash:
            window, maximum = min(window, 1_000_000), min(maximum, 131072)
        output, usable = token_limits(window, maximum)
        cap = min(usable, 983616 if flash else 96000)
        if "ARTORIAS_CUR_INPUT_TOKENS" in os.environ:
            cap = min(usable, int(os.environ["ARTORIAS_CUR_INPUT_TOKENS"]))
        patch = int(os.getenv("ARTORIAS_CUR_IMAGE_PATCH", "32" if provider == "qwen" else "28"))
        pixels = int(os.getenv("ARTORIAS_CUR_MAX_PIXELS", "2621440" if flash else "16777216"))
        if min(cap, output, patch, pixels) <= 0:
            raise ValueError("Invalid CUR context budget")
        return cls(min(cap, 983616) if flash else cap, output, patch, pixels)

    @property
    def trigger(self):
        return int(self.limit * 0.8)

    def image(self, data):
        w, h = png_size(data)
        if not w:
            return math.ceil(self.max_pixels / self.patch**2) + 2
        # Round up to the vision grid. Account for server-side resizing.
        scale = min(1.0, math.sqrt(self.max_pixels / (w * h)))
        if self.patch == 32:
            scale = max(scale, math.sqrt(65536 / (w * h)))
        return math.ceil(w * scale / self.patch) * math.ceil(h * scale / self.patch) + 2

    def cost(self, messages, tools):
        tokens = 0
        payload = []
        for message in messages:
            content = message.content
            if isinstance(content, list):
                text = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "image_url":
                        url = block["image_url"]["url"]
                        # Only the first 24 PNG bytes are required for IHDR.
                        tokens += self.image(base64.b64decode(url[url.index(",") + 1 : url.index(",") + 33]))
                    else:
                        text.append(block)
                content = text
            payload.append(dict(message.model_dump(exclude={"content"}), content=content))
        return tokens + estimate_tokens(
            json.dumps([tools, payload], ensure_ascii=False, separators=(",", ":"))
        )
