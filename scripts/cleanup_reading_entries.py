"""Purge expired, unattached or definitively closed reading snapshots."""
from app.db import SessionLocal
from app.services.reading_entry import cleanup


if __name__ == "__main__":
    with SessionLocal() as db, db.begin():
        removed = cleanup(db)
    print(f"Removed {removed} expired reading entries")
