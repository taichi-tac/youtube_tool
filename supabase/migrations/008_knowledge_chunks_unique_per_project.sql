-- knowledge_chunks の一意制約をプロジェクト単位に変更する。
-- 旧: UNIQUE (source_file, chunk_index)
--   → 別プロジェクトが同じファイル名（例: theory_<タイトル>.md）で追加すると
--     重複キーエラーになっていた。
-- 新: UNIQUE NULLS NOT DISTINCT (project_id, source_file, chunk_index)
--   → project_id が NULL の共通ナレッジ同士の重複も引き続き防ぐ（PostgreSQL 15+）。

BEGIN;

ALTER TABLE knowledge_chunks
    ADD CONSTRAINT knowledge_chunks_project_source_chunk_key
    UNIQUE NULLS NOT DISTINCT (project_id, source_file, chunk_index);

ALTER TABLE knowledge_chunks
    DROP CONSTRAINT IF EXISTS knowledge_chunks_source_file_chunk_index_key;

COMMIT;
