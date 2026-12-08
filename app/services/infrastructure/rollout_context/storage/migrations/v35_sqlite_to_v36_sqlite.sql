ALTER TABLE executions ADD COLUMN model_plan_binding_json TEXT
    CHECK(model_plan_binding_json IS NULL OR json_valid(model_plan_binding_json));
