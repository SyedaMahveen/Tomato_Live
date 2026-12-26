ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS total_amount BIGINT NULL,
    ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ NULL;

CREATE TABLE IF NOT EXISTS payment_webhook_events (
    event_id VARCHAR(255) PRIMARY KEY,
    order_id VARCHAR(36) NOT NULL REFERENCES orders (id),
    amount BIGINT NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_payment_webhook_events_order_id
    ON payment_webhook_events (order_id);
