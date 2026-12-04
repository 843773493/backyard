CREATE INDEX file_transfers_recent ON operations(queue_seq DESC) WHERE json_type(payload,'$.transfer') IS NOT NULL
