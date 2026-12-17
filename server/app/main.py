from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from .api.v1.auth import router as auth_router
from .api.v1.gmail import router as gmail_router
from .api.v1.orchestration import router as orchestration_router
from .api.v1.webhooks import router as webhook_router
from .core.config import get_database_url
from .gmail_integrations.gmail_events import initialize_gmail_event_store
from .gmail_integrations.pool import open_pool
from .gmail_sync import initialize_gmail_message_store
from .orchestration.store import initialize_orchestration_store


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        pool = open_pool(get_database_url())
    except Exception as error:
        raise RuntimeError("FastAPI could not connect to PostgreSQL at startup.") from error

    try:
        initialize_gmail_event_store(pool)
        initialize_gmail_message_store(pool)
        initialize_orchestration_store(pool)
    except Exception as error:
        pool.close()
        raise RuntimeError("FastAPI could not initialize Jarvis storage.") from error

    app.state.db_pool = pool
    print("FastAPI PostgreSQL connection established.")
    try:
        yield
    finally:
        pool.close()


app = FastAPI(title="Jarvis API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(auth_router)
app.include_router(gmail_router)
app.include_router(webhook_router)
app.include_router(orchestration_router)


@app.get("/health")
def health(request: Request) -> dict[str, str]:
    with request.app.state.db_pool.connection() as connection:
        connection.execute("SELECT 1")
    return {"status": "ok", "database": "connected"}
