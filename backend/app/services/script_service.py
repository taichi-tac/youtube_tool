"""
台本生成サービスモジュール。
Anthropic Claude APIを使用してストリーミングで台本を生成する。
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from typing import Optional

import anthropic

from app.core.config import settings
from app.utils.prompt_builder import build_script_prompt, build_section_prompts


import re as _re

logger = logging.getLogger(__name__)


def _parse_duration_from_context(additional_context: Optional[str]) -> int:
    """additional_contextから尺（分）を抽出する。見つからなければ15を返す。"""
    if not additional_context:
        return 15
    m = _re.search(r'約(\d+)分', additional_context)
    if m:
        return int(m.group(1))
    return 15


async def generate_script_sections_parallel(
    title: str,
    target_viewer: str = "一般視聴者",
    viewer_problem: Optional[str] = None,
    promise: Optional[str] = None,
    uniqueness: Optional[str] = None,
    additional_context: Optional[str] = None,
    rag_context: Optional[str] = None,
    comment_insights: Optional[str] = None,
    anthropic_api_key: Optional[str] = None,
) -> tuple[str, str, str]:
    """
    hook / body / closing を asyncio.gather で並行生成する。
    各セクションは専用プロンプト + 個別の max_tokens で文字数を厳密に制御する。

    Returns:
        (hook_text, body_text, closing_text)
    """
    duration_min = _parse_duration_from_context(additional_context)
    target_chars = duration_min * 300

    hook_chars = int(target_chars * 0.10)
    body_chars = int(target_chars * 0.80)
    closing_chars = int(target_chars * 0.10)

    # 日本語1文字≈1.5トークン、20%バッファ、上限32000
    def _to_tokens(chars: int, extra: int = 50) -> int:
        return min(int(chars * 1.5 * 1.2) + extra, 32000)

    (hook_sys, hook_usr), (body_sys, body_usr), (closing_sys, closing_usr) = build_section_prompts(
        title=title,
        target_viewer=target_viewer,
        viewer_problem=viewer_problem,
        promise=promise,
        uniqueness=uniqueness,
        additional_context=additional_context,
        rag_context=rag_context,
        comment_insights=comment_insights,
        hook_chars=hook_chars,
        body_chars=body_chars,
        closing_chars=closing_chars,
    )

    from app.core.config import settings as _settings

    async def _run(api_key: Optional[str]) -> tuple[str, str, str]:
        client = anthropic.AsyncAnthropic(api_key=api_key or _settings.ANTHROPIC_API_KEY)

        async def _gen(system: str, user: str, max_tokens: int) -> str:
            response = await client.messages.create(
                model="claude-sonnet-5-5",
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            return response.content[0].text

        async def _extend(system: str, label: str, existing: str, actual: int, target: int) -> str:
            """短すぎるセクションに追記する（1回リトライ）"""
            shortage = target - actual
            user = (
                f"以下は【{label}】の内容です:\n\n{existing}\n\n"
                f"---\n"
                f"上記は約{actual}文字でした。目標は約{target}文字です。\n"
                f"あと約{shortage}文字分、自然な続きを追記してください。\n"
                f"追記部分のテキストのみ出力してください（前置き・説明は不要）。"
            )
            max_tokens = min(int(shortage * 1.5 * 1.3) + 100, 32000)
            response = await client.messages.create(
                model="claude-sonnet-5-5",
                max_tokens=max(max_tokens, 200),
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            return response.content[0].text

        # 第1パス: 3セクション並行生成
        hook_text, body_text, closing_text = await asyncio.gather(
            _gen(hook_sys, hook_usr, _to_tokens(hook_chars, 50)),
            _gen(body_sys, body_usr, _to_tokens(body_chars, 100)),
            _gen(closing_sys, closing_usr, _to_tokens(closing_chars, 50)),
        )

        # 第2パス: 85%未満のセクションを並行追記
        RETRY_THRESHOLD = 0.85
        sections = {
            "hook":    {"text": hook_text,    "sys": hook_sys,    "target": hook_chars,    "label": "冒頭フック"},
            "body":    {"text": body_text,    "sys": body_sys,    "target": body_chars,    "label": "本編"},
            "closing": {"text": closing_text, "sys": closing_sys, "target": closing_chars, "label": "クロージング"},
        }
        retry_keys = [k for k, v in sections.items() if len(v["text"]) < v["target"] * RETRY_THRESHOLD]
        if retry_keys:
            extensions = await asyncio.gather(*[
                _extend(
                    sections[k]["sys"], sections[k]["label"],
                    sections[k]["text"], len(sections[k]["text"]), sections[k]["target"],
                )
                for k in retry_keys
            ])
            for k, ext in zip(retry_keys, extensions):
                sections[k]["text"] = sections[k]["text"] + "\n" + ext

        return sections["hook"]["text"], sections["body"]["text"], sections["closing"]["text"]

    try:
        return await _run(anthropic_api_key)
    except Exception as e:
        # ユーザーキーで失敗した場合はシステムキーにフォールバック
        if anthropic_api_key and anthropic_api_key != _settings.ANTHROPIC_API_KEY:
            logger.warning(f"ユーザーAnthropicキーで失敗、システムキーで再試行（台本生成）: {e}")
            return await _run(None)
        raise


async def generate_script_stream(
    title: str,
    target_viewer: str = "一般視聴者",
    viewer_problem: Optional[str] = None,
    promise: Optional[str] = None,
    uniqueness: Optional[str] = None,
    additional_context: Optional[str] = None,
    rag_context: Optional[str] = None,
    comment_insights: Optional[str] = None,
    anthropic_api_key: Optional[str] = None,
) -> AsyncGenerator[str, None]:
    """
    Claude APIを使用して台本をストリーミング生成する。

    Yields:
        生成されたテキストの各チャンク
    """
    # プロンプトを構築
    system_prompt, user_prompt = build_script_prompt(
        title=title,
        target_viewer=target_viewer,
        viewer_problem=viewer_problem,
        promise=promise,
        uniqueness=uniqueness,
        additional_context=additional_context,
        rag_context=rag_context,
        comment_insights=comment_insights,
    )

    from app.core.config import settings as _settings
    client = anthropic.AsyncAnthropic(api_key=anthropic_api_key or _settings.ANTHROPIC_API_KEY)

    # 尺から max_tokens をハードリミットとして計算
    # 日本語1文字≈1.5トークン、20%バッファ、JSON構造分500、上限32000
    duration_min = _parse_duration_from_context(additional_context)
    target_chars = duration_min * 300
    max_tokens = min(int(target_chars * 1.5 * 1.2) + 500, 32000)

    # ストリーミングで台本生成
    async with client.messages.stream(
        model="claude-sonnet-5-5",
        max_tokens=max_tokens,
        system=system_prompt,
        messages=[
            {"role": "user", "content": user_prompt},
        ],
    ) as stream:
        async for text in stream.text_stream:
            yield text


async def generate_script_full(
    title: str,
    target_viewer: str = "一般視聴者",
    viewer_problem: Optional[str] = None,
    promise: Optional[str] = None,
    uniqueness: Optional[str] = None,
    additional_context: Optional[str] = None,
    rag_context: Optional[str] = None,
) -> str:
    """
    Claude APIを使用して台本を一括生成する（非ストリーミング）。

    Returns:
        生成された台本テキスト全文
    """
    chunks: list[str] = []
    async for chunk in generate_script_stream(
        title=title,
        target_viewer=target_viewer,
        viewer_problem=viewer_problem,
        promise=promise,
        uniqueness=uniqueness,
        additional_context=additional_context,
        rag_context=rag_context,
    ):
        chunks.append(chunk)
    return "".join(chunks)
