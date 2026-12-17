-- 多次执行共享同一份冻结模型方案。继续执行沿原执行引用，不复制方案正文。
CREATE TABLE execution_model_plan_versions (
    plan_sequence INTEGER PRIMARY KEY,
    binding_json TEXT NOT NULL UNIQUE CHECK(json_valid(binding_json))
);
ALTER TABLE executions ADD COLUMN model_plan_sequence INTEGER REFERENCES execution_model_plan_versions(plan_sequence);
INSERT INTO execution_model_plan_versions(binding_json)
SELECT DISTINCT model_plan_binding_json FROM executions WHERE model_plan_binding_json IS NOT NULL;
UPDATE executions AS execution SET model_plan_sequence=plan.plan_sequence
FROM execution_model_plan_versions plan WHERE plan.binding_json=execution.model_plan_binding_json;
ALTER TABLE executions DROP COLUMN model_plan_binding_json;
CREATE INDEX executions_model_plan ON executions(model_plan_sequence) WHERE model_plan_sequence IS NOT NULL;
