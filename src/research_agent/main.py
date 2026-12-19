import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from research_agent import __version__
from research_agent.agent.checkpoint import close_checkpointer, get_checkpointer
from research_agent.api.router import api_router
from research_agent.core.config import get_settings
from research_agent.core.logging import configure_logging

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await get_checkpointer()
    except Exception:
        logger.warning("Checkpointer initialization deferred; database unavailable at startup")
    yield
    await close_checkpointer()


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )
    app.include_router(api_router)
    return app


app = create_app()


def run() -> None:
    uvicorn.run(
        "research_agent.main:app",
        host="0.0.0.0",
        port=8000,
        reload=get_settings().app_env == "local",
    )


if __name__ == "__main__":
    run()
