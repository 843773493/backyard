-- 同一来源版本可由多个等值发布复用；按原事实顺序定位第一条正文。
CREATE INDEX IF NOT EXISTS item_catalog_runtime_state_locator
    ON item_catalog(source_revision,json_extract(producer_ref_json,'$.producer_id'),item_sequence)
    WHERE item_id GLOB 'item-rstate_*';
