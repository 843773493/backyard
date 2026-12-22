-- 只登记包含实际输入计数的 canonical item。按已选 ModelCall 定位，不解析旧正文。
CREATE INDEX IF NOT EXISTS item_catalog_reported_input_index ON item_catalog(
    json_extract(projection_manifest_json,'$.projection_identity.model_call_id'), item_sequence DESC
)
WHERE status='completed'
  AND json_type(projection_manifest_json,'$.extensions."backyard.checkpoint.annotations".value.token_usage.input_tokens')='integer'
  AND json_extract(projection_manifest_json,'$.extensions."backyard.checkpoint.annotations".value.token_usage.input_tokens')>0;
