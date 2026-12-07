"""
一気通貫パイプラインサービス。
伸びてる動画URL → 構造分析 → 企画提案 → 台本生成までを一貫して実行する。
"""

import asyncio
import logging
import re
from typing import Any, Optional

import anthropic
import httpx

from app.core.config import settings
from app.services.rag_service import get_rag_context

logger = logging.getLogger(__name__)

# JSON文字列をテキストとして書かせてパースすると、Claudeがエスケープ漏れや
# 余計なカンマなどで壊れたJSONを返すことがある（"Unterminated string" /
# "Expecting ',' delimiter" 等）。Anthropicのtool-use（forced tool_choice）で
# 構造化出力を強制すると、API側でスキーマ通りの引数が保証されるためこの種の
# パース失敗が起きない。

_PROPOSAL_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "タイトル案"},
        "concept": {"type": "string", "description": "コンセプト"},
        "target": {"type": "string", "description": "具体的な一人のペルソナ（年齢・職業・状況・悩みを含む）"},
        "inner_voice": {"type": "string", "description": "そのペルソナの心の声（本音・不安・葛藤）"},
        "uniqueness": {"type": "string", "description": "差別化ポイント"},
    },
    "required": ["title", "concept", "target", "inner_voice", "uniqueness"],
}

_STRUCTURE_SCHEMA = {
    "type": "object",
    "properties": {
        "common_structure": {
            "type": "object",
            "properties": {
                "intro": {"type": "string"},
                "development": {"type": "string"},
                "conclusion": {"type": "string"},
            },
            "required": ["intro", "development", "conclusion"],
        },
        "success_factors": {"type": "array", "items": {"type": "string"}},
        "market_gaps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["common_structure", "success_factors", "market_gaps"],
}

_PROPOSALS_SCHEMA = {
    "type": "object",
    "properties": {"proposals": {"type": "array", "items": _PROPOSAL_ITEM_SCHEMA}},
    "required": ["proposals"],
}

_PERSONA_SCHEMA = {
    "type": "object",
    "properties": {
        "target": {"type": "string", "description": "具体的な一人のペルソナ"},
        "inner_voice": {"type": "string", "description": "そのペルソナの心の声"},
    },
    "required": ["target", "inner_voice"],
}


def _extract_video_ids(video_urls: list[str]) -> list[str]:
    video_ids = []
    for url in video_urls:
        match = re.search(r'(?:v=|youtu\.be/)([a-zA-Z0-9_-]{11})', url)
        if match:
            video_ids.append(match.group(1))
    return video_ids


async def _call_claude_json(
    prompt: str,
    max_tokens: int,
    anthropic_api_key: Optional[str],
    error_label: str,
    schema: dict,
) -> dict:
    """
    Claudeをtool-use強制呼び出しで実行し、schema通りのdictを返す。
    ユーザーキー失敗時はシステムキーにフォールバックする。
    """
    tool_name = "return_result"

    async def _call(api_key: Optional[str]) -> dict:
        c = anthropic.AsyncAnthropic(api_key=api_key or settings.ANTHROPIC_API_KEY)
        response = await c.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=max_tokens,
            tools=[{"name": tool_name, "description": "分析結果を構造化して返す", "input_schema": schema}],
            tool_choice={"type": "tool", "name": tool_name},
            messages=[{"role": "user", "content": prompt}],
        )
        if response.stop_reason == "max_tokens":
            raise ValueError("AIの応答が長すぎて途中で切れました。動画数を減らすか、もう一度お試しください。")
        for block in response.content:
            if block.type == "tool_use" and block.name == tool_name:
                return block.input
        raise ValueError("AIから構造化された結果が返りませんでした")

    try:
        return await _call(anthropic_api_key)
    except Exception as e:
        if anthropic_api_key and anthropic_api_key != settings.ANTHROPIC_API_KEY:
            logger.warning(f"ユーザーAnthropicキーで失敗、システムキーで再試行（{error_label}）: {e}")
            return await _call(None)
        raise


def _proposal_instructions(count: int, extra_note: str = "") -> str:
    return f"""## 企画提案の作成方法
これらの動画が伸びている要因と、まだ満たされていない視聴者ニーズを踏まえた新しい企画案を{count}つ考えてください。各企画にタイトル案と概要を付ける。
{extra_note}
【重要】各企画の「target」は抽象的な層（「初心者〜中級者」等）ではなく、
具体的な一人のペルソナとして描写してください。
例: 「インスタを始めて3ヶ月、毎日投稿しているのにフォロワー500人で伸び悩んでいる28歳の副業OL。本業は事務職で、夜と休日にカフェ巡り投稿をしている」

また「inner_voice」にはそのペルソナの心の声（本音・不安・葛藤）を入れてください。
例: 「毎日頑張って投稿してるのに全然伸びない…才能ないのかな。周りはどんどんフォロワー増えてるのに、私だけ取り残されてる気がする」"""


async def _generate_proposals_split(
    context: str,
    anthropic_api_key: Optional[str],
    error_label: str,
) -> list[dict]:
    """
    企画提案5件を3件+2件の2グループに分けて並行生成する。

    5件まとめて1回のAI呼び出しで生成すると出力トークン数が多くなり待ち時間が
    長くなるため、2つの短いリクエストを並行実行して体感速度を縮める。
    """
    prompt_a = f"{context}\n\n{_proposal_instructions(3)}"
    prompt_b = f"{context}\n\n{_proposal_instructions(2, '定番の切り口ではなく、意外性のある切り口やニッチな角度から企画を考えてください。')}"
    result_a, result_b = await asyncio.gather(
        _call_claude_json(prompt_a, 5120, anthropic_api_key, f"{error_label}A", _PROPOSALS_SCHEMA),
        _call_claude_json(prompt_b, 3584, anthropic_api_key, f"{error_label}B", _PROPOSALS_SCHEMA),
    )
    return result_a.get("proposals", []) + result_b.get("proposals", [])


async def analyze_video_structure(
    video_urls: list[str],
    anthropic_api_key: Optional[str] = None,
    youtube_api_key: Optional[str] = None,
    rag_context: Optional[str] = None,
    pre_fetched_details: Optional[list[dict]] = None,
) -> dict[str, Any]:
    """
    複数の伸びてる動画のURLから共通構造を分析する。

    1. 各動画のメタデータ取得
    2. 字幕/説明文から台本構造を推定
    3. 共通パターンを抽出

    構造分析（common_structure/success_factors/market_gaps）と企画提案
    （proposals）はAIへの依頼を2つに分け、並行実行して待ち時間を短縮する。
    """
    details = pre_fetched_details
    if details is None:
        video_ids = _extract_video_ids(video_urls)
        if not video_ids:
            return {"error": "有効なYouTube URLが見つかりません"}

        from app.services.youtube_service import get_video_details
        details = await get_video_details(video_ids, api_key=youtube_api_key or None)

    if not details:
        return {"error": "動画情報を取得できませんでした"}

    # 動画情報をプロンプトに変換
    video_summaries = []
    for d in details:
        video_summaries.append(
            f"タイトル: {d.get('title', '')}\n"
            f"チャンネル: {d.get('channel_title', '')}\n"
            f"再生数: {d.get('view_count', 0)}\n"
            f"説明文: {(d.get('description', '') or '')[:500]}"
        )
    video_block = chr(10).join(f'--- 動画{i+1} ---{chr(10)}{s}' for i, s in enumerate(video_summaries))

    knowledge_section = ""
    if rag_context:
        knowledge_section = f"""
## あなた独自のナレッジ・メソッド（必ず企画に反映すること）
{rag_context}

上記はこのチャンネル運営者が蓄積した独自のメソッド・キャラクター設定・実体験です。
一般論ではなく、このナレッジに書かれている独自の言葉・考え方・キャラクター性を企画のコンセプトやペルソナに積極的に取り込んでください。
"""

    structure_prompt = f"""以下の{len(details)}本のYouTube動画を分析してください。

{video_block}

## 分析してほしいこと
1. **共通構造**: これらの動画に共通する構成パターン（冒頭、展開、結末）
2. **成功要因**: なぜこれらの動画が伸びているか（3つ以上）
3. **市場の穴**: これらの動画がカバーしていない、まだ満たされていないニーズ"""

    proposals_context = f"""以下の{len(details)}本のYouTube動画を分析し、新しい企画を提案してください。

{video_block}
{knowledge_section}"""

    try:
        structure_result, proposals = await asyncio.gather(
            _call_claude_json(structure_prompt, 2048, anthropic_api_key, "構造分析", _STRUCTURE_SCHEMA),
            _generate_proposals_split(proposals_context, anthropic_api_key, "企画提案"),
        )
    except Exception as e:
        logger.error(f"動画構造分析エラー: {e}")
        return {"error": str(e)}

    result = {**structure_result, "proposals": proposals}
    result["analyzed_videos"] = [
        {"id": d.get("youtube_video_id"), "title": d.get("title"), "view_count": d.get("view_count")}
        for d in details
    ]
    return result


async def pipeline_to_script(
    video_urls: list[str],
    profile: dict[str, Any],
    db: Any = None,
    project_id: str | None = None,
    anthropic_api_key: Optional[str] = None,
    youtube_api_key: Optional[str] = None,
) -> dict[str, Any]:
    """
    伸びてる動画URL → 構造分析 → 企画提案 → 台本ドラフト生成の一気通貫パイプライン。
    """
    video_ids = _extract_video_ids(video_urls)
    if not video_ids:
        return {"error": "有効なYouTube URLが見つかりません"}

    # Step 1: ナレッジ取得とYouTube動画情報取得は互いに依存しないため並行実行する。
    # db は Supabase SDK モードでは常に None だが、get_rag_context は内部で
    # use_supabase_sdk() を見て分岐するため db=None でも動作する（旧: `if db and project_id` で常に False になり
    # 本番ではナレッジが一切反映されないバグがあった）。
    async def _fetch_rag() -> Optional[str]:
        if not project_id:
            return None
        try:
            query = f"{profile.get('genre', '')} {profile.get('name', '')} {profile.get('target_audience', '')} {profile.get('strengths', '')}".strip()
            return await get_rag_context(project_id=project_id, query=query or "チャンネルのメソッドと強み", db=db)
        except Exception as e:
            logger.warning(f"ナレッジ取得に失敗（続行）: {e}")
            return None

    from app.services.youtube_service import get_video_details

    rag_context, details = await asyncio.gather(
        _fetch_rag(),
        get_video_details(video_ids, api_key=youtube_api_key or None),
    )

    if not details:
        return {"error": "動画情報を取得できませんでした"}

    # Step 2: 動画構造分析（ナレッジを反映した企画提案を含む）
    analysis = await analyze_video_structure(
        video_urls,
        anthropic_api_key=anthropic_api_key,
        youtube_api_key=youtube_api_key,
        rag_context=rag_context,
        pre_fetched_details=details,
    )
    if "error" in analysis:
        return analysis

    # Step 3: 最適な企画を選定して台本の方向性を決定
    proposals = analysis.get("proposals", [])
    best_proposal = proposals[0] if proposals else {"title": "無題", "concept": "", "target": "", "uniqueness": ""}

    return {
        "analysis": analysis,
        "selected_proposal": best_proposal,
        "rag_context_available": rag_context is not None,
        "ready_for_script": True,
        "script_params": {
            "title": best_proposal.get("title", ""),
            "target_viewer": best_proposal.get("target", profile.get("target_audience", "")),
            "viewer_problem": analysis.get("market_gaps", [""])[0] if analysis.get("market_gaps") else "",
            "promise": best_proposal.get("concept", ""),
            "uniqueness": best_proposal.get("uniqueness", profile.get("strengths", "")),
        },
    }


async def regenerate_persona(
    title: str,
    concept: str,
    current_target: str = "",
    current_inner_voice: str = "",
    anthropic_api_key: Optional[str] = None,
) -> dict[str, Any]:
    """企画のペルソナと心の声を再生成する。"""

    prompt = f"""以下のYouTube企画に対して、新しいペルソナ（ターゲット人物像）と心の声を生成してください。

## 企画情報
- タイトル: {title}
- コンセプト: {concept}

## 現在のペルソナ（これとは別の人物を生成すること）
- ペルソナ: {current_target or 'なし'}
- 心の声: {current_inner_voice or 'なし'}

## 要件
1. 「target」は具体的な一人の人物として描写する（年齢・職業・状況・悩みを含む）
2. 「inner_voice」はそのペルソナの本音・不安・葛藤をリアルに描写する（話し言葉で）
3. 現在のペルソナとは異なる切り口・人物像にする"""

    try:
        return await _call_claude_json(prompt, 1024, anthropic_api_key, "ペルソナ再生成", _PERSONA_SCHEMA)
    except Exception as e:
        logger.error(f"ペルソナ再生成エラー: {e}")
        return {"error": str(e)}


async def _get_past_feedback(project_id: str) -> str:
    """過去の企画フィードバックナレッジを取得する。"""
    try:
        from app.core.database import get_supabase, use_supabase_sdk
        if use_supabase_sdk():
            sb = get_supabase()
            result = sb.table("knowledge_chunks").select("content").eq(
                "project_id", project_id
            ).eq(
                "source_type", "proposal_feedback"
            ).order("created_at", desc=True).limit(10).execute()
            if result.data:
                feedbacks = [r["content"] for r in result.data]
                return "\n---\n".join(feedbacks)
    except Exception:
        pass
    return ""


async def regenerate_proposals(
    video_urls: list[str],
    feedback: str,
    current_proposals: list[dict[str, Any]] | None = None,
    project_id: str | None = None,
    anthropic_api_key: Optional[str] = None,
    youtube_api_key: Optional[str] = None,
    db: Any = None,
) -> dict[str, Any]:
    """フィードバックを反映して企画を出し直す。"""

    # 動画情報の再取得・過去フィードバック・ナレッジ検索は互いに依存しないため並行実行する。
    # YouTube API が失敗しても前回企画のテキストで代替して続行する
    # （旧実装は例外未処理でここが落ちると企画再生成全体が500エラーになっていた）
    video_ids = _extract_video_ids(video_urls)

    async def _fetch_video_text() -> str:
        if not video_ids:
            return ""
        from app.services.youtube_service import get_video_details
        try:
            details = await get_video_details(video_ids, api_key=youtube_api_key)
            return "".join(
                f"- {d.get('title', '')}（再生数: {d.get('view_count', 0):,}）\n" for d in details
            )
        except Exception as e:
            logger.warning(f"動画情報の再取得に失敗（前回企画の情報で続行）: {e}")
            return ""

    async def _fetch_past_feedback() -> str:
        if not project_id:
            return ""
        return await _get_past_feedback(project_id)

    # ナレッジ（独自メソッド）取得：フィードバック文自体を検索クエリにする。
    # フィードバックには「惹き寄せの法則」等の固有名詞が含まれることが多く、そのまま埋め込み検索のクエリとして機能する。
    async def _fetch_rag() -> Optional[str]:
        if not project_id:
            return None
        try:
            return await get_rag_context(project_id=project_id, query=feedback, db=db)
        except Exception as e:
            logger.warning(f"ナレッジ取得に失敗（続行）: {e}")
            return None

    video_text, past_feedback, rag_context = await asyncio.gather(
        _fetch_video_text(), _fetch_past_feedback(), _fetch_rag()
    )

    # 現在の企画をテキスト化
    current_text = ""
    if current_proposals:
        for i, p in enumerate(current_proposals, 1):
            current_text += (
                f"\n企画{i}: {p.get('title', '')}\n"
                f"  コンセプト: {p.get('concept', '')}\n"
                f"  ペルソナ: {p.get('target', '')}\n"
                f"  心の声: {p.get('inner_voice', '')}\n"
                f"  差別化: {p.get('uniqueness', '')}\n"
            )

    past_section = ""
    if past_feedback:
        past_section = f"""
## 過去のフィードバック履歴（学習済み：同じミスを繰り返さないこと）
{past_feedback}
"""

    knowledge_section = ""
    if rag_context:
        knowledge_section = f"""
## あなた独自のナレッジ・メソッド（必ず企画に反映すること）
{rag_context}

上記はこのチャンネル運営者が蓄積した独自のメソッド・キャラクター設定・実体験です。
一般論ではなく、このナレッジに書かれている独自の言葉・考え方・キャラクター性を企画のコンセプトやペルソナに積極的に取り込んでください。
"""

    proposals_context = f"""以下のYouTube動画分析に基づいて、企画を出し直してください。

## 分析した動画
{video_text or "（前回分析時の企画情報を参照）"}

## 前回の企画（改善が必要）
{current_text}

## ユーザーからのフィードバック（最重要：これを必ず反映すること）
{feedback}
{knowledge_section}{past_section}
## 要件
- 今回のフィードバックと過去のフィードバック履歴の指摘を全て反映する
- 前回と同じ企画を出さない"""

    try:
        proposals = await _generate_proposals_split(proposals_context, anthropic_api_key, "企画再生成")
    except Exception as e:
        logger.error(f"企画再生成エラー: {e}")
        return {"error": str(e)}

    return {"proposals": proposals}
