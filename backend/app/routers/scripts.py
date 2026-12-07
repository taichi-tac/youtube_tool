"""
台本ルーター。
台本のCRUD操作およびSSEストリーミング生成を提供する。
"""

import asyncio
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.core.database import async_session_factory, get_db, get_supabase, use_supabase_sdk
from app.core.security import get_current_user
from app.models.models import Script
from app.schemas.schemas import ScriptCreate, ScriptGenerateRequest, ScriptResponse, ScriptUpdate
from app.services.rag_service import get_rag_context
from app.services.script_service import generate_script_sections_parallel

router = APIRouter(prefix="/scripts", tags=["台本"])


@router.get("/{project_id}", response_model=list[ScriptResponse])
async def list_scripts(
    project_id: uuid.UUID,
    skip: int = 0,
    limit: int = 20,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """プロジェクトの台本一覧を取得する"""
    if use_supabase_sdk():
        sb = get_supabase()
        result = sb.table("scripts").select("*").eq(
            "project_id", str(project_id)
        ).order(
            "created_at", desc=True
        ).range(skip, skip + limit - 1).execute()
        return result.data

    stmt = (
        select(Script)
        .where(Script.project_id == project_id)
        .offset(skip)
        .limit(limit)
        .order_by(Script.created_at.desc())
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.post("/{project_id}", response_model=ScriptResponse, status_code=status.HTTP_201_CREATED)
async def create_script(
    project_id: uuid.UUID,
    body: ScriptCreate,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """台本レコードを手動作成する"""
    if use_supabase_sdk():
        sb = get_supabase()
        data = {
            "project_id": str(project_id),
            "keyword_id": str(body.keyword_id) if body.keyword_id else None,
            "title": body.title,
            "status": "draft",
            "target_viewer": body.target_viewer,
            "viewer_problem": body.viewer_problem,
            "promise": body.promise,
            "uniqueness": body.uniqueness,
        }
        result = sb.table("scripts").insert(data).execute()
        return result.data[0]

    script = Script(
        project_id=project_id,
        keyword_id=body.keyword_id,
        title=body.title,
        status="draft",
        target_viewer=body.target_viewer,
        viewer_problem=body.viewer_problem,
        promise=body.promise,
        uniqueness=body.uniqueness,
    )
    db.add(script)
    await db.flush()
    await db.refresh(script)
    return script


@router.post("/{project_id}/generate")
async def generate_script_sse(
    project_id: uuid.UUID,
    body: ScriptGenerateRequest,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EventSourceResponse:
    """
    Claude APIで台本をSSEストリーミング生成する。
    クライアントはServer-Sent Eventsとして受信する。
    """
    # プロジェクトのAPIキーを取得
    from app.core.api_keys import fetch_project_keys, get_anthropic_key
    project_keys = fetch_project_keys(project_id)
    user_anthropic_key = get_anthropic_key(project_keys)

    # モデルナレッジ取得（オプション）
    model_context = None
    if body.model_id and use_supabase_sdk():
        from app.routers.models import get_model_context
        sb_m = get_supabase()
        model_result = sb_m.table("knowledge_models").select("*").eq("id", str(body.model_id)).execute()
        if model_result.data:
            model_context = get_model_context(model_result.data[0])

    # RAGコンテキスト取得（オプション）
    rag_context = None
    if body.use_rag:
        rag_context = await get_rag_context(
            project_id=project_id,
            query=f"{body.title} {body.viewer_problem or ''}",
            db=db,
        )

    if use_supabase_sdk():
        sb = get_supabase()
        # 台本レコードを事前作成
        script_data = {
            "project_id": str(project_id),
            "keyword_id": str(body.keyword_id) if body.keyword_id else None,
            "title": body.title,
            "status": "generating",
            "target_viewer": body.target_viewer,
            "viewer_problem": body.viewer_problem,
            "promise": body.promise,
            "uniqueness": body.uniqueness,
            "generation_model": "claude-sonnet-5-5",
        }
        insert_result = sb.table("scripts").insert(script_data).execute()
        script_id = insert_result.data[0]["id"]

        # 生成+保存を独立タスクとして定義（SSE接続が切れても必ず完了する）
        async def _gen_and_save() -> tuple[str, str, str]:
            try:
                hook, body_txt, closing = await generate_script_sections_parallel(
                    title=body.title,
                    target_viewer=body.target_viewer,
                    viewer_problem=body.viewer_problem,
                    promise=body.promise,
                    uniqueness=body.uniqueness,
                    additional_context=(body.additional_context or "") + ("\n\n" + model_context if model_context else ""),
                    rag_context=rag_context,
                    anthropic_api_key=user_anthropic_key,
                )
                wc = len(hook) + len(body_txt) + len(closing)
                get_supabase().table("scripts").update({
                    "hook": hook,
                    "body": body_txt,
                    "closing": closing,
                    "word_count": wc,
                    "status": "completed",
                }).eq("id", str(script_id)).execute()
                return hook, body_txt, closing
            except Exception:
                try:
                    get_supabase().table("scripts").update({"status": "error"}).eq(
                        "id", str(script_id)
                    ).execute()
                except Exception:
                    pass
                raise

        async def event_generator_supabase():
            """SSEイベント（Supabase SDK版）"""
            yield {
                "event": "start",
                "data": json.dumps({"script_id": str(script_id)}, ensure_ascii=False),
            }

            # create_task で起動 → クライアント切断でもタスクは継続しDB保存まで完了する
            task = asyncio.create_task(_gen_and_save())

            # 進捗ステップ: 10秒ごとに段階的に上げる (5→20→40→60→75→85→92→95...)
            _progress_steps = [20, 40, 60, 75, 85, 92, 95]
            _step_idx = 0
            # wait_for + shield はタスクが例外で終了すると即座にその例外を
            # 再送出してしまい、下のtask.exception()チェック/errorイベント送出まで
            # 届かずにストリームが無言で終了する（クライアント側はdone/errorどちらも
            # 受け取れず「完了扱い」にフォールバックし、空の台本ページに遷移してしまう
            # バグの原因だった）。asyncio.wait は例外を再送出しないため、
            # 必ず下のexception/resultチェックまで到達させられる。
            try:
                while not task.done():
                    done_set, _pending = await asyncio.wait({task}, timeout=10.0)
                    if not done_set:
                        pct = _progress_steps[min(_step_idx, len(_progress_steps) - 1)]
                        _step_idx += 1
                        yield {
                            "event": "progress",
                            "data": json.dumps({"pct": pct}, ensure_ascii=False),
                        }
            except asyncio.CancelledError:
                # クライアント切断: タスクは継続、SSE側は終了
                raise

            exc = task.exception()
            if exc:
                yield {
                    "event": "error",
                    "data": json.dumps({"error": str(exc)}, ensure_ascii=False),
                }
                return

            hook_text, body_content, closing_text = task.result()
            total_word_count = len(hook_text) + len(body_content) + len(closing_text)

            combined = f"===HOOK===\n{hook_text}\n===BODY===\n{body_content}\n===CLOSING===\n{closing_text}"
            yield {
                "event": "chunk",
                "data": json.dumps({"text": combined}, ensure_ascii=False),
            }
            yield {
                "event": "done",
                "data": json.dumps({
                    "script_id": str(script_id),
                    "word_count": total_word_count,
                    "hook_length": len(hook_text),
                    "body_length": len(body_content),
                    "closing_length": len(closing_text),
                }, ensure_ascii=False),
            }

        return EventSourceResponse(event_generator_supabase(), ping=15)

    # SQLAlchemy path
    script = Script(
        project_id=project_id,
        keyword_id=body.keyword_id,
        title=body.title,
        status="generating",
        target_viewer=body.target_viewer,
        viewer_problem=body.viewer_problem,
        promise=body.promise,
        uniqueness=body.uniqueness,
        generation_model="claude-sonnet-5-5",
    )
    db.add(script)
    await db.flush()
    await db.refresh(script)
    script_id = script.id

    async def event_generator():
        """SSEイベントを生成するジェネレータ"""
        yield {
            "event": "start",
            "data": json.dumps({"script_id": str(script_id)}, ensure_ascii=False),
        }

        try:
            hook_text, body_content, closing_text = await generate_script_sections_parallel(
                title=body.title,
                target_viewer=body.target_viewer,
                viewer_problem=body.viewer_problem,
                promise=body.promise,
                uniqueness=body.uniqueness,
                additional_context=body.additional_context,
                rag_context=rag_context,
                anthropic_api_key=user_anthropic_key,
            )

            combined = f"===HOOK===\n{hook_text}\n===BODY===\n{body_content}\n===CLOSING===\n{closing_text}"
            yield {
                "event": "chunk",
                "data": json.dumps({"text": combined}, ensure_ascii=False),
            }

            total_word_count = len(hook_text or "") + len(body_content or "") + len(closing_text or "")

            db_save_ok = False
            async with async_session_factory() as save_session:
                try:
                    stmt = select(Script).where(Script.id == script_id)
                    result = await save_session.execute(stmt)
                    db_script = result.scalar_one_or_none()
                    if db_script:
                        db_script.hook = hook_text
                        db_script.body = body_content
                        db_script.closing = closing_text
                        db_script.word_count = total_word_count
                        db_script.status = "completed"
                        await save_session.commit()
                        db_save_ok = True
                except Exception as db_err:
                    await save_session.rollback()
                    yield {
                        "event": "error",
                        "data": json.dumps(
                            {"error": f"DB保存エラー: {db_err}"},
                            ensure_ascii=False,
                        ),
                    }

            if not db_save_ok:
                return

            yield {
                "event": "done",
                "data": json.dumps({
                    "script_id": str(script_id),
                    "word_count": total_word_count,
                    "hook_length": len(hook_text or ""),
                    "body_length": len(body_content or ""),
                    "closing_length": len(closing_text or ""),
                }, ensure_ascii=False),
            }

        except Exception as e:
            async with async_session_factory() as err_session:
                try:
                    stmt = select(Script).where(Script.id == script_id)
                    result = await err_session.execute(stmt)
                    db_script = result.scalar_one_or_none()
                    if db_script:
                        db_script.status = "error"
                        await err_session.commit()
                except Exception:
                    await err_session.rollback()

            yield {
                "event": "error",
                "data": json.dumps({"error": str(e)}, ensure_ascii=False),
            }

    return EventSourceResponse(event_generator(), ping=15)


def _parse_script_json(full_body_text: str):
    """生成テキストをJSON解析してhook/body/closingに分割する"""
    hook_text = None
    body_content = None
    closing_text = None

    try:
        json_start = full_body_text.find("{")
        json_end = full_body_text.rfind("}") + 1
        if json_start >= 0 and json_end > json_start:
            json_str = full_body_text[json_start:json_end]
            parsed = json.loads(json_str)
            hook_text = parsed.get("hook", "")
            body_content = parsed.get("body", "")
            closing_text = parsed.get("closing", "")
        else:
            body_content = full_body_text
    except (json.JSONDecodeError, ValueError):
        # JSONが途中で切れた場合: 正規表現で各フィールドを部分的に救出
        import re
        hook_m = re.search(r'"hook"\s*:\s*"(.*?)(?:"\s*,\s*"body"|$)', full_body_text, re.DOTALL)
        body_m = re.search(r'"body"\s*:\s*"(.*?)(?:"\s*,\s*"closing"|$)', full_body_text, re.DOTALL)
        closing_m = re.search(r'"closing"\s*:\s*"(.*?)(?:"\s*}|$)', full_body_text, re.DOTALL)

        if hook_m or body_m or closing_m:
            hook_text = hook_m.group(1).replace("\\n", "\n") if hook_m else ""
            body_content = body_m.group(1).replace("\\n", "\n") if body_m else ""
            closing_text = closing_m.group(1).replace("\\n", "\n") if closing_m else ""
        else:
            # 完全にパース不能な場合は全文をbodyに
            body_content = full_body_text

    return hook_text, body_content, closing_text


@router.get("/{project_id}/{script_id}", response_model=ScriptResponse)
async def get_script(
    project_id: uuid.UUID,
    script_id: uuid.UUID,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """台本の詳細を取得する"""
    if use_supabase_sdk():
        sb = get_supabase()
        result = sb.table("scripts").select("*").eq(
            "id", str(script_id)
        ).eq(
            "project_id", str(project_id)
        ).execute()
        if not result.data:
            raise HTTPException(status_code=404, detail="台本が見つかりません")
        return result.data[0]

    stmt = select(Script).where(
        Script.id == script_id,
        Script.project_id == project_id,
    )
    result = await db.execute(stmt)
    script = result.scalar_one_or_none()
    if script is None:
        raise HTTPException(status_code=404, detail="台本が見つかりません")
    return script


@router.patch("/{project_id}/{script_id}", response_model=ScriptResponse)
async def update_script(
    project_id: uuid.UUID,
    script_id: uuid.UUID,
    body: ScriptUpdate,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """台本を更新する"""
    if use_supabase_sdk():
        sb = get_supabase()
        existing = sb.table("scripts").select("*").eq(
            "id", str(script_id)
        ).eq(
            "project_id", str(project_id)
        ).execute()
        if not existing.data:
            raise HTTPException(status_code=404, detail="台本が見つかりません")

        update_data = body.model_dump(exclude_unset=True)

        # body フィールドが更新された場合は文字数を自動計算
        if "body" in update_data and update_data["body"] and "word_count" not in update_data:
            update_data["word_count"] = len(update_data["body"])

        if not update_data:
            return existing.data[0]

        result = sb.table("scripts").update(update_data).eq(
            "id", str(script_id)
        ).eq(
            "project_id", str(project_id)
        ).execute()
        return result.data[0]

    stmt = select(Script).where(
        Script.id == script_id,
        Script.project_id == project_id,
    )
    result = await db.execute(stmt)
    script = result.scalar_one_or_none()
    if script is None:
        raise HTTPException(status_code=404, detail="台本が見つかりません")

    update_data = body.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(script, key, value)

    if script.body and "word_count" not in update_data:
        script.word_count = len(script.body)

    await db.flush()
    await db.refresh(script)
    return script


@router.delete("/{project_id}/{script_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_script(
    project_id: uuid.UUID,
    script_id: uuid.UUID,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """台本を削除する"""
    if use_supabase_sdk():
        sb = get_supabase()
        existing = sb.table("scripts").select("id").eq(
            "id", str(script_id)
        ).eq(
            "project_id", str(project_id)
        ).execute()
        if not existing.data:
            raise HTTPException(status_code=404, detail="台本が見つかりません")

        sb.table("scripts").delete().eq("id", str(script_id)).execute()
        return

    stmt = select(Script).where(
        Script.id == script_id,
        Script.project_id == project_id,
    )
    result = await db.execute(stmt)
    script = result.scalar_one_or_none()
    if script is None:
        raise HTTPException(status_code=404, detail="台本が見つかりません")

    await db.delete(script)
    await db.flush()
