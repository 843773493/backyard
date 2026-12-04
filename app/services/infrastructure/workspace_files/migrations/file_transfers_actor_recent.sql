CREATE INDEX file_transfers_actor_recent ON operations(actor,queue_seq DESC) WHERE json_type(payload,'$.transfer') IS NOT NULL
