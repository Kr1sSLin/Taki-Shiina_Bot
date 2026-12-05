"""Shared image description provider for independent HTTP and WebSocket workers.

The caller verifies image identity and its turn lease before invoking this
function. Original image bytes, including EXIF and pixels, go to Gemini as the
user authorized. The caller redacts coordinates from the returned *text* before
passing it to the chat model.
"""
import asyncio
import base64
import os
from typing import Any

from google import genai
from google.genai import types

from services.chat.vision_limits import MAX_INLINE_IMAGE_BYTES
from services.chat.public_policy import public_text, require_public_text
from services.chat.input_budget import MODEL_INPUT_BYTES, VISION_OUTPUT_BYTES, ModelBudgetExceeded, validate_output


DEFAULT_VISION_MODEL = "gemini-3.5-flash-lite"

VISION_DESCRIPTION_PROMPT = (
    "你是一个图片描述助手。请客观、准确地描述用户图片中的内容，供后续文本模型参考。\n"
    "要求：\n"
    "1. 输出纯事实描述：画面主体、环境、动作、人物表情、画面中的文字（如有）等。\n"
    "2. 严禁代入任何人设或角色，严禁使用对话语气，严禁评价图片好坏。\n"
    "3. 可辨认的文字请准确引用；文字较多时，只摘录与留言最相关的短句，其余概括。\n"
    "4. 如果图片内容不清晰或无法辨认，直接回答：图片内容无法辨认。\n"
    "5. 200 字以内，直接输出描述正文，不要加标题或前缀。"
)


async def describe_images(images: list[dict[str, Any]], caption: str) -> str:
    """Send exact image bytes to Gemini and return its unmodified description."""
    api_key = os.getenv("GEMINI_API_KEY", "")
    if not api_key:
        raise RuntimeError("vision model is not configured")
    model = (os.getenv("GEMINI_MODEL") or "").strip() or DEFAULT_VISION_MODEL
    prompt = public_text("image_description") + "\n" + VISION_DESCRIPTION_PROMPT + (f"\n\n用户留言：{caption}" if caption else "")
    require_public_text(prompt)
    if len(prompt.encode("utf-8")) > MODEL_INPUT_BYTES:
        raise ModelBudgetExceeded("识图文本输入超过预算")
    inline_size = len(prompt.encode("utf-8")) + sum(len(base64.b64encode(image["raw"])) for image in images) + 1_000_000
    if sum(len(image["raw"]) for image in images) > MAX_INLINE_IMAGE_BYTES or inline_size >= 20_000_000:
        raise ValueError("images exceed Gemini inline request budget")
    parts = [types.Part.from_text(text=prompt)]
    parts.extend(types.Part.from_bytes(data=image["raw"], mime_type=image["mimeType"]) for image in images)
    config = types.GenerateContentConfig(max_output_tokens=1024)
    normalized = model.removeprefix("models/")
    if normalized.startswith(("gemini-3-", "gemini-3.")):
        # Gemini 3.x uses thinking_level; deprecated thinking_budget must not be sent.
        config.thinking_config = types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
    elif normalized in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
        # These models count thinking against the same limit as the visible description.
        config.thinking_config = types.ThinkingConfig(thinking_budget=0)
    options = types.HttpOptions(timeout=20_000, retry_options=types.HttpRetryOptions(attempts=1))
    async with genai.Client(api_key=api_key, http_options=options).aio as client:
        response = await asyncio.wait_for(
            client.models.generate_content(model=model, contents=parts, config=config), timeout=20
        )
    if any(candidate.finish_reason == types.FinishReason.MAX_TOKENS for candidate in response.candidates or []):
        raise ModelBudgetExceeded("识图输出未完整结束")
    raw = response.text or ""
    validate_output(raw, VISION_OUTPUT_BYTES)
    description = raw.strip()
    if not description:
        raise ValueError("vision model returned no description")
    return description
