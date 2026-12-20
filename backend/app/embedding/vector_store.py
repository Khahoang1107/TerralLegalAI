"""
TerraLegalAI — Qdrant Vector Store
Wrapper cho Qdrant client: tạo collection, upsert chunks, search.
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Optional

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    MatchAny,
    PointIdsList,
    PointStruct,
    VectorParams,
)

if TYPE_CHECKING:
    from backend.app.document_processing.chunker import DocumentChunk

logger = logging.getLogger(__name__)

# Tên collection trong Qdrant
COLLECTION_NAME = "land_law_chunks"
EXPERT_COLLECTION_NAME = "expert_knowledge"


class VectorStore:
    """
    Qdrant vector store cho TerraLegalAI.
    
    Schema mỗi point:
    {
      id: uuid,
      vector: [float x 1024],
      payload: {
        chunk_id, text, source_name, source_file,
        group_type, procedure_type, article, clause,
        field_type, chunk_index, token_estimate,
        validity_status
      }
    }
    """

    def __init__(
        self,
        host: str = "localhost",
        port: int = 6333,
        collection_name: str = COLLECTION_NAME,
        embedding_dim: int = 1024,
        expert_collection_name: str = EXPERT_COLLECTION_NAME,
    ):
        self.collection_name = collection_name
        self.expert_collection_name = expert_collection_name
        self.embedding_dim = embedding_dim
        self.client = QdrantClient(host=host, port=port)
        logger.info(f"Connected to Qdrant at {host}:{port}")

    def create_collection_if_not_exists(self):
        """Tạo Qdrant collection nếu chưa có."""
        try:
            existing = [c.name for c in self.client.get_collections().collections]
            if self.collection_name in existing:
                logger.info(f"Collection '{self.collection_name}' đã tồn tại.")
                return

            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(
                    size=self.embedding_dim,
                    distance=Distance.COSINE,
                ),
            )
            logger.info(f"✅ Đã tạo collection: {self.collection_name}")
        except Exception as e:
            if "already exists" in str(e).lower() or "409" in str(e):
                logger.info(f"Collection '{self.collection_name}' đã tồn tại.")
            else:
                logger.error(f"Lỗi khi kiểm tra/tạo collection Qdrant: {e}")
                raise

    def upsert_chunks(
        self,
        chunks: list[DocumentChunk],
        vectors: list[list[float]],
    ) -> int:
        """
        Lưu chunks + vectors vào Qdrant.
        
        Args:
            chunks: Danh sách DocumentChunk
            vectors: Embedding vectors tương ứng (cùng thứ tự)
            
        Returns:
            Số lượng points đã upsert thành công
        """
        if len(chunks) != len(vectors):
            raise ValueError(
                f"chunks ({len(chunks)}) và vectors ({len(vectors)}) không khớp số lượng"
            )

        points = []
        for chunk, vector in zip(chunks, vectors):
            point = PointStruct(
                id=str(uuid.uuid4()),  # Qdrant point ID
                vector=vector,
                payload={
                    "chunk_id": chunk.chunk_id,
                    "text": chunk.text,
                    "source_file": chunk.source_file,
                    "source_name": chunk.source_name,
                    "group_type": chunk.group_type,
                    "procedure_type": chunk.procedure_type,
                    "article": chunk.article,
                    "clause": chunk.clause,
                    "field_type": chunk.field_type,
                    "chunk_index": chunk.chunk_index,
                    "token_estimate": chunk.token_estimate,
                    "validity_status": getattr(chunk, "validity_status", "Còn hiệu lực"),
                },
            )
            points.append(point)

        # Upsert theo batch (100 points/lần)
        batch_size = 100
        upserted = 0
        for i in range(0, len(points), batch_size):
            batch = points[i : i + batch_size]
            self.client.upsert(
                collection_name=self.collection_name,
                points=batch,
            )
            upserted += len(batch)
            logger.info(f"  Upserted {upserted}/{len(points)} points...")

        logger.info(f"✅ Đã upsert {upserted} points vào '{self.collection_name}'")
        return upserted

    def search(
        self,
        query_vector: list[float],
        top_k: int = 10,
        procedure_type: Optional[str] = None,
        group_type: Optional[str] = None,
        field_type: Optional[str] = None,
        score_threshold: float = 0.0,
        exclude_expired: bool = True,
    ) -> list[dict]:
        """
        Tìm kiếm chunks liên quan nhất với query vector.
        
        Args:
            query_vector: Vector của câu hỏi
            top_k: Số kết quả trả về
            procedure_type: Filter theo loại thủ tục (chuyen_nhuong/cap_doi)
            group_type: Filter theo nhóm tài liệu
            field_type: Filter theo loại trường (thanh_phan_ho_so/thoi_han...)
            score_threshold: Điểm similarity tối thiểu
            exclude_expired: Loại bỏ các văn bản có validity_status = "Hết hiệu lực" (mặc định: True)
            
        Returns:
            List[dict] với keys: text, score, source_name, article, clause, ...
        """
        # Build filter conditions
        conditions = []
        if procedure_type and procedure_type != "all":
            if isinstance(procedure_type, list):
                proc_values = [p for p in procedure_type if p]
                if proc_values and "all" not in proc_values:
                    proc_values = list(dict.fromkeys([*proc_values, "all"]))
                if proc_values and proc_values != ["all"]:
                    conditions.append(
                        FieldCondition(key="procedure_type", match=MatchAny(any=proc_values))
                    )
            else:
                conditions.append(
                    FieldCondition(
                        key="procedure_type",
                        match=MatchAny(any=[procedure_type, "all"]),
                    )
                )
        if group_type:
            conditions.append(
                FieldCondition(key="group_type", match=MatchValue(value=group_type))
            )
        if field_type:
            conditions.append(
                FieldCondition(key="field_type", match=MatchValue(value=field_type))
            )

        must_not = []
        if exclude_expired:
            must_not.append(
                FieldCondition(
                    key="validity_status",
                    match=MatchAny(any=["Hết hiệu lực", "superseded", "repealed"]),
                )
            )

        query_filter = (
            Filter(must=conditions or None, must_not=must_not or None)
            if (conditions or must_not)
            else None
        )

        results = self.client.query_points(
            collection_name=self.collection_name,
            query=query_vector,
            query_filter=query_filter,
            limit=top_k,
            score_threshold=score_threshold,
            with_payload=True,
        )

        return [
            {
                "text": r.payload.get("text", ""),
                "chunk_id": r.payload.get("chunk_id", ""),
                "score": r.score,
                "source_name": r.payload.get("source_name", ""),
                "source_file": r.payload.get("source_file", ""),
                "article": r.payload.get("article", ""),
                "clause": r.payload.get("clause", ""),
                "field_type": r.payload.get("field_type", ""),
                "procedure_type": r.payload.get("procedure_type", ""),
                "chunk_index": r.payload.get("chunk_index", 0),
                "validity_status": r.payload.get("validity_status", "Còn hiệu lực"),
            }
            for r in results.points
        ]

    def scroll_chunks(
        self,
        procedure_type: Optional[str | list[str]] = None,
        limit: int = 10000,
        exclude_expired: bool = True,
    ) -> list[dict]:
        """Read indexed chunks for the local lexical (BM25) side of hybrid search.

        This is read-only and paginated so it stays correct when the collection
        grows beyond a single Qdrant scroll page.
        """
        conditions = []
        if procedure_type and procedure_type != "all":
            if isinstance(procedure_type, list):
                proc_values = [p for p in procedure_type if p]
                if proc_values and "all" not in proc_values:
                    proc_values = list(dict.fromkeys([*proc_values, "all"]))
                if proc_values and proc_values != ["all"]:
                    conditions.append(
                        FieldCondition(key="procedure_type", match=MatchAny(any=proc_values))
                    )
            else:
                conditions.append(
                    FieldCondition(
                        key="procedure_type",
                        match=MatchAny(any=[procedure_type, "all"]),
                    )
                )
        must_not = []
        if exclude_expired:
            must_not.append(
                FieldCondition(
                    key="validity_status",
                    match=MatchAny(any=["Hết hiệu lực", "superseded", "repealed"]),
                )
            )
        query_filter = (
            Filter(must=conditions or None, must_not=must_not or None)
            if (conditions or must_not)
            else None
        )
        records: list[dict] = []
        offset = None
        while len(records) < limit:
            points, offset = self.client.scroll(
                collection_name=self.collection_name,
                scroll_filter=query_filter,
                limit=min(256, limit - len(records)),
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            records.extend({
                "text": point.payload.get("text", ""),
                "chunk_id": point.payload.get("chunk_id", ""),
                "score": 0.0,
                "source_name": point.payload.get("source_name", ""),
                "source_file": point.payload.get("source_file", ""),
                "article": point.payload.get("article", ""),
                "clause": point.payload.get("clause", ""),
                "field_type": point.payload.get("field_type", ""),
                "procedure_type": point.payload.get("procedure_type", ""),
                "chunk_index": point.payload.get("chunk_index", 0),
                "validity_status": point.payload.get("validity_status", "Còn hiệu lực"),
            } for point in points)
            if offset is None or not points:
                break
        return records

    def get_collection_info(self) -> dict:
        """Thông tin collection (số points, trạng thái...)."""
        info = self.client.get_collection(self.collection_name)
        return {
            "name": self.collection_name,
            "points_count": info.points_count,
            "status": str(info.status),
            "vector_size": info.config.params.vectors.size,
        }

    def delete_by_source(self, source_file: str) -> int:
        """Xóa tất cả points từ một file nguồn (dùng khi re-index)."""
        result = self.client.delete(
            collection_name=self.collection_name,
            points_selector=Filter(
                must=[
                    FieldCondition(
                        key="source_file",
                        match=MatchValue(value=source_file),
                    )
                ]
            ),
        )
        logger.info(f"Đã xóa points từ source: {source_file}")
        return result.status

    def update_validity_status(self, source_name: str, new_status: str) -> int:
        """
        Cập nhật validity_status trong payload cho tất cả vectors của một văn bản.
        Dùng khi văn bản bị sửa đổi bổ sung hoặc thay thế toàn bộ.

        Args:
            source_name: Tên nguồn tài liệu (VD: "QĐ 1085/QĐ-UBND")
            new_status: Trạng thái mới ("Còn hiệu lực" | "Đã sửa đổi bổ sung" | "Hết hiệu lực")
        """
        try:
            self.client.set_payload(
                collection_name=self.collection_name,
                payload={"validity_status": new_status},
                points=Filter(
                    must=[
                        FieldCondition(
                            key="source_name",
                            match=MatchValue(value=source_name),
                        )
                    ]
                ),
            )
            logger.info(f"Đã cập nhật validity_status='{new_status}' cho source_name='{source_name}'")
            return 1
        except Exception as e:
            logger.error(f"Lỗi cập nhật validity_status cho '{source_name}': {e}")
            return 0

    def update_chunk_validity(self, chunk_ids: list[str], new_status: str, note: str = "") -> int:
        """Update derived Qdrant payloads for confirmed PostgreSQL effects."""
        if not chunk_ids:
            return 0
        self.client.set_payload(
            collection_name=self.collection_name,
            payload={"validity_status": new_status, "validity_note": note},
            points=Filter(
                must=[FieldCondition(key="chunk_id", match=MatchAny(any=chunk_ids))]
            ),
        )
        return len(chunk_ids)

    # ─── Expert-Verified Knowledge Collection (Human-in-the-Loop) ─────

    @staticmethod
    def expert_point_id(record_id: str) -> str:
        """Deterministic Qdrant point ID for an ExpertKnowledge record."""
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"terralegal-expert:{record_id}"))

    @staticmethod
    def build_expert_passage(
        question: str,
        improved_answer: str,
        source_doc: str = "",
        expert_note: str = "",
    ) -> str:
        """Build a clean, searchable passage from an expert-improved Q&A pair."""
        lines = [
            f"Câu hỏi: {question.strip()}",
            f"Câu trả lời chuẩn (Chuyên gia pháp lý hiệu chỉnh): {improved_answer.strip()}",
        ]
        if source_doc and source_doc.strip():
            lines.append(f"Căn cứ pháp lý: {source_doc.strip()}")
        if expert_note and expert_note.strip():
            lines.append(f"Lưu ý chuyên gia: {expert_note.strip()}")
        return "\n".join(lines)

    def ensure_expert_collection(self, vector_size: int) -> None:
        """Tạo collection lưu tri thức chuyên gia nếu chưa tồn tại."""
        try:
            existing = [c.name for c in self.client.get_collections().collections]
            if self.expert_collection_name in existing:
                return
            self.client.create_collection(
                collection_name=self.expert_collection_name,
                vectors_config=VectorParams(
                    size=vector_size,
                    distance=Distance.COSINE,
                ),
            )
            logger.info(
                f"✅ Đã tạo expert collection '{self.expert_collection_name}' (dim={vector_size})"
            )
        except Exception as e:
            if "already exists" in str(e).lower() or "409" in str(e):
                return
            logger.error(f"Lỗi khi tạo expert collection Qdrant: {e}")
            raise

    def upsert_expert_knowledge(
        self,
        record_id: str,
        question: str,
        improved_answer: str,
        vector: list[float],
        source_doc: str = "",
        procedure_group: str = "",
        expert_note: str = "",
    ) -> str:
        """Lưu hoặc cập nhật một mục tri thức do chuyên gia hiệu chỉnh vào Qdrant."""
        if not vector:
            raise ValueError("Embedding vector không được rỗng khi lưu tri thức chuyên gia")

        self.ensure_expert_collection(vector_size=len(vector))
        point_id = self.expert_point_id(record_id)
        passage_text = self.build_expert_passage(
            question=question,
            improved_answer=improved_answer,
            source_doc=source_doc,
            expert_note=expert_note,
        )
        source_label = (
            f"Chuyên gia pháp lý thẩm định ({source_doc.strip()})"
            if source_doc and source_doc.strip()
            else "Chuyên gia pháp lý thẩm định"
        )
        point = PointStruct(
            id=point_id,
            vector=vector,
            payload={
                "expert_id": record_id,
                "chunk_id": f"expert:{record_id}",
                "question": question.strip(),
                "improved_answer": improved_answer.strip(),
                "source_doc": (source_doc or "").strip(),
                "expert_note": (expert_note or "").strip(),
                "text": passage_text,
                "source_name": source_label,
                "source_file": "expert_knowledge",
                "group_type": "expert_verified",
                "procedure_type": procedure_group or "all",
                "article": "Chuyên gia hiệu chỉnh",
                "clause": "",
                "field_type": "expert_verified",
                "validity_status": "Còn hiệu lực",
            },
        )
        self.client.upsert(
            collection_name=self.expert_collection_name,
            points=[point],
        )
        logger.info(f"✅ Upserted expert knowledge {record_id} (point={point_id})")
        return point_id

    def delete_expert_knowledge(self, record_id: str) -> None:
        """Xóa một mục tri thức chuyên gia khỏi Qdrant (khi tắt hoặc xóa)."""
        point_id = self.expert_point_id(record_id)
        try:
            self.client.delete(
                collection_name=self.expert_collection_name,
                points_selector=PointIdsList(points=[point_id]),
            )
            logger.info(f"🗑️ Deleted expert knowledge {record_id} (point={point_id})")
        except Exception as e:
            if "doesn't exist" in str(e).lower() or "not found" in str(e).lower() or "404" in str(e):
                return
            logger.warning(f"Không thể xóa expert knowledge {record_id} khỏi Qdrant: {e}")

    def search_expert_knowledge(
        self,
        query_vector: list[float],
        top_k: int = 3,
        score_threshold: float = 0.72,
    ) -> list[dict]:
        """Tìm kiếm các mục tri thức đã được chuyên gia hiệu chỉnh liên quan nhất."""
        try:
            results = self.client.query_points(
                collection_name=self.expert_collection_name,
                query=query_vector,
                limit=top_k,
                score_threshold=score_threshold,
                with_payload=True,
            )
        except Exception as e:
            msg = str(e).lower()
            if "doesn't exist" in msg or "not found" in msg or "404" in msg:
                return []
            logger.warning(f"Expert knowledge vector search skipped: {e}")
            return []

        return [
            {
                "expert_id": r.payload.get("expert_id", ""),
                "chunk_id": r.payload.get("chunk_id", ""),
                "question": r.payload.get("question", ""),
                "improved_answer": r.payload.get("improved_answer", ""),
                "source_doc": r.payload.get("source_doc", ""),
                "expert_note": r.payload.get("expert_note", ""),
                "text": r.payload.get("text", ""),
                "score": float(r.score),
                "source_name": r.payload.get("source_name", "Chuyên gia pháp lý thẩm định"),
                "article": r.payload.get("article", "Chuyên gia hiệu chỉnh"),
                "clause": r.payload.get("clause", ""),
                "field_type": "expert_verified",
                "procedure_type": r.payload.get("procedure_type", "all"),
                "validity_status": "Còn hiệu lực",
            }
            for r in results.points
        ]

    def scroll_expert_knowledge(self, limit: int = 2000) -> list[dict]:
        """Đọc toàn bộ tri thức chuyên gia đang hoạt động trong Qdrant để khớp chính xác / từ khóa."""
        records: list[dict] = []
        offset = None
        try:
            while len(records) < limit:
                points, offset = self.client.scroll(
                    collection_name=self.expert_collection_name,
                    limit=min(256, limit - len(records)),
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                )
                for p in points:
                    payload = p.payload or {}
                    records.append({
                        "expert_id": payload.get("expert_id", ""),
                        "chunk_id": payload.get("chunk_id", ""),
                        "question": payload.get("question", ""),
                        "improved_answer": payload.get("improved_answer", ""),
                        "source_doc": payload.get("source_doc", ""),
                        "expert_note": payload.get("expert_note", ""),
                        "text": payload.get("text", ""),
                        "score": 0.0,
                        "source_name": payload.get("source_name", "Chuyên gia pháp lý thẩm định"),
                        "article": payload.get("article", "Chuyên gia hiệu chỉnh"),
                        "clause": payload.get("clause", ""),
                        "field_type": "expert_verified",
                        "procedure_type": payload.get("procedure_type", "all"),
                        "validity_status": "Còn hiệu lực",
                    })
                if offset is None or not points:
                    break
        except Exception as e:
            msg = str(e).lower()
            if "doesn't exist" in msg or "not found" in msg or "404" in msg:
                return []
            logger.warning(f"Expert knowledge scroll skipped: {e}")
            return []
        return records
