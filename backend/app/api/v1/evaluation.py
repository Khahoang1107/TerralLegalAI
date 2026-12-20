"""
TerraLegalAI — Evaluation API Endpoints
Quản lý bộ test cases và chạy đánh giá RAG.

Endpoints:
  GET    /api/v1/evaluation/test-cases        — Danh sách test cases
  POST   /api/v1/evaluation/test-cases        — Thêm test case mới
  DELETE /api/v1/evaluation/test-cases/{id}   — Xóa test case
  POST   /api/v1/evaluation/run               — Chạy đánh giá RAGAS
  GET    /api/v1/evaluation/results           — Kết quả đánh giá
  GET    /api/v1/evaluation/results/{id}      — Chi tiết một lần đánh giá
"""
import asyncio
import logging
import uuid
import csv
import io
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, UploadFile, File
from pydantic import BaseModel, Field
from sqlalchemy import select, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.cache import clear_rag_cache
from backend.app.core.database import get_db
from backend.app.core.security import get_current_user
from backend.app.models.evaluation import (
    EvaluationRun,
    TestCase,
    EvaluationCaseResult,
    ExpertKnowledge,
)
from backend.app.models.user import User

router = APIRouter()
logger = logging.getLogger(__name__)


# ─── Schemas ──────────────────────────────────────────────────────

class TestCaseCreate(BaseModel):
    question: str = Field(..., min_length=5, description="Câu hỏi kiểm thử")
    expected_answer: str = Field(..., min_length=5, description="Câu trả lời mong đợi (ground truth)")
    procedure_group: Optional[str] = Field(None, description="Nhóm thủ tục: chuyen_nhuong | cap_doi | all")
    intent: Optional[str] = Field(None, description="Loại intent: hoi_ho_so | hoi_trinh_tu | ...")
    source_doc: Optional[str] = Field(None, description="Tài liệu nguồn: VD 'QĐ 1085/QĐ-UBND'")
    field_type: Optional[str] = Field(None, description="Loại nội dung: thanh_phan_ho_so | thoi_han | ...")
    level: Optional[int] = Field(None, ge=1, le=4, description="Mức độ khó: 1=dễ, 4=khó")
    teach_ai: bool = Field(False, description="Đồng bộ ngay vào bộ nhớ tri thức chuyên gia để AI học")


class TestCaseResponse(BaseModel):
    id: str
    question: str
    expected_answer: str
    procedure_group: Optional[str]
    intent: Optional[str]
    source_doc: Optional[str]
    field_type: Optional[str]
    level: Optional[int]
    is_taught_to_ai: bool = False
    expert_knowledge_id: Optional[str] = None
    created_at: str

    model_config = {"from_attributes": True}


class EvaluationRunResponse(BaseModel):
    id: str
    run_date: str
    faithfulness: Optional[float]
    answer_relevancy: Optional[float]
    context_precision: Optional[float]
    context_recall: Optional[float]
    total_questions: Optional[int]
    passed_questions: Optional[int]
    notes: Optional[str]

    model_config = {"from_attributes": True}


class EvaluationRunRequest(BaseModel):
    test_case_ids: Optional[list[str]] = Field(None, description="Danh sách các test case id cụ thể muốn chạy")
    max_questions: int = Field(200, ge=1, le=200, description="Số câu hỏi tối đa trong lần chạy này")
    procedure_group: Optional[str] = Field(None, description="Chỉ đánh giá một nhóm thủ tục")
    level: Optional[int] = Field(None, ge=1, le=4, description="Chỉ đánh giá câu hỏi ở mức độ nhất định")
    notes: Optional[str] = Field(None, description="Ghi chú cho lần đánh giá này")
    use_ragas: bool = True


class TestCaseUpdate(TestCaseCreate):
    teach_ai: Optional[bool] = Field(
        None,
        description="True=cho AI học/cập nhật, False=tắt học AI, None=giữ nguyên trạng thái hiện tại",
    )


class TestCaseBulkDelete(BaseModel):
    ids: list[str] = Field(..., description="Danh sách test case id cần xóa")


class ManualReviewRequest(BaseModel):
    status: str = Field(..., pattern="^(pass|fail|pending)$")
    note: str = Field("", max_length=4000)
    corrected_question: Optional[str] = Field(None, max_length=4000)
    corrected_answer: Optional[str] = Field(None, max_length=12000)
    source_doc: Optional[str] = Field(None, max_length=300)
    teach_ai: bool = Field(False, description="Đồng bộ câu trả lời cải thiện vào tri thức AI")
    update_test_case: bool = Field(False, description="Cập nhật lại TestCase gốc trong ngân hàng")


class ExpertKnowledgeCreate(BaseModel):
    question: str = Field(..., min_length=5, max_length=4000)
    improved_answer: str = Field(..., min_length=5, max_length=12000)
    source_doc: Optional[str] = Field(None, max_length=300)
    procedure_group: Optional[str] = Field(None, max_length=50)
    expert_note: Optional[str] = Field(None, max_length=4000)
    test_case_id: Optional[str] = None
    case_result_id: Optional[str] = None
    is_active: bool = True


class ExpertKnowledgeUpdate(BaseModel):
    question: Optional[str] = Field(None, min_length=5, max_length=4000)
    improved_answer: Optional[str] = Field(None, min_length=5, max_length=12000)
    source_doc: Optional[str] = Field(None, max_length=300)
    procedure_group: Optional[str] = Field(None, max_length=50)
    expert_note: Optional[str] = Field(None, max_length=4000)
    is_active: Optional[bool] = None


class ExpertKnowledgeResponse(BaseModel):
    id: str
    test_case_id: Optional[str] = None
    case_result_id: Optional[str] = None
    question: str
    improved_answer: str
    source_doc: Optional[str] = None
    procedure_group: Optional[str] = None
    expert_note: Optional[str] = None
    is_active: bool
    qdrant_point_id: Optional[str] = None
    created_at: str
    updated_at: str


# ─── Expert Knowledge Qdrant Sync Helpers ─────────────────────────

def _sync_expert_record_blocking(record: ExpertKnowledge, pipeline: Any) -> Optional[str]:
    """Embed and upsert (or delete) one ExpertKnowledge record in Qdrant."""
    if pipeline is None or not hasattr(pipeline, "vector_store"):
        return None
    vs = pipeline.vector_store
    if not record.is_active:
        vs.delete_expert_knowledge(record.id)
        if hasattr(pipeline, "invalidate_caches"):
            pipeline.invalidate_caches()
        return None

    passage = vs.build_expert_passage(
        question=record.question,
        improved_answer=record.improved_answer,
        source_doc=record.source_doc or "",
        expert_note=record.expert_note or "",
    )
    vectors = pipeline.embedding_model.encode([passage])
    vector = vectors[0] if vectors else []
    point_id = vs.upsert_expert_knowledge(
        record_id=record.id,
        question=record.question,
        improved_answer=record.improved_answer,
        vector=vector,
        source_doc=record.source_doc or "",
        procedure_group=record.procedure_group or "all",
        expert_note=record.expert_note or "",
    )
    if hasattr(pipeline, "invalidate_caches"):
        pipeline.invalidate_caches()
    return point_id


async def sync_expert_knowledge_record(
    record: ExpertKnowledge,
    pipeline: Any,
    *,
    clear_cache: bool = True,
) -> bool:
    """Sync one ExpertKnowledge record to Qdrant and clear RAG response cache."""
    synced = False
    if pipeline is not None:
        try:
            point_id = await asyncio.to_thread(_sync_expert_record_blocking, record, pipeline)
            record.qdrant_point_id = point_id
            synced = True
        except Exception as exc:
            logger.warning("Failed syncing expert knowledge %s to Qdrant: %s", record.id, exc)
    if clear_cache:
        await clear_rag_cache()
    return synced


async def delete_expert_knowledge_from_qdrant(record_id: str, pipeline: Any) -> None:
    """Remove an ExpertKnowledge point from Qdrant and invalidate caches."""
    if pipeline is not None and hasattr(pipeline, "vector_store"):
        try:
            def _delete():
                pipeline.vector_store.delete_expert_knowledge(record_id)
                if hasattr(pipeline, "invalidate_caches"):
                    pipeline.invalidate_caches()

            await asyncio.to_thread(_delete)
        except Exception as exc:
            logger.warning("Failed deleting expert knowledge %s from Qdrant: %s", record_id, exc)
    await clear_rag_cache()


async def sync_all_expert_knowledge(db: AsyncSession, pipeline: Any) -> int:
    """Ensure all active ExpertKnowledge records in PostgreSQL are indexed in Qdrant."""
    if pipeline is None:
        return 0
    rows = (
        await db.execute(select(ExpertKnowledge).where(ExpertKnowledge.is_active == True))
    ).scalars().all()
    if not rows:
        return 0
    synced_count = 0
    for rec in rows:
        ok = await sync_expert_knowledge_record(rec, pipeline, clear_cache=False)
        if ok:
            synced_count += 1
    await db.commit()
    return synced_count


def _serialize_expert_knowledge(rec: ExpertKnowledge) -> ExpertKnowledgeResponse:
    return ExpertKnowledgeResponse(
        id=rec.id,
        test_case_id=rec.test_case_id,
        case_result_id=rec.case_result_id,
        question=rec.question,
        improved_answer=rec.improved_answer,
        source_doc=rec.source_doc,
        procedure_group=rec.procedure_group,
        expert_note=rec.expert_note,
        is_active=bool(rec.is_active),
        qdrant_point_id=rec.qdrant_point_id,
        created_at=(rec.created_at or datetime.utcnow()).isoformat(),
        updated_at=(rec.updated_at or rec.created_at or datetime.utcnow()).isoformat(),
    )


# ─── Background: Run Evaluation ───────────────────────────────────

def _run_evaluation_sync(
    run_id: str,
    test_cases: list[dict],
    db_url: str,
    gemini_api_key: str,
    qdrant_host: str,
    qdrant_port: int,
    qdrant_collection: str,
    embedding_model_name: str,
    gemini_model: str,
    notes: str = "",
    use_ragas: bool = True,
    pipeline: Any = None,
):
    """
    Chạy đánh giá RAG và lưu kết quả (chạy trong background thread).
    Tính 4 metrics: faithfulness, answer_relevancy, context_precision, context_recall.
    """
    import asyncio
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

    async def _run():
        from backend.app.rag.pipeline import RAGPipeline
        from backend.app.embedding.embedding_model import EmbeddingModel
        from backend.app.embedding.vector_store import VectorStore
        from backend.app.evaluation.test_runner import TestRunner
        from google import genai

        engine = create_async_engine(db_url, echo=False)
        async_session = async_sessionmaker(engine, expire_on_commit=False)

        async with async_session() as session:
            # Cập nhật trạng thái
            run = await session.scalar(select(EvaluationRun).where(EvaluationRun.id == run_id))
            if not run:
                return

            try:
                # Dùng pipeline có sẵn nếu có, tránh khởi tạo lại EmbeddingModel gây nghẽn RAM/deadlock
                active_pipeline = pipeline
                if active_pipeline is None:
                    vs = VectorStore(host=qdrant_host, port=qdrant_port, collection_name=qdrant_collection)
                    emb = EmbeddingModel(model_name=embedding_model_name)
                    client = genai.Client(api_key=gemini_api_key)
                    active_pipeline = RAGPipeline(
                        vector_store=vs,
                        embedding_model=emb,
                        gemini_client=client,
                        gemini_model=gemini_model,
                    )

                # Chạy test runner
                runner = TestRunner(pipeline=active_pipeline)
                results = runner.run(test_cases)

                current_notes = notes
                per_sample_metrics: list[dict] = []
                eval_type = "heuristic"
                if use_ragas:
                    try:
                        from backend.app.evaluation.ragas_evaluator import RAGASEvaluator
                        samples = [
                            {
                                "question": d["question"],
                                "answer": d["actual_answer"],
                                "contexts": d.get("retrieved_contexts", []),
                                "ground_truth": d["expected_answer"],
                            }
                            for d in results.get("details", [])
                        ]
                        evaluator = RAGASEvaluator(
                            gemini_api_key=gemini_api_key,
                            gemini_model=gemini_model,
                            gemini_client=getattr(active_pipeline, "gemini_client", None),
                        )
                        metrics = evaluator.evaluate(samples)
                        for key in ("faithfulness", "answer_relevancy", "context_precision", "context_recall"):
                            if metrics.get(key) is not None:
                                results[key] = metrics[key]
                        per_sample_metrics = metrics.get("per_sample") or []
                        eval_type = metrics.get("evaluation_type", "heuristic")
                        judge_model = metrics.get("judge_model")
                        if eval_type == "ragas" and judge_model:
                            current_notes = f"{current_notes}\nAutomatic evaluation: ragas (Gemini LLM-Judge: {judge_model})".strip()
                        else:
                            current_notes = f"{current_notes}\nAutomatic evaluation: {eval_type}".strip()
                    except Exception as ragas_err:
                        logger.warning(f"RAGAS evaluation error (falling back to heuristic): {ragas_err}")
                        current_notes = f"{current_notes}\nAutomatic evaluation: heuristic (RAGAS fallback: {str(ragas_err)[:80]})".strip()

                # Cập nhật kết quả
                run.faithfulness = results.get("faithfulness")
                run.answer_relevancy = results.get("answer_relevancy")
                run.context_precision = results.get("context_precision")
                run.context_recall = results.get("context_recall")
                run.total_questions = results.get("total_questions", len(test_cases))
                pass_threshold = 0.70 if eval_type == "ragas" else TestRunner.PASS_THRESHOLD
                passed_count = 0
                for idx, detail in enumerate(results.get("details", [])):
                    sample_score = per_sample_metrics[idx] if idx < len(per_sample_metrics) else None
                    if sample_score is not None:
                        score = float(sample_score.get("answer_relevancy", detail.get("answer_similarity") or 0.0))
                        grounding = float(sample_score.get("faithfulness", detail.get("grounding_score") or 0.0))
                    else:
                        score = float(detail.get("answer_similarity") or 0.0)
                        grounding = float(detail.get("grounding_score") or 0.0)
                    is_passed = (score >= pass_threshold) and (not detail.get("is_fallback"))
                    if is_passed:
                        passed_count += 1
                    session.add(EvaluationCaseResult(
                        id=str(uuid.uuid4()),
                        run_id=run_id,
                        test_case_id=detail["test_case_id"],
                        question=detail["question"],
                        expected_answer=detail["expected_answer"],
                        actual_answer=detail.get("actual_answer") or "",
                        answer_similarity=score,
                        grounding_score=grounding,
                        is_fallback=str(bool(detail.get("is_fallback"))).lower(),
                        retrieved_contexts=detail.get("retrieved_contexts", []),
                        auto_status="pass" if is_passed else "review",
                    ))
                run.passed_questions = passed_count
                run.notes = current_notes
                await session.commit()

                logger.info(f"✅ Evaluation run {run_id} completed: {results}")

            except Exception as e:
                logger.error(f"❌ Evaluation run {run_id} failed: {e}", exc_info=True)
                run.notes = f"ERROR: {str(e)}"
                await session.commit()

        await engine.dispose()

    asyncio.run(_run())


# ─── Endpoints ────────────────────────────────────────────────────

@router.get("/evaluation/test-cases", response_model=list[TestCaseResponse])
async def list_test_cases(
    procedure_group: Optional[str] = None,
    level: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Danh sách test cases, có thể filter theo nhóm thủ tục và mức độ."""
    stmt = select(TestCase)
    if procedure_group:
        stmt = stmt.where(TestCase.procedure_group == procedure_group)
    if level:
        stmt = stmt.where(TestCase.level == level)
    stmt = stmt.order_by(TestCase.created_at.desc())

    result = await db.execute(stmt)
    cases = result.scalars().all()

    # Map active ExpertKnowledge entries by test_case_id
    ek_rows = (
        await db.execute(
            select(ExpertKnowledge.id, ExpertKnowledge.test_case_id).where(
                ExpertKnowledge.test_case_id.is_not(None),
                ExpertKnowledge.is_active == True,
            )
        )
    ).all()
    ek_by_tc = {tc_id: ek_id for ek_id, tc_id in ek_rows}

    return [
        TestCaseResponse(
            id=tc.id,
            question=tc.question,
            expected_answer=tc.expected_answer,
            procedure_group=tc.procedure_group,
            intent=tc.intent,
            source_doc=tc.source_doc,
            field_type=tc.field_type,
            level=tc.level,
            is_taught_to_ai=tc.id in ek_by_tc,
            expert_knowledge_id=ek_by_tc.get(tc.id),
            created_at=tc.created_at.isoformat(),
        )
        for tc in cases
    ]


@router.post("/evaluation/test-cases", response_model=TestCaseResponse, status_code=201)
async def create_test_case(
    payload: TestCaseCreate,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Thêm test case mới vào bộ kiểm thử (tùy chọn cho AI học ngay)."""
    if current_user.role not in ("admin",):
        raise HTTPException(status_code=403, detail="Chỉ admin mới được thêm test case")

    tc = TestCase(
        id=str(uuid.uuid4()),
        question=payload.question,
        expected_answer=payload.expected_answer,
        procedure_group=payload.procedure_group,
        intent=payload.intent,
        source_doc=payload.source_doc,
        field_type=payload.field_type,
        level=payload.level,
    )
    db.add(tc)

    ek_id: Optional[str] = None
    if payload.teach_ai:
        ek = ExpertKnowledge(
            id=str(uuid.uuid4()),
            test_case_id=tc.id,
            question=tc.question,
            improved_answer=tc.expected_answer,
            source_doc=tc.source_doc,
            procedure_group=tc.procedure_group,
            is_active=True,
            created_by=str(current_user.id),
            updated_by=str(current_user.id),
        )
        db.add(ek)
        await db.flush()
        await sync_expert_knowledge_record(ek, getattr(req.app.state, "rag_pipeline", None))
        ek_id = ek.id

    await db.commit()
    await db.refresh(tc)

    return TestCaseResponse(
        id=tc.id,
        question=tc.question,
        expected_answer=tc.expected_answer,
        procedure_group=tc.procedure_group,
        intent=tc.intent,
        source_doc=tc.source_doc,
        field_type=tc.field_type,
        level=tc.level,
        is_taught_to_ai=ek_id is not None,
        expert_knowledge_id=ek_id,
        created_at=tc.created_at.isoformat(),
    )


@router.delete("/evaluation/test-cases", status_code=200)
async def clear_all_test_cases(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Xóa tất cả test cases và các lần chạy đánh giá (giữ nguyên tri thức AI đã học)."""
    if current_user.role not in ("admin",):
        raise HTTPException(status_code=403, detail="Chỉ admin mới được xóa test cases")
    from sqlalchemy import delete
    await db.execute(update(ExpertKnowledge).values(test_case_id=None, case_result_id=None))
    await db.execute(delete(EvaluationCaseResult))
    await db.execute(delete(EvaluationRun))
    result = await db.execute(delete(TestCase))
    await db.commit()
    return {"message": "Đã xóa toàn bộ test cases và lịch sử đánh giá", "deleted": result.rowcount}


@router.post("/evaluation/test-cases/bulk-delete", status_code=200)
async def bulk_delete_test_cases(
    payload: TestCaseBulkDelete,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Xóa nhiều test cases đã chọn theo danh sách ID."""
    if current_user.role not in ("admin",):
        raise HTTPException(status_code=403, detail="Chỉ admin mới được xóa test cases")

    if not payload.ids:
        return {"message": "Không có câu hỏi nào được chọn", "deleted": 0}

    from sqlalchemy import delete
    await db.execute(
        update(ExpertKnowledge)
        .where(ExpertKnowledge.test_case_id.in_(payload.ids))
        .values(test_case_id=None)
    )
    # Xóa kết quả đánh giá liên quan trước để tránh lỗi Foreign Key
    await db.execute(
        delete(EvaluationCaseResult).where(EvaluationCaseResult.test_case_id.in_(payload.ids))
    )
    result = await db.execute(
        delete(TestCase).where(TestCase.id.in_(payload.ids))
    )
    await db.commit()
    return {"message": f"Đã xóa thành công {result.rowcount} câu hỏi", "deleted": result.rowcount}


@router.delete("/evaluation/test-cases/{test_case_id}", status_code=204)
async def delete_test_case(
    test_case_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Xóa một test case."""
    if current_user.role not in ("admin",):
        raise HTTPException(status_code=403, detail="Chỉ admin mới được xóa test case")

    tc = await db.scalar(select(TestCase).where(TestCase.id == test_case_id))
    if not tc:
        raise HTTPException(status_code=404, detail="Không tìm thấy test case")

    from sqlalchemy import delete
    await db.execute(
        update(ExpertKnowledge)
        .where(ExpertKnowledge.test_case_id == test_case_id)
        .values(test_case_id=None)
    )
    await db.execute(
        delete(EvaluationCaseResult).where(EvaluationCaseResult.test_case_id == test_case_id)
    )
    await db.delete(tc)
    await db.commit()


@router.put("/evaluation/test-cases/{test_case_id}", response_model=TestCaseResponse)
async def update_test_case(
    test_case_id: str,
    payload: TestCaseUpdate,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Chỉ admin mới được sửa test case")
    tc = await db.scalar(select(TestCase).where(TestCase.id == test_case_id))
    if not tc:
        raise HTTPException(status_code=404, detail="Không tìm thấy test case")

    data = payload.model_dump(exclude={"teach_ai"})
    for field, value in data.items():
        setattr(tc, field, value)

    existing_ek = await db.scalar(
        select(ExpertKnowledge).where(ExpertKnowledge.test_case_id == tc.id)
    )
    ek_id: Optional[str] = existing_ek.id if (existing_ek and existing_ek.is_active) else None

    if payload.teach_ai is False:
        if existing_ek is not None and existing_ek.is_active:
            existing_ek.is_active = False
            existing_ek.updated_by = str(current_user.id)
            existing_ek.updated_at = datetime.utcnow()
            await db.flush()
            await sync_expert_knowledge_record(existing_ek, getattr(req.app.state, "rag_pipeline", None))
        ek_id = None
    elif payload.teach_ai is True or (payload.teach_ai is None and existing_ek and existing_ek.is_active):
        if existing_ek is None:
            existing_ek = ExpertKnowledge(
                id=str(uuid.uuid4()),
                test_case_id=tc.id,
                question=tc.question,
                improved_answer=tc.expected_answer,
                source_doc=tc.source_doc,
                procedure_group=tc.procedure_group,
                is_active=True,
                created_by=str(current_user.id),
                updated_by=str(current_user.id),
            )
            db.add(existing_ek)
        else:
            existing_ek.question = tc.question
            existing_ek.improved_answer = tc.expected_answer
            existing_ek.source_doc = tc.source_doc
            existing_ek.procedure_group = tc.procedure_group
            existing_ek.is_active = True
            existing_ek.updated_by = str(current_user.id)
            existing_ek.updated_at = datetime.utcnow()
        await db.flush()
        await sync_expert_knowledge_record(existing_ek, getattr(req.app.state, "rag_pipeline", None))
        ek_id = existing_ek.id

    await db.commit()
    await db.refresh(tc)
    return TestCaseResponse(
        id=tc.id,
        question=tc.question,
        expected_answer=tc.expected_answer,
        procedure_group=tc.procedure_group,
        intent=tc.intent,
        source_doc=tc.source_doc,
        field_type=tc.field_type,
        level=tc.level,
        is_taught_to_ai=ek_id is not None,
        expert_knowledge_id=ek_id,
        created_at=tc.created_at.isoformat(),
    )


@router.post("/evaluation/test-cases/import")
async def import_test_cases(file: UploadFile = File(...), db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Chỉ admin mới được nhập test case")
    if not (file.filename or "").lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ CSV UTF-8")
    rows = csv.DictReader(io.StringIO((await file.read()).decode("utf-8-sig")))
    created, errors = 0, []
    for line, row in enumerate(rows, 2):
        question, expected = (row.get("question") or "").strip(), (row.get("expected_answer") or "").strip()
        if len(question) < 5 or len(expected) < 5:
            errors.append({"line": line, "error": "question và expected_answer là bắt buộc"}); continue
        level = int(row["level"]) if (row.get("level") or "").isdigit() else None
        db.add(TestCase(id=str(uuid.uuid4()), question=question, expected_answer=expected, procedure_group=row.get("procedure_group") or None, intent=row.get("intent") or None, source_doc=row.get("source_doc") or None, field_type=row.get("field_type") or None, level=level)); created += 1
    await db.commit()
    return {"created": created, "errors": errors}


@router.post("/evaluation/run", status_code=202)
async def run_evaluation(
    payload: EvaluationRunRequest,
    background_tasks: BackgroundTasks,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Chạy đánh giá RAGAS.
    Kết quả sẽ được lưu vào bảng evaluation_runs khi hoàn thành.
    """
    if current_user.role not in ("admin",):
        raise HTTPException(status_code=403, detail="Chỉ admin mới được chạy đánh giá")

    # Lấy test cases
    stmt = select(TestCase)
    if payload.test_case_ids:
        stmt = stmt.where(TestCase.id.in_(payload.test_case_ids))
    if payload.procedure_group:
        stmt = stmt.where(TestCase.procedure_group == payload.procedure_group)
    if payload.level:
        stmt = stmt.where(TestCase.level == payload.level)
    stmt = stmt.limit(payload.max_questions)

    result = await db.execute(stmt)
    test_cases = result.scalars().all()

    if not test_cases:
        raise HTTPException(status_code=404, detail="Không có test cases. Thêm test cases trước.")

    # Tạo EvaluationRun record
    run_id = str(uuid.uuid4())
    run = EvaluationRun(
        id=run_id,
        total_questions=len(test_cases),
        notes=payload.notes or "Đang chạy...",
    )
    db.add(run)
    await db.commit()

    # Chuẩn bị test cases cho background task
    tc_dicts = [
        {
            "id": tc.id,
            "question": tc.question,
            "expected_answer": tc.expected_answer,
            "procedure_group": tc.procedure_group,
        }
        for tc in test_cases
    ]

    from backend.app.core.config import settings
    background_tasks.add_task(
        _run_evaluation_sync,
        run_id=run_id,
        test_cases=tc_dicts,
        db_url=settings.database_url,
        gemini_api_key=settings.gemini_api_key,
        qdrant_host=settings.qdrant_host,
        qdrant_port=settings.qdrant_port,
        qdrant_collection=settings.qdrant_collection_name,
        embedding_model_name=settings.embedding_model_name,
        gemini_model=settings.gemini_model,
        notes=payload.notes or "",
        use_ragas=payload.use_ragas,
        pipeline=getattr(req.app.state, "rag_pipeline", None),
    )

    return {
        "run_id": run_id,
        "total_questions": len(test_cases),
        "status": "running",
        "message": "Đang chạy đánh giá. Kiểm tra kết quả qua GET /evaluation/results/{run_id}",
    }


@router.get("/evaluation/results", response_model=list[EvaluationRunResponse])
async def list_evaluation_results(
    limit: int = 10,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Danh sách kết quả các lần đánh giá gần nhất."""
    stmt = select(EvaluationRun).order_by(EvaluationRun.run_date.desc()).limit(limit)
    result = await db.execute(stmt)
    runs = result.scalars().all()
    return [
        EvaluationRunResponse(
            id=r.id,
            run_date=r.run_date.isoformat(),
            faithfulness=r.faithfulness,
            answer_relevancy=r.answer_relevancy,
            context_precision=r.context_precision,
            context_recall=r.context_recall,
            total_questions=r.total_questions,
            passed_questions=r.passed_questions,
            notes=r.notes,
        )
        for r in runs
    ]


@router.get("/evaluation/results/{run_id}/cases")
async def list_evaluation_case_results(
    run_id: str,
    status: Optional[str] = None,
    page: int = 1,
    page_size: int = 100,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(EvaluationCaseResult).where(EvaluationCaseResult.run_id == run_id)
    if status:
        stmt = stmt.where(EvaluationCaseResult.manual_status == status)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = (
        await db.execute(
            stmt.order_by(EvaluationCaseResult.created_at.desc())
            .offset((max(page, 1) - 1) * min(max(page_size, 10), 200))
            .limit(min(max(page_size, 10), 200))
        )
    ).scalars().all()

    tc_ids = [r.test_case_id for r in rows if r.test_case_id]
    tc_map: dict[str, TestCase] = {}
    if tc_ids:
        tcs = (await db.execute(select(TestCase).where(TestCase.id.in_(tc_ids)))).scalars().all()
        tc_map = {t.id: t for t in tcs}

    return {
        "items": [
            {
                "id": row.id,
                "test_case_id": row.test_case_id,
                "question": row.question,
                "expected_answer": row.expected_answer,
                "actual_answer": row.actual_answer,
                "answer_similarity": row.answer_similarity,
                "grounding_score": row.grounding_score,
                "retrieved_contexts": row.retrieved_contexts or [],
                "auto_status": row.auto_status,
                "manual_status": row.manual_status,
                "manual_note": row.manual_note,
                "corrected_question": row.corrected_question,
                "corrected_answer": row.corrected_answer,
                "expert_knowledge_id": row.expert_knowledge_id,
                "source_doc": tc_map[row.test_case_id].source_doc if row.test_case_id in tc_map else None,
                "procedure_group": tc_map[row.test_case_id].procedure_group if row.test_case_id in tc_map else None,
            }
            for row in rows
        ],
        "total": total,
    }


@router.put("/evaluation/results/cases/{result_id}/review")
async def review_evaluation_case(
    result_id: str,
    payload: ManualReviewRequest,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Chỉ admin mới được chấm thủ công")
    row = await db.scalar(select(EvaluationCaseResult).where(EvaluationCaseResult.id == result_id))
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy kết quả")

    row.manual_status = payload.status
    row.manual_note = payload.note
    row.reviewed_by = str(current_user.id)
    row.reviewed_at = datetime.utcnow()

    final_question = (payload.corrected_question or "").strip() or row.question
    final_answer = (payload.corrected_answer or "").strip() or row.expected_answer
    if payload.corrected_question is not None and payload.corrected_question.strip():
        row.corrected_question = payload.corrected_question.strip()
    if payload.corrected_answer is not None and payload.corrected_answer.strip():
        row.corrected_answer = payload.corrected_answer.strip()

    tc = (
        await db.scalar(select(TestCase).where(TestCase.id == row.test_case_id))
        if row.test_case_id
        else None
    )
    resolved_source_doc = (
        payload.source_doc.strip()
        if payload.source_doc is not None
        else (tc.source_doc if tc else None)
    )

    if payload.update_test_case and tc is not None:
        tc.question = final_question
        tc.expected_answer = final_answer
        if payload.source_doc is not None:
            tc.source_doc = resolved_source_doc or None

    taught_ai = False
    synced_qdrant = False
    if payload.teach_ai:
        if len(final_question) < 5 or len(final_answer) < 5:
            raise HTTPException(
                status_code=400,
                detail="Câu hỏi và nội dung cải thiện phải có ít nhất 5 ký tự để AI học",
            )
        ek = None
        if row.expert_knowledge_id:
            ek = await db.scalar(
                select(ExpertKnowledge).where(ExpertKnowledge.id == row.expert_knowledge_id)
            )
        if ek is None and row.test_case_id:
            ek = await db.scalar(
                select(ExpertKnowledge).where(ExpertKnowledge.test_case_id == row.test_case_id)
            )
        if ek is None:
            ek = ExpertKnowledge(
                id=str(uuid.uuid4()),
                test_case_id=row.test_case_id,
                case_result_id=row.id,
                question=final_question,
                improved_answer=final_answer,
                source_doc=resolved_source_doc,
                procedure_group=tc.procedure_group if tc else None,
                expert_note=payload.note.strip() or None,
                is_active=True,
                created_by=str(current_user.id),
                updated_by=str(current_user.id),
            )
            db.add(ek)
        else:
            ek.case_result_id = row.id
            ek.question = final_question
            ek.improved_answer = final_answer
            ek.source_doc = resolved_source_doc
            ek.procedure_group = tc.procedure_group if tc else ek.procedure_group
            ek.expert_note = payload.note.strip() or ek.expert_note
            ek.is_active = True
            ek.updated_by = str(current_user.id)
            ek.updated_at = datetime.utcnow()

        await db.flush()
        synced_qdrant = await sync_expert_knowledge_record(
            ek, getattr(req.app.state, "rag_pipeline", None)
        )
        row.expert_knowledge_id = ek.id
        taught_ai = True

    await db.commit()
    return {
        "id": row.id,
        "manual_status": row.manual_status,
        "manual_note": row.manual_note,
        "corrected_question": row.corrected_question,
        "corrected_answer": row.corrected_answer,
        "expert_knowledge_id": row.expert_knowledge_id,
        "taught_ai": taught_ai,
        "synced_qdrant": synced_qdrant,
    }


# ─── Expert-Learned Knowledge Management Endpoints ────────────────

@router.get("/evaluation/expert-knowledge", response_model=list[ExpertKnowledgeResponse])
async def list_expert_knowledge(
    active_only: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Danh sách toàn bộ tri thức Hỏi–Đáp đã được chuyên gia điều chỉnh cho AI học."""
    stmt = select(ExpertKnowledge)
    if active_only:
        stmt = stmt.where(ExpertKnowledge.is_active == True)
    stmt = stmt.order_by(ExpertKnowledge.updated_at.desc())
    rows = (await db.execute(stmt)).scalars().all()
    return [_serialize_expert_knowledge(r) for r in rows]


@router.post("/evaluation/expert-knowledge", response_model=ExpertKnowledgeResponse, status_code=201)
async def create_expert_knowledge(
    payload: ExpertKnowledgeCreate,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Thêm trực tiếp một mục tri thức chuyên gia để AI học ngay lập tức."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Chỉ admin/chuyên gia mới được thêm tri thức AI")

    existing = None
    if payload.test_case_id:
        existing = await db.scalar(
            select(ExpertKnowledge).where(ExpertKnowledge.test_case_id == payload.test_case_id)
        )

    if existing is not None:
        existing.question = payload.question.strip()
        existing.improved_answer = payload.improved_answer.strip()
        existing.source_doc = (payload.source_doc or "").strip() or None
        existing.procedure_group = payload.procedure_group
        existing.expert_note = (payload.expert_note or "").strip() or None
        existing.is_active = payload.is_active
        existing.updated_by = str(current_user.id)
        existing.updated_at = datetime.utcnow()
        rec = existing
    else:
        rec = ExpertKnowledge(
            id=str(uuid.uuid4()),
            test_case_id=payload.test_case_id,
            case_result_id=payload.case_result_id,
            question=payload.question.strip(),
            improved_answer=payload.improved_answer.strip(),
            source_doc=(payload.source_doc or "").strip() or None,
            procedure_group=payload.procedure_group,
            expert_note=(payload.expert_note or "").strip() or None,
            is_active=payload.is_active,
            created_by=str(current_user.id),
            updated_by=str(current_user.id),
        )
        db.add(rec)

    await db.flush()
    await sync_expert_knowledge_record(rec, getattr(req.app.state, "rag_pipeline", None))
    await db.commit()
    await db.refresh(rec)
    return _serialize_expert_knowledge(rec)


@router.post("/evaluation/expert-knowledge/sync")
async def resync_expert_knowledge(
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Đồng bộ lại toàn bộ tri thức chuyên gia đang bật từ PostgreSQL sang Qdrant."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Chỉ admin mới được đồng bộ tri thức AI")
    synced = await sync_all_expert_knowledge(db, getattr(req.app.state, "rag_pipeline", None))
    await clear_rag_cache()
    return {"synced": synced, "message": f"Đã đồng bộ {synced} mục tri thức chuyên gia vào Qdrant."}


@router.put("/evaluation/expert-knowledge/{knowledge_id}", response_model=ExpertKnowledgeResponse)
async def update_expert_knowledge(
    knowledge_id: str,
    payload: ExpertKnowledgeUpdate,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Chỉnh sửa hoặc bật/tắt một mục tri thức AI đã học (đồng bộ Qdrant ngay)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Chỉ admin/chuyên gia mới được cập nhật tri thức AI")

    rec = await db.scalar(select(ExpertKnowledge).where(ExpertKnowledge.id == knowledge_id))
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy mục tri thức chuyên gia")

    updates = payload.model_dump(exclude_unset=True)
    for field, value in updates.items():
        if isinstance(value, str):
            value = value.strip() or None if field in ("source_doc", "expert_note") else value.strip()
        setattr(rec, field, value)
    rec.updated_by = str(current_user.id)
    rec.updated_at = datetime.utcnow()

    await db.flush()
    await sync_expert_knowledge_record(rec, getattr(req.app.state, "rag_pipeline", None))
    await db.commit()
    await db.refresh(rec)
    return _serialize_expert_knowledge(rec)


@router.delete("/evaluation/expert-knowledge/{knowledge_id}", status_code=204)
async def delete_expert_knowledge(
    knowledge_id: str,
    req: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Xóa một mục tri thức chuyên gia khỏi DB và Qdrant (AI sẽ ngừng học mục này)."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Chỉ admin/chuyên gia mới được xóa tri thức AI")

    rec = await db.scalar(select(ExpertKnowledge).where(ExpertKnowledge.id == knowledge_id))
    if not rec:
        raise HTTPException(status_code=404, detail="Không tìm thấy mục tri thức chuyên gia")

    await db.execute(
        update(EvaluationCaseResult)
        .where(EvaluationCaseResult.expert_knowledge_id == knowledge_id)
        .values(expert_knowledge_id=None)
    )
    await db.delete(rec)
    await db.commit()
    await delete_expert_knowledge_from_qdrant(knowledge_id, getattr(req.app.state, "rag_pipeline", None))


@router.get("/evaluation/results/{run_id}", response_model=EvaluationRunResponse)
async def get_evaluation_result(
    run_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Chi tiết một lần đánh giá. Đặt sau route /cases để tránh bắt nhầm path."""
    run = await db.scalar(select(EvaluationRun).where(EvaluationRun.id == run_id))
    if not run:
        raise HTTPException(status_code=404, detail="Không tìm thấy evaluation run")
    return EvaluationRunResponse(
        id=run.id, run_date=run.run_date.isoformat(), faithfulness=run.faithfulness,
        answer_relevancy=run.answer_relevancy, context_precision=run.context_precision,
        context_recall=run.context_recall, total_questions=run.total_questions,
        passed_questions=run.passed_questions, notes=run.notes,
    )
