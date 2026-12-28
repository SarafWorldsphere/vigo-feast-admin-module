"""SQLAlchemy session factory for Module 4.4 using the main app DB settings."""

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from module44_backend.config import settings

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=5,
    pool_timeout=5,
    pool_recycle=300,
    connect_args={
        "connect_timeout": 5,
        "options": "-c statement_timeout=15000",
    },
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
