"""Give the first local owner access to the organization containing migrated data."""
import argparse
import asyncio
from getpass import getpass

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from . import config  # Load the same environment as the app.
from .auth import hash_password, normalize_email, password_problem
from .database import open_database
from .models import DEFAULT_ORG_ID, Membership, Organization, User


async def bootstrap(email: str, password: str) -> None:
    engine, factory = open_database()
    if factory is None:
        raise ValueError("Set DATABASE_URL before creating the owner.")
    try:
        async with factory.begin() as db:
            organization = await db.get(Organization, DEFAULT_ORG_ID, with_for_update=True)
            if organization is None:
                raise ValueError("Apply the database migrations first.")
            if await db.scalar(select(Membership.user_id).where(
                Membership.organization_id == organization.id, Membership.role == "owner"
            ).limit(1)) is not None:
                raise ValueError("The default organization already has an owner. Ask them for an invitation.")
            if await db.scalar(select(User.id).where(func.lower(User.email) == email)) is not None:
                raise ValueError("Use an email that has not been registered.")
            user = User(email=email, password_hash=await asyncio.to_thread(hash_password, password),
                        last_organization_id=organization.id)
            db.add(user)
            await db.flush()
            db.add(Membership(organization_id=organization.id, user_id=user.id, role="owner"))
    except IntegrityError as exc:
        raise ValueError("The email is already registered.") from exc
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    args = parser.parse_args()
    try:
        email = normalize_email(args.email)
        password = getpass("Password: ")
        if problem := password_problem(password, email):
            raise ValueError(problem)
        if password != getpass("Confirm password: "):
            raise ValueError("The passwords differ.")
        asyncio.run(bootstrap(email, password))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    print("Owner created for the default organization.")


if __name__ == "__main__":
    main()
