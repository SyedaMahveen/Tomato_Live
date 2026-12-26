"""Restaurant profile routes required for order pickup coordinates."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth.schemas import Role
from app.auth.security import require_roles
from app.core.database import get_db
from app.models.user import User
from app.restaurants.schemas import RestaurantLocationUpdate

router = APIRouter(prefix="/api/restaurants", tags=["restaurant"])
DbSession = Annotated[Session, Depends(get_db)]


@router.put("/me/location")
def update_restaurant_location(
    data: RestaurantLocationUpdate,
    db: DbSession,
    user: Annotated[User, Depends(require_roles(Role.RESTAURANT))],
) -> dict:
    restaurant = db.query(User).filter_by(id=user.id).one()
    restaurant.latitude = data.latitude
    restaurant.longitude = data.longitude
    db.commit()
    return {"restaurant_id": restaurant.id, "latitude": restaurant.latitude, "longitude": restaurant.longitude}
