from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from .api.v1.webhooks import router as webhook_router
from .core.config import get_database_url
from .db.gmail_events import initialize_gmail_event_store
from .db.pool import open_pool


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        pool = open_pool(get_database_url())
    except Exception as error:
        raise RuntimeError("FastAPI could not connect to PostgreSQL at startup.") from error

    try:
        initialize_gmail_event_store(pool)
    except Exception as error:
        pool.close()
        raise RuntimeError("FastAPI could not initialize Gmail webhook storage.") from error

    app.state.db_pool = pool
    print("FastAPI PostgreSQL connection established.")
    try:
        yield
    finally:
        pool.close()


app = FastAPI(title="Jarvis API", lifespan=lifespan)
app.include_router(webhook_router)


@app.get("/health")
def health(request: Request) -> dict[str, str]:
    with request.app.state.db_pool.connection() as connection:
        connection.execute("SELECT 1")
    return {"status": "ok", "database": "connected"}
