"""FastAPI application entry point."""

from fastapi import FastAPI

from app.auth.router import router as auth_router
from app.core.config import get_settings
from app.core.errors import register_exception_handlers
from app.eval_actors.router import router as eval_actors_router
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.riders.router import router as riders_router
from app.restaurants.router import router as restaurants_router
from app.support.router import router as support_router

settings = get_settings()
app = FastAPI(title=settings.app_name, debug=settings.debug)
register_exception_handlers(app)
app.include_router(orders_router)
app.include_router(auth_router)
app.include_router(payments_router)
app.include_router(riders_router)
app.include_router(restaurants_router)
app.include_router(support_router)
app.include_router(eval_actors_router)


@app.get("/health", tags=["health"])
def health_check() -> dict[str, str]:
    """Report that the API process is responding."""

    return {"status": "ok"}
