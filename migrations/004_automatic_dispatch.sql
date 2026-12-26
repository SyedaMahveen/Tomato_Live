ALTER TABLE users
    ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION NULL,
    ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION NULL,
    ADD COLUMN IF NOT EXISTS rider_capacity INTEGER NOT NULL DEFAULT 3;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_users_rider_capacity') THEN
        ALTER TABLE users ADD CONSTRAINT ck_users_rider_capacity CHECK (rider_capacity > 0);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_users_location_pair') THEN
        ALTER TABLE users ADD CONSTRAINT ck_users_location_pair
            CHECK ((latitude IS NULL) = (longitude IS NULL));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_users_location_range') THEN
        ALTER TABLE users ADD CONSTRAINT ck_users_location_range
            CHECK (latitude IS NULL OR latitude BETWEEN -90 AND 90);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_users_longitude_range') THEN
        ALTER TABLE users ADD CONSTRAINT ck_users_longitude_range
            CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS dispatch_jobs (
    id VARCHAR(36) PRIMARY KEY,
    order_id VARCHAR(36) NOT NULL UNIQUE REFERENCES orders (id),
    status VARCHAR(20) NOT NULL CHECK (status IN ('PENDING', 'OFFERED', 'ASSIGNED', 'CANCELLED')),
    offer_round INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_dispatch_jobs_due
    ON dispatch_jobs (next_attempt_at) WHERE status = 'PENDING';

CREATE TABLE IF NOT EXISTS rider_offers (
    id VARCHAR(36) PRIMARY KEY,
    order_id VARCHAR(36) NOT NULL REFERENCES orders (id),
    rider_id VARCHAR(36) NOT NULL REFERENCES users (id),
    status VARCHAR(20) NOT NULL CHECK (status IN ('PENDING', 'ACCEPTED', 'EXPIRED')),
    offer_round INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS ix_rider_offers_order_id ON rider_offers (order_id);
CREATE INDEX IF NOT EXISTS ix_rider_offers_rider_id ON rider_offers (rider_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_rider_offers_pending_order
    ON rider_offers (order_id) WHERE status = 'PENDING';
CREATE INDEX IF NOT EXISTS ix_rider_offers_due
    ON rider_offers (expires_at) WHERE status = 'PENDING';
