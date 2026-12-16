import os
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
# An empty DATABASE_URL (e.g. APP_DATABASE_URL missing in docker-compose) counts as unset:
# the SQLite fallback is then refused by the startup check when SUSTITUYE_ENV=production.
DATABASE_URL = os.getenv('DATABASE_URL') or 'sqlite:///./substitutions.db'
# hide_parameters: the text of a database error (and so any traceback in the server log)
# must not include the SQL parameters, which carry personal data.
engine = create_engine(DATABASE_URL, future=True, hide_parameters=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
class Base(DeclarativeBase): pass
def get_db():
    db = SessionLocal()
    try: yield db
    finally: db.close()
