-- 只记录已交接操作的原登记和结果。预览、差异与候选正文不存入状态库。
CREATE TABLE user_data_writes (
    actor TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    input_revision TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('memory','skills','instructions')),
    target_gateway_id TEXT NOT NULL,
    connection_id TEXT,
    registration_id TEXT,
    result_json TEXT,
    PRIMARY KEY(actor,operation_id),
    CHECK((connection_id IS NULL)=(registration_id IS NULL))
) WITHOUT ROWID;
