UPDATE context_plans SET creation_json = '' WHERE creation_json = draft_json;
DROP TABLE context_plan_refs;
