"""Durable dispatch worker process; run with ``python -m app.dispatch.worker``."""

import logging
import time

from app.core.database import SessionLocal
from app.core.redis import get_redis_client
from app.dispatch.service import process_dispatch_once

logger = logging.getLogger("tomato.dispatch")
POLL_SECONDS = 1


def run_worker() -> None:
    """Continuously process durable jobs and offer timeouts outside HTTP requests."""

    redis = get_redis_client()
    try:
        while True:
            try:
                with SessionLocal() as db:
                    did_work = process_dispatch_once(db, redis)
            except Exception:
                logger.exception("Dispatch worker iteration failed; database work will retry")
                time.sleep(POLL_SECONDS)
                continue
            if not did_work:
                time.sleep(POLL_SECONDS)
    finally:
        redis.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_worker()
