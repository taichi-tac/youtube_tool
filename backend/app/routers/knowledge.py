"""
ナレッジルーター。
RAG用ドキュメントのアップロード・検索を提供する。
"""

import asyncio
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db, use_supabase_sdk
from app.core.security import get_current_user
from app.schemas.schemas import (
    KnowledgeChunkResponse,
    KnowledgeSearchRequest,
)
from app.services.rag_service import ingest_document, search_similar

router = APIRouter(prefix="/knowledge", tags=["ナレッジ"])


@router.post("/{project_id}/upload")
async def upload_document(
    project_id: uuid.UUID,
    file: UploadFile,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EventSourceResponse:
    """
    Markdownドキュメントをアップロードしてベクトル化する（SSE配信）。
    対応形式: .md, .txt

    embedding生成・DB保存はチャンク数が多いと数十秒かかるため、
    /pipeline/full と同様に SSE で ping を流しつつ結果を返す
    （Render/Cloudflare のアイドルタイムアウトで接続が切れ「Failed to fetch」に
    なるのを防ぐ）。
    """
    if file.filename is None:
        raise HTTPException(status_code=400, detail="ファイル名が必要です")

    # ファイル形式チェック
    allowed_extensions = {".md", ".txt", ".markdown"}
    ext = "." + file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"対応していないファイル形式です。対応形式: {', '.join(allowed_extensions)}",
        )

    # ファイル内容を読み取り（SSEストリーム開始前に読み切る）
    content_bytes = await file.read()
    content = content_bytes.decode("utf-8")

    if not content.strip():
        raise HTTPException(status_code=400, detail="ファイルが空です")

    filename = file.filename

    async def _run() -> dict[str, Any]:
        chunk_count = await ingest_document(
            project_id=project_id,
            filename=filename,
            content=content,
            db=db,
        )
        return {
            "filename": filename,
            "chunk_count": chunk_count,
            "message": f"{chunk_count}個のチャンクに分割して保存しました",
        }

    async def event_generator():
        yield {"event": "start", "data": json.dumps({"pct": 5}, ensure_ascii=False)}

        task = asyncio.create_task(_run())
        _progress_steps = [15, 30, 45, 60, 75, 85, 92, 96]
        _step_idx = 0
        while not task.done():
            done_set, _pending = await asyncio.wait({task}, timeout=8.0)
            if not done_set:
                pct = _progress_steps[min(_step_idx, len(_progress_steps) - 1)]
                _step_idx += 1
                yield {
                    "event": "progress",
                    "data": json.dumps({"pct": pct}, ensure_ascii=False),
                }

        exc = task.exception()
        if exc is not None:
            yield {
                "event": "error",
                "data": json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False),
            }
            return

        try:
            payload = json.dumps(task.result(), ensure_ascii=False, default=str)
        except Exception as e:
            yield {
                "event": "error",
                "data": json.dumps({"error": f"結果のシリアライズに失敗: {e}"}, ensure_ascii=False),
            }
            return

        yield {"event": "done", "data": payload}

    return EventSourceResponse(event_generator(), ping=15)


@router.post("/{project_id}/search", response_model=list[KnowledgeChunkResponse])
async def search_knowledge(
    project_id: uuid.UUID,
    body: KnowledgeSearchRequest,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """ナレッジベースをベクトル検索する"""
    results = await search_similar(
        project_id=project_id,
        query=body.query,
        top_k=body.top_k,
        db=db,
    )
    return results


# === 独自理論/ナレッジ追加 ===

class KnowledgeAddRequest(BaseModel):
    title: str
    content: str
    source_type: str = "user_upload"  # user_upload / wa_theory / market_analysis


@router.post("/{project_id}/add-theory")
async def add_custom_knowledge(
    project_id: uuid.UUID,
    body: KnowledgeAddRequest,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession | None = Depends(get_db),
) -> dict[str, Any]:
    """
    ユーザーの独自理論・ナレッジをRAGに追加する。
    テキスト入力 → チャンク化 → ベクトル化 → DB保存。
    """
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="内容を入力してください")

    chunk_count = await ingest_document(
        project_id=project_id,
        filename=f"theory_{body.title}.md",
        content=f"# {body.title}\n\n{body.content}",
        source_type=body.source_type,
        db=db,
    )

    return {
        "message": f"ナレッジを追加しました（{chunk_count}チャンク）",
        "title": body.title,
        "chunk_count": chunk_count,
    }
