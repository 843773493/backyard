-- 模型实际派发时冻结标记的 selection 序号和输入锚点。
ALTER TABLE model_calls ADD COLUMN context_notice_projection TEXT
    CHECK(context_notice_projection IS NULL OR json_valid(context_notice_projection));
CREATE INDEX model_calls_context_notices ON model_calls(execution_id)
    WHERE context_notice_projection IS NOT NULL;
