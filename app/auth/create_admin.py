"""Create an administrator account interactively after applying migrations."""

from getpass import getpass

from app.auth.security import hash_password
from app.core.database import SessionLocal
from app.models.user import User


def main() -> None:
    email = input("Admin email: ").strip().lower()
    password = getpass("Admin password (minimum 8 characters): ")
    if len(password) < 8:
        raise SystemExit("Password must contain at least 8 characters")
    with SessionLocal() as db:
        if db.query(User).filter_by(email=email).one_or_none() is not None:
            raise SystemExit("An account with this email already exists")
        db.add(User(email=email, password_hash=hash_password(password), role="admin"))
        db.commit()
    print("Admin account created.")


if __name__ == "__main__":
    main()
