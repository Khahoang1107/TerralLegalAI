"""
TerraLegalAI — FastAPI Backend
Entry point cho API server.
"""
import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.app.core.config import settings
from backend.app.core.security import get_current_user
from backend.app.api.v1 import (
    settings as app_settings,
    auth,
    chat,
    conversations,
    documents,
    evaluation,
    forms,
    health,
    reports,
    users,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown events."""
    logger.info("🚀 TerraLegalAI API starting up...")
    
    # Khởi tạo RAG Pipeline Singleton
    logger.info("📦 Initializing RAG Pipeline...")
    from backend.app.rag.pipeline import RAGPipeline
    from backend.app.embedding.embedding_model import EmbeddingModel
    from backend.app.embedding.vector_store import VectorStore
    from backend.app.core.database import init_db

    # Khởi tạo Database (SQLAlchemy)
    logger.info("📦 Initializing Database schema...")
    await init_db()
    
    vs = VectorStore(
        host=settings.qdrant_host,
        port=settings.qdrant_port,
        collection_name=settings.qdrant_collection_name,
        embedding_dim=settings.embedding_dimension,
    )
    # Model sẽ load một lần duy nhất tại đây
    emb = EmbeddingModel(
        model_name=settings.embedding_model_name,
        batch_size=settings.embedding_batch_size,
        cpu_threads=settings.embedding_cpu_threads,
    )
    from google import genai
    client = genai.Client(api_key=settings.gemini_api_key)

    app.state.rag_pipeline = RAGPipeline(
        vector_store=vs,
        embedding_model=emb,
        gemini_client=client,
        gemini_model=settings.gemini_model,
        top_k=settings.retrieval_top_k,
        reranker_top_k=settings.reranker_top_k,
        reranker_model_name=settings.reranker_model_name,
        reranker_enabled=settings.reranker_enabled,
        similarity_threshold=settings.similarity_threshold,
        temperature=settings.gemini_temperature,
        max_tokens=settings.gemini_max_tokens,
        rrf_k=settings.rrf_k,
        fusion_method=settings.fusion_method,
    )
    logger.info("✅ RAG Pipeline initialized successfully.")

    async def warm_bm25_cache() -> None:
        """Populate the lexical index without delaying application startup."""
        started = time.perf_counter()
        try:
            await asyncio.to_thread(
                app.state.rag_pipeline._lexical_candidates,
                "thủ tục đất đai Vĩnh Long",
                None,
                1,
            )
            cached = app.state.rag_pipeline._lexical_cache.get("all")
            document_count = len(cached[2]) if cached else 0
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            logger.info(
                "BM25 cache warmed in %sms with %s documents",
                elapsed_ms,
                document_count,
            )
        except Exception as exc:
            logger.warning("BM25 warm-up skipped (non-fatal): %s", exc)

    app.state.bm25_warm_task = asyncio.create_task(warm_bm25_cache())

    async def sync_expert_knowledge_startup() -> None:
        """Ensure active expert-verified Q&A records in Postgres are synced to Qdrant."""
        try:
            from backend.app.core.database import AsyncSessionLocal
            from backend.app.api.v1.evaluation import sync_all_expert_knowledge

            async with AsyncSessionLocal() as session:
                synced = await sync_all_expert_knowledge(session, app.state.rag_pipeline)
                if synced:
                    logger.info("🧠 Synced %s expert-verified knowledge record(s) into Qdrant", synced)
        except Exception as exc:
            logger.warning("Expert knowledge startup sync skipped (non-fatal): %s", exc)

    app.state.expert_sync_task = asyncio.create_task(sync_expert_knowledge_startup())

    from backend.app.rag.agent import FormAgent
    app.state.form_agent = FormAgent()
    logger.info("✅ Form Agent initialized successfully.")

    yield

    for bg_task_name in ("bm25_warm_task", "expert_sync_task"):
        bg_task = getattr(app.state, bg_task_name, None)
        if bg_task and not bg_task.done():
            bg_task.cancel()
            with suppress(asyncio.CancelledError):
                await bg_task
    
    logger.info("👋 TerraLegalAI API shutting down...")


app = FastAPI(
    title="TerraLegalAI API",
    description="Chatbot tư vấn thủ tục đất đai tỉnh Vĩnh Long",
    version="0.1.0",
    lifespan=lifespan,
)

# ─── CORS ─────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Routers ──────────────────────────────────────────────────────
app.include_router(health.router, prefix="/api/v1", tags=["Health"])
app.include_router(auth.router, prefix="/api/v1", tags=["Authentication"])
app.include_router(chat.router, prefix="/api/v1", tags=["Chat"], dependencies=[Depends(get_current_user)])
app.include_router(documents.router, prefix="/api/v1", tags=["Documents"], dependencies=[Depends(get_current_user)])
app.include_router(conversations.router, prefix="/api/v1", tags=["Conversations"], dependencies=[Depends(get_current_user)])
app.include_router(evaluation.router, prefix="/api/v1", tags=["Evaluation"], dependencies=[Depends(get_current_user)])
app.include_router(app_settings.router, prefix="/api/v1", tags=["Settings"], dependencies=[Depends(get_current_user)])
app.include_router(forms.router, prefix="/api/v1", tags=["Forms"], dependencies=[Depends(get_current_user)])
app.include_router(reports.router, prefix="/api/v1", tags=["Reports"], dependencies=[Depends(get_current_user)])
app.include_router(users.router, prefix="/api/v1/users", tags=["Users"], dependencies=[Depends(get_current_user)])


@app.get("/")
async def root():
    return {
        "app": "TerraLegalAI",
        "version": "0.1.0",
        "status": "running",
        "docs": "/docs",
    }


@app.get("/health")
async def health_check_root():
    return {"status": "healthy"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "backend.app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=True,
    )
