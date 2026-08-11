"""
一気通貫パイプラインサービス。
伸びてる動画URL → 構造分析 → 企画提案 → 台本生成までを一貫して実行する。
"""

import asyncio
import json
import logging
import re
from typing import Any, Optional

import anthropic
import httpx

from app.core.config import settings
from app.services.rag_service import get_rag_context

logger = logging.getLogger(__name__)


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
) -> dict:
    """Claudeを呼び出しJSONとしてパースする。ユーザーキー失敗時はシステムキーにフォールバックする。"""

    async def _call(api_key: Optional[str]) -> dict:
        c = anthropic.AsyncAnthropic(api_key=api_key or settings.ANTHROPIC_API_KEY)
        response = await c.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text
        if "```json" in text:
            text = text.split("```json")[1].split("```")[0]
        elif "```" in text:
            text = text.split("```")[1].split("```")[0]
        try:
            return json.loads(text.strip())
        except json.JSONDecodeError as e:
            if response.stop_reason == "max_tokens":
                raise ValueError("AIの応答が長すぎて途中で切れました。動画数を減らすか、もう一度お試しください。") from e
            raise

    try:
        return await _call(anthropic_api_key)
    except Exception as e:
        if anthropic_api_key and anthropic_api_key != settings.ANTHROPIC_API_KEY:
            logger.warning(f"ユーザーAnthropicキーで失敗、システムキーで再試行（{error_label}）: {e}")
            return await _call(None)
        raise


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
3. **市場の穴**: これらの動画がカバーしていない、まだ満たされていないニーズ

JSON形式で返してください:
{{
  "common_structure": {{"intro": "...", "development": "...", "conclusion": "..."}},
  "success_factors": ["要因1", "要因2", "要因3"],
  "market_gaps": ["穴1", "穴2", "穴3"]
}}"""

    proposals_prompt = f"""以下の{len(details)}本のYouTube動画を分析し、新しい企画を提案してください。

{video_block}
{knowledge_section}
## 企画提案の作成方法
これらの動画が伸びている要因と、まだ満たされていない視聴者ニーズを踏まえた新しい企画案を5つ考えてください。各企画にタイトル案と概要を付ける。

【重要】各企画の「target」は抽象的な層（「初心者〜中級者」等）ではなく、
具体的な一人のペルソナとして描写してください。
例: 「インスタを始めて3ヶ月、毎日投稿しているのにフォロワー500人で伸び悩んでいる28歳の副業OL。本業は事務職で、夜と休日にカフェ巡り投稿をしている」

また「inner_voice」にはそのペルソナの心の声（本音・不安・葛藤）を入れてください。
例: 「毎日頑張って投稿してるのに全然伸びない…才能ないのかな。周りはどんどんフォロワー増えてるのに、私だけ取り残されてる気がする」

JSON形式で返してください:
{{
  "proposals": [
    {{"title": "タイトル案", "concept": "コンセプト", "target": "具体的な一人のペルソナ（年齢・職業・状況・悩みを含む）", "inner_voice": "そのペルソナの心の声（本音・不安・葛藤）", "uniqueness": "差別化ポイント"}}
  ]
}}"""

    try:
        structure_result, proposals_result = await asyncio.gather(
            _call_claude_json(structure_prompt, 2048, anthropic_api_key, "構造分析"),
            _call_claude_json(proposals_prompt, 8192, anthropic_api_key, "企画提案"),
        )
    except Exception as e:
        logger.error(f"動画構造分析エラー: {e}")
        return {"error": str(e)}

    result = {**structure_result, "proposals": proposals_result.get("proposals", [])}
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
3. 現在のペルソナとは異なる切り口・人物像にする

JSON形式で返してください:
{{
  "target": "具体的な一人のペルソナ",
  "inner_voice": "そのペルソナの心の声"
}}
JSONのみ返してください。"""

    async def _call_claude(api_key: Optional[str]) -> dict:
        c = anthropic.AsyncAnthropic(api_key=api_key or settings.ANTHROPIC_API_KEY)
        response = await c.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text
        if "```json" in text:
            text = text.split("```json")[1].split("```")[0]
        elif "```" in text:
            text = text.split("```")[1].split("```")[0]
        return json.loads(text.strip())

    try:
        return await _call_claude(anthropic_api_key)
    except Exception as e:
        if anthropic_api_key and anthropic_api_key != settings.ANTHROPIC_API_KEY:
            logger.warning(f"ユーザーAnthropicキーで失敗、システムキーで再試行: {e}")
            try:
                return await _call_claude(None)
            except Exception as e2:
                logger.error(f"ペルソナ再生成エラー: {e2}")
                return {"error": str(e2)}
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

    # 動画情報を再取得。YouTube API が失敗しても前回企画のテキストで代替して続行する
    # （旧実装は例外未処理でここが落ちると企画再生成全体が500エラーになっていた）
    video_ids = []
    for url in video_urls:
        match = re.search(r'(?:v=|youtu\.be/)([a-zA-Z0-9_-]{11})', url)
        if match:
            video_ids.append(match.group(1))

    video_text = ""
    if video_ids:
        from app.services.youtube_service import get_video_details
        try:
            details = await get_video_details(video_ids, api_key=youtube_api_key)
            for d in details:
                video_text += f"- {d.get('title', '')}（再生数: {d.get('view_count', 0):,}）\n"
        except Exception as e:
            logger.warning(f"動画情報の再取得に失敗（前回企画の情報で続行）: {e}")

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

    # 過去のフィードバックナレッジを取得
    past_feedback = ""
    if project_id:
        past_feedback = await _get_past_feedback(project_id)

    past_section = ""
    if past_feedback:
        past_section = f"""
## 過去のフィードバック履歴（学習済み：同じミスを繰り返さないこと）
{past_feedback}
"""

    # ナレッジ（独自メソッド）取得：フィードバック文自体を検索クエリにする。
    # フィードバックには「惹き寄せの法則」等の固有名詞が含まれることが多く、そのまま埋め込み検索のクエリとして機能する。
    rag_context = None
    if project_id:
        try:
            rag_context = await get_rag_context(project_id=project_id, query=feedback, db=db)
        except Exception as e:
            logger.warning(f"ナレッジ取得に失敗（続行）: {e}")

    knowledge_section = ""
    if rag_context:
        knowledge_section = f"""
## あなた独自のナレッジ・メソッド（必ず企画に反映すること）
{rag_context}

上記はこのチャンネル運営者が蓄積した独自のメソッド・キャラクター設定・実体験です。
一般論ではなく、このナレッジに書かれている独自の言葉・考え方・キャラクター性を企画のコンセプトやペルソナに積極的に取り込んでください。
"""

    prompt = f"""以下のYouTube動画分析に基づいて、企画を出し直してください。

## 分析した動画
{video_text or "（前回分析時の企画情報を参照）"}

## 前回の企画（改善が必要）
{current_text}

## ユーザーからのフィードバック（最重要：これを必ず反映すること）
{feedback}
{knowledge_section}{past_section}
## 要件
- 今回のフィードバックと過去のフィードバック履歴の指摘を全て反映した新しい企画を5つ生成する
- 各企画の「target」は具体的な一人のペルソナ（年齢・職業・状況・悩み）で描写する
- 「inner_voice」にはそのペルソナの心の声（本音・不安・葛藤）を入れる
- 前回と同じ企画を出さない

JSON形式で返してください:
{{
  "proposals": [
    {{"title": "タイトル案", "concept": "コンセプト", "target": "具体的な一人のペルソナ", "inner_voice": "心の声", "uniqueness": "差別化ポイント"}}
  ]
}}
JSONのみ返してください。"""

    async def _call_claude(api_key: Optional[str]) -> dict:
        c = anthropic.AsyncAnthropic(api_key=api_key or settings.ANTHROPIC_API_KEY)
        response = await c.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=8192,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text
        if "```json" in text:
            text = text.split("```json")[1].split("```")[0]
        elif "```" in text:
            text = text.split("```")[1].split("```")[0]
        try:
            return json.loads(text.strip())
        except json.JSONDecodeError as e:
            if response.stop_reason == "max_tokens":
                raise ValueError("AIの応答が長すぎて途中で切れました。もう一度お試しください。") from e
            raise

    try:
        return await _call_claude(anthropic_api_key)
    except Exception as e:
        # ユーザーキーで失敗した場合はシステムキーにフォールバック
        if anthropic_api_key and anthropic_api_key != settings.ANTHROPIC_API_KEY:
            logger.warning(f"ユーザーAnthropicキーで失敗、システムキーで再試行: {e}")
            try:
                return await _call_claude(None)
            except Exception as e2:
                logger.error(f"企画再生成エラー: {e2}")
                return {"error": str(e2)}
        logger.error(f"企画再生成エラー: {e}")
        return {"error": str(e)}
