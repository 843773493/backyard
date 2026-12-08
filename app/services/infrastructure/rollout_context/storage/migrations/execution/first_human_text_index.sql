-- 首次真实输入是原执行准入事实，不属于可被 rewind 的 active view。
CREATE INDEX execution_queue_first_human_text
    ON execution_queue(checkpoint_ns,dispatch_order) WHERE human_text_admitted=1;
