CREATE TABLE IF NOT EXISTS users (
    id VARCHAR(36) PRIMARY KEY,
    email VARCHAR(320) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(20) NOT NULL CHECK (role IN ('customer', 'restaurant', 'rider', 'admin')),
    created_at TIMESTAMPTZ NOT NULL
);

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS restaurant_id VARCHAR(36) NULL REFERENCES users (id),
    ADD COLUMN IF NOT EXISTS rider_id VARCHAR(36) NULL REFERENCES users (id);
