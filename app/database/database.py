import os

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

engine = None

# Bound in init_db(); modules import this object directly.
SessionLocal = sessionmaker()

Base = declarative_base()


def init_db(path):
    global engine

    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):
        # WAL + busy timeout lets parallel download workers write concurrently.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA cache_size=-16000")
        finally:
            cursor.close()

    SessionLocal.configure(bind=engine)

    from app.database import models  # noqa: F401 - registers the tables

    Base.metadata.create_all(bind=engine)
    added = add_missing_columns()
    ensure_indexes()
    return added


def ensure_indexes():
    statements = [
        "CREATE INDEX IF NOT EXISTS ix_downloaded_files_reddit_post_id ON downloaded_files (reddit_post_id)",
        "CREATE INDEX IF NOT EXISTS ix_downloaded_files_imported "
        "ON downloaded_files (stash_imported, performer_linked)",
        "CREATE INDEX IF NOT EXISTS ix_reddit_posts_downloaded_deleted ON reddit_posts (downloaded, deleted)",
        "CREATE INDEX IF NOT EXISTS ix_reddit_sources_performer_paused ON reddit_sources (performer_id, paused)",
    ]
    with engine.begin() as conn:
        for statement in statements:
            conn.execute(text(statement))


def add_missing_columns():
    """Add columns that exist in the models but not in an older database file.

    SQLite only supports ADD COLUMN, which is all the schema has needed so far.
    """
    added = []
    inspector = inspect(engine)

    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {column["name"] for column in inspector.get_columns(table.name)}

            for column in table.columns:
                if column.name in existing:
                    continue

                ddl = f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(engine.dialect)}"
                default = column.default.arg if column.default is not None else None
                if isinstance(default, bool):
                    ddl += f" DEFAULT {int(default)}"
                elif isinstance(default, int):
                    ddl += f" DEFAULT {default}"

                conn.execute(text(ddl))
                added.append(f"{table.name}.{column.name}")

    return added
