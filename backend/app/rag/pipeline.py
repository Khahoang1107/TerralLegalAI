"""
TerraLegalAI — RAG Pipeline (Core)
Orchestrates toàn bộ luồng: Retrieve → Rerank → Prompt → LLM → Response

Luồng:
1. Nhận câu hỏi từ user
2. Query expansion (tùy chọn)
3. Embed câu hỏi
4. Hybrid retrieval từ Qdrant
5. Rerank top results
6. Build prompt với context
7. Gọi LLM (GPT-4o)
8. Parse response + extract citations
9. Trả về answer + sources
"""
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Optional
from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

_STOP_WORDS = {
    "và", "là", "của", "cho", "có", "cần", "tôi", "bạn", "về", "ở", "được", "các", "một", "những",
    "thì", "khi", "nào", "bao", "nhiêu", "để", "theo", "với", "trong", "này", "đó", "không", "gì",
}


def _tokens(text: str) -> list[str]:
    """Stable Vietnamese-friendly tokens for lexical retrieval and evidence checks."""
    normalised = unicodedata.normalize("NFC", text or "").lower()
    return [token for token in re.findall(r"[\wđ]{2,}", normalised, flags=re.UNICODE) if token not in _STOP_WORDS]


def _normalize_question(text: str) -> str:
    """Normalize a Vietnamese question for exact/near-exact expert memory matching."""
    normalised = unicodedata.normalize("NFC", text or "").lower()
    cleaned = re.sub(r"[^\wđ\s]", " ", normalised, flags=re.UNICODE)
    return " ".join(cleaned.split())


@dataclass
class RetrievedChunk:
    """Chunk được retrieve từ vector store."""
    text: str
    score: float
    source_name: str
    article: str = ""
    clause: str = ""
    field_type: str = ""
    procedure_type: str = ""
    validity_status: str = "active"


@dataclass
class Citation:
    """Trích dẫn nguồn trong câu trả lời."""
    source_name: str
    article: str = ""
    clause: str = ""
    text_snippet: str = ""
    relevance_score: float = 0.0


@dataclass
class RAGResponse:
    """Kết quả đầy đủ từ RAG pipeline."""
    answer: str
    citations: list[Citation]
    retrieved_chunks: list[RetrievedChunk]
    confidence: float
    intent: str
    procedure_type: str
    latency_ms: int = 0
    is_fallback: bool = False  # True nếu không tìm được thông tin


# ─── System Prompt ────────────────────────────────────────────────
SYSTEM_PROMPT = """Bạn là TerraLegal AI — trợ lý tư vấn thủ tục đất đai tại tỉnh Vĩnh Long, Việt Nam.

NHIỆM VỤ của bạn:
- Trả lời câu hỏi của người dân về thủ tục đất đai dựa CHÍNH XÁC vào tài liệu được cung cấp
- Sử dụng ngôn ngữ đơn giản, dễ hiểu, thân thiện (như giải thích cho người dân bình thường)
- Tổng hợp đầy đủ nội dung cần thiết vào phần trả lời chính; không bắt người dùng phải mở trích dẫn mới hiểu được câu trả lời

QUY TẮC bắt buộc:
1. CHỈ trả lời dựa trên nội dung trong phần [TRI THỨC CHUẨN DO CHUYÊN GIA PHÁP LÝ HIỆU CHỈNH] (nếu có — luôn ưu tiên cao nhất) và phần [TÀI LIỆU THAM KHẢO] bên dưới
2. KHÔNG bịa hoặc suy đoán thông tin không có trong tài liệu
3. Nếu không tìm thấy thông tin: nói rõ "Tôi chưa tìm thấy thông tin này trong tài liệu hiện có"
4. KHÔNG ghi nguồn chen giữa câu trả lời. Hệ thống giao diện sẽ tự hiển thị các nguồn tham khảo ở cuối câu trả lời
5. Khi liệt kê hồ sơ/giấy tờ: dùng danh sách số thứ tự rõ ràng và liệt kê đầy đủ các mục tìm thấy trong tài liệu
6. Diễn giải lại bằng lời của bạn, không chép nguyên văn các đoạn dài từ tài liệu (ngoại trừ khi có tri thức chuyên gia hiệu chỉnh thì phải giữ đầy đủ các ý chính, số liệu và quy định chuyên gia đã chuẩn hóa)

PHONG CÁCH trả lời:
- Bắt đầu bằng câu trả lời trực tiếp
- Sau đó mới đưa chi tiết (trình tự, hồ sơ, thời hạn...)
- Trả lời thành một nội dung hoàn chỉnh, không rút gọn vì đã có khung trích dẫn bên dưới
- Kết thúc bằng gợi ý liên hệ nếu cần hỗ trợ thêm"""


FALLBACK_RESPONSE = """Xin lỗi, tôi chưa tìm thấy thông tin chính xác về câu hỏi của bạn trong cơ sở dữ liệu hiện tại.

👉 Bạn có thể:
- **Liên hệ trực tiếp**: Văn phòng Đăng ký Đất đai tỉnh Vĩnh Long
- **Đặt câu hỏi theo cách khác**: Ví dụ, cho biết rõ hơn bạn muốn làm thủ tục gì (chuyển nhượng, tặng cho, cấp đổi sổ...)
- **Tra cứu trực tuyến**: Cổng dịch vụ công tỉnh Vĩnh Long

Tôi có thể giúp bạn về các thủ tục: **chuyển nhượng đất**, **tặng cho đất**, và **cấp đổi Giấy chứng nhận**."""


class RAGPipeline:
    """
    RAG Pipeline chính của TerraLegalAI.
    
    Usage:
        pipeline = RAGPipeline(vector_store, embedding_model, openai_client)
        response = pipeline.query("Sang tên sổ đỏ cần giấy tờ gì?")
    """

    def __init__(
        self,
        vector_store,
        embedding_model,
        gemini_client: genai.Client,
        gemini_model: str = "gemini-1.5-flash",
        top_k: int = 10,
        reranker_top_k: int = 3,
        reranker_model_name: str = "BAAI/bge-reranker-v2-m3",
        reranker_enabled: bool = False,
        similarity_threshold: float = 0.65,
        temperature: float = 0.1,
        max_tokens: int = 2048,
        rrf_k: int = 60,
        fusion_method: str = "rrf",
    ):
        self.vector_store = vector_store
        self.embedding_model = embedding_model
        self.gemini_client = gemini_client
        self.gemini_model = gemini_model
        self.top_k = top_k
        self.reranker_top_k = reranker_top_k
        self.reranker_model_name = reranker_model_name
        self.reranker_enabled = reranker_enabled
        self.similarity_threshold = similarity_threshold
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.rrf_k = rrf_k
        self.fusion_method = fusion_method
        self._cross_encoder = None
        self._cross_encoder_failed = False
        self._lexical_cache: dict[str, tuple[float, object, list[dict], list[list[str]]]] = {}
        self._expert_cache: Optional[tuple[float, list[dict]]] = None

    def invalidate_caches(self) -> None:
        """Clear in-memory lexical and expert knowledge caches after updates."""
        self._lexical_cache.clear()
        self._expert_cache = None
        logger.info("🧹 Invalidated RAG pipeline lexical & expert knowledge caches")

    def query(
        self,
        question: str,
        procedure_filter: Optional[str] = None,
        chat_history: Optional[list[dict]] = None,
        on_token: Optional[Callable[[str], None]] = None,
    ) -> RAGResponse:
        """
        Thực hiện toàn bộ RAG pipeline cho một câu hỏi.
        
        Args:
            question: Câu hỏi của người dùng
            procedure_filter: Filter theo thủ tục ("chuyen_nhuong" / "cap_doi")
            chat_history: Lịch sử hội thoại [{"role": "user/assistant", "content": "..."}]
            
        Returns:
            RAGResponse với answer, citations, confidence
        """
        start_time = time.time()
        stage_started = time.perf_counter()

        logger.info(f"🔍 Query: {question[:100]}...")

        # ── Step 1: Detect intent & expand query ─────────────────────
        intent = self._detect_intent(question)
        expanded_query = self._expand_query(question)

        # ── Step 2: Embed query ───────────────────────────────────────
        query_vector = self.embedding_model.encode_single(expanded_query)
        embedding_ms = int((time.perf_counter() - stage_started) * 1000)
        stage_started = time.perf_counter()

        # ── Step 3: Retrieve ──────────────────────────────────────────
        search_proc_type = procedure_filter
        if procedure_filter in ["chuyen_nhuong", "tang_cho"]:
            search_proc_type = [procedure_filter, "dang_ky_bien_dong"]

        vector_results = self.vector_store.search(
            query_vector=query_vector,
            # Retrieve a broader semantic candidate set before hybrid fusion.
            top_k=max(self.top_k * 3, self.reranker_top_k * 4),
            procedure_type=search_proc_type,
            score_threshold=self.similarity_threshold,
        )

        raw_results = self._hybrid_retrieve(
            question=expanded_query,
            vector_results=vector_results,
            procedure_type=search_proc_type,
            top_k=self.top_k,
        )
        retrieval_ms = int((time.perf_counter() - stage_started) * 1000)
        stage_started = time.perf_counter()

        retrieved_chunks = [
            RetrievedChunk(
                text=r["text"],
                score=r["score"],
                source_name=r["source_name"],
                article=r["article"],
                clause=r["clause"],
                field_type=r["field_type"],
                procedure_type=r["procedure_type"],
                validity_status=r.get("validity_status", "active"),
            )
            for r in raw_results
        ]

        # ── Step 3b: Retrieve Expert-Verified Knowledge (Human-in-the-Loop) ──
        expert_records = self._retrieve_expert_knowledge(
            question=question,
            expanded_query=expanded_query,
            expanded_query_vector=query_vector,
        )
        expert_chunks = [
            RetrievedChunk(
                text=r["text"],
                score=r["score"],
                source_name=r["source_name"],
                article=r.get("article", "Chuyên gia hiệu chỉnh"),
                clause=r.get("clause", ""),
                field_type="expert_verified",
                procedure_type=r.get("procedure_type", "all"),
                validity_status="Còn hiệu lực",
            )
            for r in expert_records
        ]

        # ── Step 4: Kiểm tra nếu không tìm thấy gì ───────────────────
        if not retrieved_chunks and not expert_chunks:
            logger.warning(f"Không tìm thấy chunk nào cho query: {question}")
            return RAGResponse(
                answer=FALLBACK_RESPONSE,
                citations=[],
                retrieved_chunks=[],
                confidence=0.0,
                intent=intent,
                procedure_type=procedure_filter or "unknown",
                latency_ms=int((time.time() - start_time) * 1000),
                is_fallback=True,
            )

        # ── Step 5: Rerank (simple score-based, upgrade sang cross-encoder sau) ──
        legal_top_chunks = self._rerank(question, retrieved_chunks) if retrieved_chunks else []
        top_chunks = expert_chunks + legal_top_chunks
        rerank_ms = int((time.perf_counter() - stage_started) * 1000)
        stage_started = time.perf_counter()

        # ── Step 6: Build context + prompt ───────────────────────────
        context_text = self._build_context(legal_top_chunks) if legal_top_chunks else ""
        expert_context = self._build_expert_context(expert_records) if expert_records else ""
        messages = self._build_messages(
            question=question,
            context=context_text,
            chat_history=chat_history or [],
            expert_context=expert_context,
        )

        # ── Step 7: Call LLM ──────────────────────────────────────────
        # Gemini is an external dependency. A transient timeout/quota/network
        # failure must not turn a successful legal search into HTTP 500.
        first_token_ms: Optional[int] = None

        def emit_token(piece: str) -> None:
            nonlocal first_token_ms
            if first_token_ms is None:
                first_token_ms = int((time.time() - start_time) * 1000)
                logger.info("⚡ First streamed token in %sms", first_token_ms)
            if on_token is not None:
                on_token(piece)

        try:
            llm_response = self._call_llm(
                messages,
                on_token=emit_token if on_token is not None else None,
            )
        except Exception as exc:
            logger.error("LLM generation failed; returning retrieved legal context: %s", exc, exc_info=True)
            citations = self._extract_citations(top_chunks, "")
            excerpts = "\n\n".join(
                f"• {chunk.text.strip()[:900]}"
                for chunk in top_chunks[:2]
                if chunk.text.strip()
            )
            answer = (
                "Hệ thống đã tìm được tài liệu liên quan nhưng dịch vụ AI đang tạm thời "
                "không thể diễn giải câu trả lời. Nội dung tham khảo gần nhất là:\n\n"
                f"{excerpts}\n\n"
                "Bạn có thể gửi lại câu hỏi sau ít phút; các nguồn đối chiếu vẫn được hiển thị bên dưới."
            )
            latency_ms = int((time.time() - start_time) * 1000)
            return RAGResponse(
                answer=answer,
                citations=citations,
                retrieved_chunks=top_chunks,
                confidence=0.0,
                intent=intent,
                procedure_type=procedure_filter or self._detect_procedure(top_chunks),
                latency_ms=latency_ms,
                is_fallback=True,
            )
        llm_ms = int((time.perf_counter() - stage_started) * 1000)

        # ── Step 8: Parse citations ───────────────────────────────────
        citations = self._extract_citations(top_chunks, llm_response)
        confidence = self._calculate_confidence(top_chunks, llm_response, citations)

        latency_ms = int((time.time() - start_time) * 1000)
        logger.info(
            "✅ Query done in %sms | ttft=%s | embed=%sms retrieve=%sms rerank=%sms llm=%sms | confidence=%.2f",
            latency_ms,
            f"{first_token_ms}ms" if first_token_ms is not None else "n/a",
            embedding_ms,
            retrieval_ms,
            rerank_ms,
            llm_ms,
            confidence,
        )

        is_not_found = self._is_not_found_answer(llm_response)
        is_fallback_resp = bool(confidence <= 0.55 and is_not_found)

        return RAGResponse(
            answer=llm_response,
            citations=citations,
            retrieved_chunks=top_chunks,
            confidence=confidence,
            intent=intent,
            procedure_type=procedure_filter or self._detect_procedure(top_chunks),
            latency_ms=latency_ms,
            is_fallback=is_fallback_resp,
        )

    @staticmethod
    def _is_not_found_answer(answer: str) -> bool:
        """Detect when the LLM explicitly states it could not find the requested info in the corpus."""
        low = (answer or "").lower()
        markers = (
            "chưa tìm thấy thông tin",
            "không tìm thấy thông tin",
            "không có thông tin",
            "chưa có thông tin",
            "chưa có dữ liệu",
            "không nằm trong phạm vi",
            "không được quy định trong tài liệu",
            "không có hướng dẫn chi tiết",
            "chưa có hướng dẫn chi tiết",
            "tài liệu hiện có không đề cập",
            "không tìm thấy quy định",
        )
        return any(m in low for m in markers)

    # ─── Intent Classifier (LLM-based) ──────────────────────────────────────
    _INTENT_CLASSIFIER_PROMPT = """Bạn là chuyên gia phân tích câu hỏi về thủ tục hành chính đất đai Việt Nam.

Phân loại câu hỏi sau vào đúng một trong các nhóm:
- hoi_ho_so: Hỏi về giấy tờ, hồ sơ, thành phần hồ sơ cần chuẩn bị
- hoi_trinh_tu: Hỏi về quy trình, các bước thực hiện, trình tự
- hoi_thoi_han: Hỏi về thời gian giải quyết, bao nhiêu ngày
- hoi_le_phi: Hỏi về lệ phí, chi phí, tiền thuế, phí trước bạ
- hoi_co_quan: Hỏi về nơi nộp hồ sơ, cơ quan thực hiện
- hoi_dieu_kien: Hỏi về điều kiện, yêu cầu, có được phép không
- hoi_mau_don: Hỏi về mẫu đơn, tờ khai, biểu mẫu
- general: Câu hỏi chung về thủ tục đất đai

Câu hỏi: "{question}"

Chỉ trả về TÊN NHÓM (không giải thích), ví dụ: hoi_ho_so"""

    # ─── Query Rewriter (LLM-based) ──────────────────────────────────────────
    _QUERY_REWRITE_PROMPT = """Bạn là chuyên gia pháp lý đất đai Việt Nam. Nhiệm vụ: viết lại câu hỏi của người dân thành ngôn ngữ văn bản pháp luật để tìm kiếm tài liệu hiệu quả hơn.

Quy tắc:
- Thay thế từ thông thường bằng thuật ngữ pháp lý chính xác
- Thêm tên thủ tục hành chính chuẩn nếu xác định được
- Giữ nguyên ý nghĩa gốc, không thêm thông tin mới
- Trả về DUY NHẤT câu đã viết lại, không giải thích

Ví dụ:
- "cha mẹ tặng đất cho con" → "tặng cho quyền sử dụng đất đăng ký biến động thành phần hồ sơ trình tự"
- "bán nhà sang tên" → "chuyển nhượng quyền sử dụng đất tài sản gắn liền đăng ký biến động"
- "đổi sổ đỏ cũ" → "cấp đổi giấy chứng nhận quyền sử dụng đất thủ tục trình tự hồ sơ"
- "thừa kế đất cha mẹ để lại" → "đăng ký biến động thừa kế quyền sử dụng đất thành phần hồ sơ"
- "mất sổ đỏ làm lại" → "cấp lại giấy chứng nhận quyền sử dụng đất trường hợp bị mất"

Câu hỏi gốc: "{question}"

Câu hỏi đã viết lại:"""

    def _detect_intent(self, question: str) -> str:
        """
        Nhận dạng ý định câu hỏi bằng LLM (fast call).
        Fallback về heuristic nếu LLM thất bại.
        """
        # Heuristic fast-path (không tốn API call cho câu rõ ràng)
        q = question.lower()
        fast_map = {
            "hoi_ho_so": ["hồ sơ", "giấy tờ", "cần gì", "cần có gì", "chuẩn bị", "nộp gì"],
            "hoi_trinh_tu": ["trình tự", "các bước", "làm thế nào", "thủ tục", "làm sao", "quy trình"],
            "hoi_thoi_han": ["mất bao lâu", "bao nhiêu ngày", "thời hạn", "thời gian giải quyết"],
            "hoi_le_phi": ["lệ phí", "phí trước bạ", "thuế", "chi phí", "tốn bao nhiêu", "mất tiền"],
            "hoi_co_quan": ["nộp ở đâu", "nộp tại đâu", "văn phòng đăng ký", "trung tâm hành chính"],
            "hoi_dieu_kien": ["điều kiện", "yêu cầu", "có được không", "được phép không"],
            "hoi_mau_don": ["mẫu đơn", "mẫu số", "tờ khai", "biểu mẫu", "đơn đăng ký"],
        }
        for intent, keywords in fast_map.items():
            if any(kw in q for kw in keywords):
                return intent

        # LLM call cho câu hỏi không rõ ràng
        try:
            prompt = self._INTENT_CLASSIFIER_PROMPT.format(question=question)
            response = self.gemini_client.models.generate_content(
                model=self.gemini_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    max_output_tokens=20,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            intent = (response.text or "").strip().lower()
            valid_intents = {"hoi_ho_so", "hoi_trinh_tu", "hoi_thoi_han", "hoi_le_phi",
                            "hoi_co_quan", "hoi_dieu_kien", "hoi_mau_don", "general"}
            return intent if intent in valid_intents else "general"
        except Exception as exc:
            logger.debug("Intent classifier LLM failed, using 'general': %s", exc)
            return "general"

    def _expand_query(self, question: str) -> str:
        """
        Query Rewriting bằng LLM: chuyển ngôn ngữ thông thường → thuật ngữ pháp lý.
        Fallback về bản gốc nếu LLM thất bại.
        """
        # Fast-path: nếu câu đã dùng thuật ngữ pháp lý → không cần rewrite
        legal_terms = [
            "quyền sử dụng đất", "đăng ký biến động", "giấy chứng nhận",
            "thành phần hồ sơ", "trình tự thực hiện", "nghị định", "thông tư",
        ]
        if any(term in question.lower() for term in legal_terms):
            return question

        # LLM Query Rewriting
        try:
            prompt = self._QUERY_REWRITE_PROMPT.format(question=question)
            response = self.gemini_client.models.generate_content(
                model=self.gemini_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    max_output_tokens=120,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            rewritten = (response.text or "").strip()
            if rewritten and len(rewritten) > 5:
                logger.info("🔄 Query rewritten: '%s' → '%s'", question[:60], rewritten[:80])
                # Nối cả câu gốc lẫn câu rewritten để không mất context
                return f"{question} {rewritten}"
        except Exception as exc:
            logger.debug("Query rewriting LLM failed, using original: %s", exc)

        return question

    def _rerank(
        self,
        question: str,
        chunks: list[RetrievedChunk],
        top_k: int = None,
    ) -> list[RetrievedChunk]:
        """Rerank hybrid candidates with a cross-encoder when available."""
        top_k = top_k or self.reranker_top_k
        if self.reranker_enabled and not self._cross_encoder_failed:
            try:
                if self._cross_encoder is None:
                    from sentence_transformers import CrossEncoder
                    self._cross_encoder = CrossEncoder(self.reranker_model_name, max_length=512)
                scores = self._cross_encoder.predict([(question, chunk.text) for chunk in chunks])
                low, high = min(scores), max(scores)
                span = high - low
                for chunk, score in zip(chunks, scores):
                    cross_score = (float(score) - low) / span if span else 1.0
                    # Keep a small hybrid prior for tied or short passages.
                    chunk.score = 0.80 * cross_score + 0.20 * chunk.score
            except Exception as exc:
                self._cross_encoder_failed = True
                logger.warning("Cross-encoder reranker unavailable; using hybrid retrieval score: %s", exc)
        return sorted(chunks, key=lambda c: c.score, reverse=True)[:top_k]

    @staticmethod
    def _chunk_key(chunk: dict) -> tuple:
        # chunk_id is stable across dense and lexical retrieval.  Fall back to
        # the source/index pair for older Qdrant payloads created before the
        # identifier was returned by VectorStore.
        chunk_id = chunk.get("chunk_id")
        if chunk_id:
            return ("chunk_id", str(chunk_id))
        return ("legacy", chunk.get("source_file", ""), chunk.get("chunk_index", 0))

    def _lexical_candidates(self, question: str, procedure_type, top_k: int) -> list[dict]:
        """BM25 retrieval over Qdrant payloads; cache is short to allow re-indexing."""
        cache_key = ",".join(procedure_type) if isinstance(procedure_type, list) else (procedure_type or "all")
        now = time.time()
        cached = self._lexical_cache.get(cache_key)
        # Building BM25 requires scrolling every indexed chunk from Qdrant.
        # Keep it hot for an hour; application restart/re-index naturally
        # refreshes it, while avoiding a rebuild every few chat requests.
        if not cached or now - cached[0] > 3600:
            try:
                from rank_bm25 import BM25Okapi
                documents = self.vector_store.scroll_chunks(procedure_type=procedure_type)
                tokenized = [_tokens(f"{d.get('source_name', '')} {d.get('article', '')} {d.get('text', '')}") for d in documents]
                cached = (now, BM25Okapi(tokenized), documents, tokenized)
                self._lexical_cache[cache_key] = cached
            except Exception as exc:
                logger.warning("Lexical retrieval unavailable; semantic retrieval only: %s", exc)
                return []
        _, bm25, documents, _ = cached
        query_tokens = _tokens(question)
        if not query_tokens or not documents:
            return []
        scores = bm25.get_scores(query_tokens)
        # BM25's IDF is zero for a one-document/same-term corpus. A small
        # deterministic overlap fallback keeps exact legal identifiers usable.
        if max((float(score) for score in scores), default=0.0) <= 0:
            query_terms = set(query_tokens)
            scores = [len(query_terms & set(tokens)) / len(query_terms) for tokens in cached[3]]
        ranked = sorted(range(len(documents)), key=lambda index: scores[index], reverse=True)[:top_k]
        best = max((float(scores[index]) for index in ranked), default=0.0)
        return [{**documents[index], "lexical_score": float(scores[index]) / best if best > 0 else 0.0} for index in ranked if scores[index] > 0]

    def _hybrid_retrieve(self, question: str, vector_results: list[dict], procedure_type, top_k: int) -> list[dict]:
        """
        Fuse dense (vector) and lexical (BM25) rankings.
        Supports Reciprocal Rank Fusion (RRF, Cormack et al. 2009) and weighted score fusion.
        """
        lexical_results = self._lexical_candidates(question, procedure_type, max(self.top_k * 3, 20))
        merged: dict[tuple, dict] = {}

        if self.fusion_method == "rrf":
            # ── Reciprocal Rank Fusion (RRF) ─────────────────────────
            # Formula: RRF(d) = sum(1 / (k + rank_i(d)))
            k_rrf = self.rrf_k

            # 1. Add dense candidates with dense rank
            for rank, item in enumerate(vector_results, start=1):
                key = self._chunk_key(item)
                merged[key] = {
                    **item,
                    "rrf_score": 1.0 / (k_rrf + rank),
                    "dense_rank": rank,
                    "lexical_rank": None,
                }

            # 2. Add or fuse lexical candidates with lexical rank
            for rank, item in enumerate(lexical_results, start=1):
                key = self._chunk_key(item)
                if key in merged:
                    merged[key]["rrf_score"] += 1.0 / (k_rrf + rank)
                    merged[key]["lexical_rank"] = rank
                else:
                    merged[key] = {
                        **item,
                        "rrf_score": 1.0 / (k_rrf + rank),
                        "dense_rank": None,
                        "lexical_rank": rank,
                    }

            for item in merged.values():
                # Raw RRF is intentionally tiny (for k=60, at most ~0.033).
                # Downstream confidence and citation relevance expect a
                # comparable 0..1 retrieval score, so normalize against the
                # theoretical best result: rank 1 in both input rankings.
                max_rrf_score = 2.0 / (k_rrf + 1)
                item["score"] = min(1.0, item["rrf_score"] / max_rrf_score)

        else:
            # ── Fallback: Weighted linear score fusion (Ablation baseline) ──
            max_vector = max((float(item.get("score", 0)) for item in vector_results), default=0.0)
            for item in vector_results:
                merged[self._chunk_key(item)] = {
                    **item,
                    "semantic_score": float(item.get("score", 0)) / max_vector if max_vector else 0.0,
                    "lexical_score": 0.0,
                }
            for item in lexical_results:
                key = self._chunk_key(item)
                current = merged.get(key, {**item, "semantic_score": 0.0})
                current["lexical_score"] = item.get("lexical_score", 0.0)
                merged[key] = current
            for item in merged.values():
                item["score"] = 0.65 * item.get("semantic_score", 0.0) + 0.35 * item.get("lexical_score", 0.0)

        return sorted(merged.values(), key=lambda item: item["score"], reverse=True)[:max(top_k, self.reranker_top_k)]

    def _load_expert_records(self) -> list[dict]:
        """Load cached expert-verified Q&A records from Qdrant (short TTL, invalidated on edit)."""
        if not hasattr(self.vector_store, "scroll_expert_knowledge"):
            return []
        now = time.time()
        if self._expert_cache is not None and now - self._expert_cache[0] < 600:
            return self._expert_cache[1]
        try:
            records = self.vector_store.scroll_expert_knowledge()
            if not isinstance(records, list):
                return []
            self._expert_cache = (now, records)
            return records
        except Exception as exc:
            logger.debug("Expert knowledge scroll unavailable: %s", exc)
            return []

    def _retrieve_expert_knowledge(
        self,
        question: str,
        expanded_query: str,
        expanded_query_vector: list[float],
        top_k: int = 2,
    ) -> list[dict]:
        """
        Truy xuất tri thức đã được chuyên gia pháp lý hiệu chỉnh.
        Kết hợp:
          1) Khớp câu hỏi chuẩn hóa (exact / high Jaccard overlap) -> ưu tiên tuyệt đối
          2) Khớp ngữ nghĩa dense vector (Qdrant expert_knowledge) + kiểm tra chồng lấp từ khóa
             để tránh false positive trên câu hỏi không liên quan.
        """
        if not hasattr(self.vector_store, "search_expert_knowledge"):
            return []

        cached_records = self._load_expert_records()
        # Allow direct vector-store mocking in unit tests even when scroll returns empty
        has_search_fn = callable(getattr(self.vector_store, "search_expert_knowledge", None))
        if not cached_records and not has_search_fn:
            return []

        norm_q = _normalize_question(question)
        q_tokens = set(_tokens(question))
        candidates: dict[str, dict] = {}

        # 1. Exact & question-level lexical match over cached expert records
        for rec in cached_records:
            rec_id = rec.get("expert_id") or rec.get("chunk_id") or rec.get("question", "")
            rec_norm_q = _normalize_question(rec.get("question", ""))
            rec_q_tokens = set(_tokens(rec.get("question", "")))
            if not rec_id:
                continue

            if norm_q and rec_norm_q and norm_q == rec_norm_q:
                candidates[rec_id] = {**rec, "score": 1.0, "match_tier": "exact"}
                continue

            if q_tokens and rec_q_tokens:
                shared_q = len(q_tokens & rec_q_tokens)
                jaccard = shared_q / len(q_tokens | rec_q_tokens)
                containment = shared_q / min(len(q_tokens), len(rec_q_tokens))
                if jaccard >= 0.65 or (containment >= 0.85 and shared_q >= 3):
                    score = round(min(0.98, 0.88 + 0.10 * jaccard), 4)
                    candidates[rec_id] = {**rec, "score": score, "match_tier": "direct"}

        # 2. Semantic dense search in Qdrant expert_knowledge collection
        raw_vector = expanded_query_vector
        if cached_records and expanded_query != question:
            try:
                raw_vector = self.embedding_model.encode_single(question)
            except Exception:
                raw_vector = expanded_query_vector

        dense_hits: list[dict] = []
        try:
            res = self.vector_store.search_expert_knowledge(
                query_vector=raw_vector,
                top_k=3,
                score_threshold=0.72,
            )
            if isinstance(res, list):
                dense_hits = res
        except Exception as exc:
            logger.debug("Expert knowledge dense search skipped: %s", exc)

        for hit in dense_hits:
            rec_id = hit.get("expert_id") or hit.get("chunk_id") or hit.get("question", "")
            if not rec_id:
                continue
            dense_score = float(hit.get("score", 0.0))
            rec_norm_q = _normalize_question(hit.get("question", ""))
            rec_all_tokens = set(_tokens(f"{hit.get('question', '')} {hit.get('improved_answer', '')}"))
            shared_all = len(q_tokens & rec_all_tokens) if q_tokens else 0
            overlap_ratio = (shared_all / len(q_tokens)) if q_tokens else 0.0

            if norm_q and rec_norm_q and norm_q == rec_norm_q:
                tier = "exact"
                final_score = 1.0
            elif dense_score >= 0.87:
                tier = "direct"
                final_score = dense_score
            elif dense_score >= 0.78 and shared_all >= 2 and overlap_ratio >= 0.25:
                tier = "related"
                final_score = dense_score
            else:
                continue

            existing = candidates.get(rec_id)
            if existing is None or final_score > existing.get("score", 0.0):
                candidates[rec_id] = {**hit, "score": final_score, "match_tier": tier}

        if not candidates:
            return []

        ranked = sorted(candidates.values(), key=lambda x: x.get("score", 0.0), reverse=True)[:top_k]
        logger.info(
            "🧠 Matched %s expert-verified knowledge item(s) for query '%s' (top_tier=%s, top_score=%.3f)",
            len(ranked),
            question[:60],
            ranked[0].get("match_tier"),
            ranked[0].get("score", 0.0),
        )
        return ranked

    def _build_expert_context(self, expert_records: list[dict]) -> str:
        """Format matched expert-improved Q&A entries as high-priority prompt guidance."""
        parts = []
        for i, rec in enumerate(expert_records, 1):
            tier_label = (
                "KHỚP TRỰC TIẾP CÂU HỎI"
                if rec.get("match_tier") in ("exact", "direct")
                else "NỘI DUNG LIÊN QUAN ĐÃ HIỆU CHỈNH"
            )
            block = [
                f"--- Tri thức Chuyên gia #{i} [{tier_label}] ---",
                f"Câu hỏi đã hiệu chỉnh: {rec.get('question', '')}",
                f"Đáp án chuẩn do chuyên gia điều chỉnh: {rec.get('improved_answer', '')}",
            ]
            if rec.get("source_doc"):
                block.append(f"Căn cứ pháp lý chuyên gia chỉ định: {rec['source_doc']}")
            if rec.get("expert_note"):
                block.append(f"Lưu ý của chuyên gia khi trả lời: {rec['expert_note']}")
            parts.append("\n".join(block))
        return "\n\n".join(parts)

    def _build_context(self, chunks: list[RetrievedChunk]) -> str:
        """Ghép chunks thành context block cho prompt."""
        parts = []
        for i, chunk in enumerate(chunks, 1):
            source_ref = f"[{chunk.source_name}"
            if chunk.article:
                source_ref += f", {chunk.article}"
            if chunk.clause:
                source_ref += f", {chunk.clause}"
            status_label = {
                "active": "Còn hiệu lực",
                "amended": "Đã sửa đổi một phần",
                "superseded": "Đã bị thay thế",
                "repealed": "Hết hiệu lực",
            }.get(chunk.validity_status, chunk.validity_status or "Còn hiệu lực")
            source_ref += f" — {status_label}]"
            parts.append(f"--- Tài liệu {i} {source_ref} ---\n{chunk.text}")
        return "\n\n".join(parts)

    def _build_messages(
        self,
        question: str,
        context: str,
        chat_history: list[dict],
        expert_context: str = "",
    ) -> list[dict]:
        """Build message list cho LLM API."""
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]

        # Thêm lịch sử hội thoại (tối đa 6 tin nhắn gần nhất)
        if chat_history:
            messages.extend(chat_history[-6:])

        sections: list[str] = []
        if expert_context:
            sections.append(
                "[TRI THỨC CHUẨN DO CHUYÊN GIA PHÁP LÝ HIỆU CHỈNH — ƯU TIÊN CAO NHẤT]\n"
                f"{expert_context}"
            )
        if context:
            sections.append(f"[TÀI LIỆU THAM KHẢO]\n{context}")

        expert_rules = ""
        if expert_context:
            expert_rules = (
                "\nQUY TẮC ƯU TIÊN TRI THỨC CHUYÊN GIA:\n"
                "- Hệ thống đã có nội dung được Chuyên gia pháp lý trực tiếp cải thiện và phê duyệt ở trên.\n"
                "- Nếu câu hỏi của người dân trùng khớp hoặc cùng nội dung với câu hỏi đã hiệu chỉnh: "
                "BẮT BUỘC trả lời bám sát đầy đủ nội dung, số liệu, quy định và định hướng mà chuyên gia đã điều chỉnh; "
                "không được trả lời trái ngược hoặc bỏ sót điểm chuyên gia đã sửa.\n"
                "- Nếu câu hỏi liên quan một phần: LUÔN ưu tiên nội dung chuyên gia đã điều chỉnh cho phần liên quan, "
                "đồng thời kết hợp bổ sung chi tiết từ [TÀI LIỆU THAM KHẢO].\n"
            )

        user_content = f"""{chr(10).join(sections)}

[CÂU HỎI CỦA NGƯỜI DÂN]
{question}
{expert_rules}
Hãy trả lời câu hỏi trên dựa vào nội dung đã cung cấp.
Nếu một nguồn được đánh dấu “Đã sửa đổi bổ sung” hoặc “Đã sửa đổi một phần”, không được khẳng định riêng
nội dung của nguồn đó còn nguyên hiệu lực; phải ưu tiên văn bản mới hơn trong
context và nêu rõ cần đối chiếu văn bản sửa đổi khi phạm vi sửa đổi chưa rõ.
Yêu cầu quan trọng: viết đầy đủ nội dung trả lời trong phần chính, không ghi nguồn chen giữa câu trả lời, không yêu cầu người dùng bấm mở trích dẫn để xem tiếp nội dung.
Hãy tóm tắt và diễn giải lại nội dung pháp lý bằng lời dễ hiểu, tránh chép nguyên văn các đoạn dài trong tài liệu."""

        messages.append({"role": "user", "content": user_content})
        return messages

    def _call_llm(
        self,
        messages: list[dict],
        on_token: Optional[Callable[[str], None]] = None,
    ) -> str:
        """Gọi Gemini API và trả về text response."""
        system_instruction = ""
        gemini_contents = []
        
        for msg in messages:
            if msg["role"] == "system":
                system_instruction = msg["content"]
            elif msg["role"] == "user":
                gemini_contents.append(types.Content(role="user", parts=[types.Part.from_text(text=msg["content"])]))
            elif msg["role"] == "assistant":
                gemini_contents.append(types.Content(role="model", parts=[types.Part.from_text(text=msg["content"])]))

        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=self.temperature,
            max_output_tokens=self.max_tokens,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
        )
        
        if on_token is not None:
            pieces: list[str] = []
            finish_reason = None
            for chunk in self.gemini_client.models.generate_content_stream(
                model=self.gemini_model,
                contents=gemini_contents,
                config=config,
            ):
                piece = chunk.text or ""
                if piece:
                    pieces.append(piece)
                    on_token(piece)
                if getattr(chunk, "candidates", None):
                    finish_reason = getattr(chunk.candidates[0], "finish_reason", finish_reason)
            answer = "".join(pieces)
            logger.info("Gemini finish_reason=%s | response_chars=%s", finish_reason, len(answer))
            return answer

        response = self.gemini_client.models.generate_content(
            model=self.gemini_model,
            contents=gemini_contents,
            config=config,
        )
        finish_reason = None
        if getattr(response, "candidates", None):
            finish_reason = getattr(response.candidates[0], "finish_reason", None)
        logger.info("Gemini finish_reason=%s | response_chars=%s", finish_reason, len(response.text or ""))
        return response.text

    @staticmethod
    def _clean_legal_snippet(text: str) -> str:
        """Làm sạch các lỗi font chữ, OCR ligatures và rác bảng biểu trong đoạn trích pháp lý."""
        if not text:
            return ""
        import re

        # 0. Khắc phục lỗi gãy dòng do bảng OCR quét ngang trong QĐ 1467
        cleaned = re.sub(
            r"gửi người sử dụng\s+Văn phòng Đăng [^\n]*\s*Bước\s*2\s*đất để bổ sung hoàn chỉnh;?\s*Đất đai/Chi nhánh Văn làm việc",
            "gửi người sử dụng đất để bổ sung hoàn chỉnh.\n- Cơ quan thực hiện: Văn phòng Đăng ký Đất đai / Chi nhánh Văn phòng Đăng ký Đất đai (02 ngày làm việc)",
            text,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            r"Cập nhật cơ sở dữ liệu đất [^\n]*\|\s*Phòng Đăng ký Đất đai\s*\n\s*lập hồ sơ để Nhà nước quản lý\.\s*\n\s*phòng Đăng ký Đất đai làm việc",
            "Cập nhật cơ sở dữ liệu đất đai và lập hồ sơ để Nhà nước quản lý.\n- Cơ quan thực hiện: Văn phòng Đăng ký Đất đai / Chi nhánh Văn phòng Đăng ký Đất đai",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            r"Xác nhận\s*iãy chứng nhận đã cấp\s+Văn phòng Đăng ký\s+0[\.,]5\s*ngà\s*\n\s*Bước\s*4\s*\|\s*hoặc in giấy chứng nhận[^\n]*",
            "Bước 4: Xác nhận Giấy chứng nhận đã cấp hoặc in Giấy chứng nhận.\n- Cơ quan thực hiện: Văn phòng Đăng ký Đất đai / Chi nhánh Văn phòng Đăng ký Đất đai (0,5 ngày làm việc)",
            cleaned,
            flags=re.IGNORECASE,
        )

        # 1. Sửa lỗi OCR từ vựng tiếng Việt phổ biến
        cleaned = re.sub(r"[&§]\s*Ễy\s*đủ", "đầy đủ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"&Ễy", "đầy", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bỄy\s*đủ", "đầy đủ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"chưa\s*&[^\s]+\s*đủ", "chưa đầy đủ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"(?<=[a-zà-ỹA-ZÀ-Ỹ])iãy", " Giấy", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"iãy\s*chứng\s*nhận", "Giấy chứng nhận", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\biãy\b", "giấy", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bgiãy\b", "giấy", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"Đăng\s*Ối\b", "Đăng ký", cleaned)
        cleaned = re.sub(r"Đăng\s*ối\b", "Đăng ký", cleaned)
        cleaned = re.sub(r"0[\.,]5\s*ngà\b", "0,5 ngày", cleaned)
        cleaned = re.sub(r"\bngà\s+làm\s*việc", "ngày làm việc", cleaned)
        cleaned = re.sub(r"\bđất\s*đi\s*và\b", "đất đai và", cleaned)
        cleaned = re.sub(r"\bdất\s*đai\b", "đất đai", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bdât\s*dai\b", "đất đai", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bthửa\s*đắt\b", "thửa đất", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"Cấp\s*đồi", "Cấp đổi", cleaned)
        cleaned = re.sub(r"gắn\s*liên\b", "gắn liền", cleaned)
        cleaned = re.sub(r"Nghị\s*định\s*sô\b", "Nghị định số", cleaned)
        cleaned = re.sub(r"yêu\s*câu\b", "yêu cầu", cleaned)
        cleaned = re.sub(r"ghi\s*đây\s*đủ\b", "ghi đầy đủ", cleaned)
        cleaned = re.sub(r"quyen\s*sử\s*dung\b", "quyền sử dụng", cleaned)
        cleaned = re.sub(r"tải\s*sản\b", "tài sản", cleaned)
        cleaned = re.sub(r"đo\s*đạc\s*đề\b", "đo đạc để", cleaned)
        cleaned = re.sub(r"ffl[l1íiìỉĩị]*t\s*đai", "đất đai", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"ffl[l1íiìỉĩị]*t", "đất", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"fflấy", "giấy", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"[øo][1la]\s*đình", "gia đình", cleaned, flags=re.IGNORECASE)

        # 2. Dọn rác bảng và rác OCR
        cleaned = re.sub(r"[,;]?\s*\bm\s*[:;,]\s*", ", ", cleaned)
        cleaned = re.sub(r"\|\s*[,;]?\s*\??\s*[A-ZĐ0-9_]{2,8}\b", "", cleaned)
        cleaned = re.sub(r"\|\s*[,;?\s]+(?=\n|$)", "", cleaned)
        cleaned = re.sub(r"^[ \t]*[\\\/][ \t]*", "", cleaned, flags=re.MULTILINE)
        cleaned = re.sub(r"\bBước\s*(\d+)\s*[:\-|]?\s*", r"\nBước \1: ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*\|\s*", " - ", cleaned)
        cleaned = re.sub(r"[,;][,\s;]+", ", ", cleaned)

        # 3. Lọc bỏ từ mồ côi dòng đầu
        raw_lines = [l.strip() for l in cleaned.split("\n")]
        lines = []
        for l in raw_lines:
            if not l:
                continue
            if len(lines) == 0 and len(l.split()) <= 2 and not l.startswith(("Điều", "Mục", "Bước", "[", "(")):
                continue
            lines.append(l)

        # 4. Hợp nhất dòng bị ngắt câu giữa chừng
        merged = []
        for l in lines:
            if l.startswith("Bước "):
                merged.append(l)
            elif (
                merged
                and (
                    merged[-1].endswith((",", ";", " -", " và", " hoặc"))
                    or not re.search(r"[\.\?!:]$", merged[-1])
                )
                and not l.startswith(("-", "+", "•", "Bước", "Điều", "(", "["))
            ):
                merged[-1] = merged[-1] + " " + l
            else:
                merged.append(l)

        res = "\n\n".join(merged)
        res = re.sub(r"[ \t]+", " ", res)
        return res.strip()

    def _extract_citations(self, chunks: list[RetrievedChunk], answer: str) -> list[Citation]:
        """Return only source passages with lexical evidence in the generated answer."""
        answer_terms = set(_tokens(answer))
        supported = []
        for chunk in chunks:
            chunk_terms = set(_tokens(chunk.text))
            overlap = len(answer_terms & chunk_terms)
            support = overlap / max(len(answer_terms), 1)
            # Szymkiewicz-Simpson overlap coefficient avoids unfairly penalizing
            # a single relevant chunk when the answer synthesizes multiple chunks.
            denom = max(min(len(answer_terms), len(chunk_terms)), 1)
            evidence_score = min(1.0, overlap / denom)
            if support >= 0.08 or (chunk.field_type == "expert_verified" and chunk.score >= 0.85):
                supported.append((chunk, evidence_score))
        # Keep one provenance item when the answer is a very short paraphrase.
        if not supported and chunks:
            supported = [(chunks[0], 0.0)]
        return [
            Citation(
                source_name=c.source_name,
                article=c.article,
                clause=c.clause,
                text_snippet=self._clean_legal_snippet(c.text),
                relevance_score=round(min(1.0, 0.8 * c.score + 0.2 * evidence_score), 3),
            )
            for c, evidence_score in supported
        ]

    def _calculate_confidence(
        self,
        chunks: list[RetrievedChunk],
        answer: str,
        citations: list[Citation],
    ) -> float:
        """
        Tính confidence score dựa trên:
        - Similarity score của top chunk
        - Có tìm thấy fallback phrase không
        """
        if not chunks:
            return 0.0

        top_score = chunks[0].score
        fallback_phrases = ["chưa tìm thấy", "không có thông tin", "ngoài phạm vi"]
        has_fallback = any(p in answer.lower() for p in fallback_phrases)

        if has_fallback:
            return min(top_score * 0.5, 0.4)
        answer_terms = set(_tokens(answer))
        evidence_terms = set().union(*(set(_tokens(c.text_snippet)) for c in citations)) if citations else set()
        grounding = len(answer_terms & evidence_terms) / max(len(answer_terms), 1)
        citation_coverage = len(citations) / max(len(chunks), 1)
        return round(min(0.99, 0.55 * top_score + 0.35 * grounding + 0.10 * citation_coverage), 3)

    def _detect_procedure(self, chunks: list[RetrievedChunk]) -> str:
        """Detect loại thủ tục từ retrieved chunks."""
        if not chunks:
            return "unknown"
        proc_types = [c.procedure_type for c in chunks if c.procedure_type]
        if not proc_types:
            return "unknown"
        return max(set(proc_types), key=proc_types.count)
