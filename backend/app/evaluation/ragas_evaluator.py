"""
TerraLegalAI — RAGAS Evaluator
Đánh giá chất lượng RAG theo 4 chỉ số chuẩn RAGAS:
  - Faithfulness (Độ trung thực: bám sát ngữ cảnh, không bịa đặt)
  - Answer Relevancy (Đúng trọng tâm: trả lời trúng câu hỏi)
  - Context Precision (Độ chính xác truy xuất: các đoạn chunk liên quan)
  - Context Recall (Độ bao phủ: các đoạn chunk chứa đủ ý của đáp án chuẩn)

Sử dụng trực tiếp Gemini LLM-Judge qua `google.genai` (cùng SDK và model hiện hành của hệ thống)
thay vì phụ thuộc package `ragas` / `gemini-1.5-flash` cũ; tự động fallback sang Heuristic Token F1
khi không có API key hoặc LLM-Judge gặp lỗi.
"""
import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

_FALLBACK_MARKERS = (
    "chưa tìm thấy thông tin",
    "không tìm thấy thông tin",
    "không có thông tin",
    "ngoài phạm vi",
)

_VI_STOPWORDS = {
    "và", "của", "là", "các", "có", "được", "trong", "cho", "với", "tại",
    "theo", "về", "để", "này", "khi", "hoặc", "như", "từ", "đến", "trên",
    "một", "những", "người", "bạn", "tôi", "bà", "con", "chào", "ạ", "nhé",
    "thì", "mà", "nếu", "sẽ", "đã", "đang", "cần", "phải", "làm", "gì",
}

_JUDGE_PROMPT_TEMPLATE = """Bạn là giám khảo đánh giá chất lượng hệ thống RAG pháp lý đất đai Việt Nam theo chuẩn RAGAS.
Hãy chấm điểm KHÁCH QUAN, NGHIÊM KHẮC (từ 0.0 đến 1.0) cho 4 chỉ số sau dựa trên dữ liệu được cung cấp:

1. "faithfulness" (Độ trung thực):
   - Tỷ lệ thông tin/khẳng định trong [CÂU TRẢ LỜI AI] được hỗ trợ trực tiếp bởi [NGỮ CẢNH TRUY XUẤT].
   - Nếu [NGỮ CẢNH TRUY XUẤT] rỗng → BẮT BUỘC chấm 0.0.
   - Nếu AI bịa đặt số liệu, điều luật hoặc quy định không có trong ngữ cảnh → trừ điểm mạnh.

2. "answer_relevancy" (Đúng trọng tâm):
   - Mức độ [CÂU TRẢ LỜI AI] giải quyết trực tiếp, rõ ràng và đúng trọng tâm [CÂU HỎI].
   - Nếu AI trả lời kiểu từ chối ("chưa tìm thấy thông tin", "vui lòng liên hệ...") → chấm 0.0 đến 0.15.
   - Nếu trả lời đúng hướng nhưng thiếu ý quan trọng → chấm 0.4 đến 0.7.

3. "context_precision" (Độ chính xác truy xuất):
   - Tỷ lệ các đoạn trong [NGỮ CẢNH TRUY XUẤT] thực sự hữu ích để trả lời [CÂU HỎI] (ưu tiên đoạn đứng đầu).
   - Nếu [NGỮ CẢNH TRUY XUẤT] rỗng → BẮT BUỘC chấm 0.0.

4. "context_recall" (Độ bao phủ so với đáp án chuẩn):
   - Tỷ lệ ý cốt lõi trong [ĐÁP ÁN CHUẨN] có xuất hiện hoặc suy ra được từ [NGỮ CẢNH TRUY XUẤT].
   - Nếu [NGỮ CẢNH TRUY XUẤT] rỗng → BẮT BUỘC chấm 0.0.

[CÂU HỎI]
{question}

[ĐÁP ÁN CHUẨN]
{ground_truth}

[NGỮ CẢNH TRUY XUẤT]
{contexts_block}

[CÂU TRẢ LỜI AI]
{answer}

Chỉ trả về DUY NHẤT một JSON object hợp lệ (không giải thích thêm, không markdown), đúng 4 khóa số thực trong [0.0, 1.0]:
{{"faithfulness": 0.0, "answer_relevancy": 0.0, "context_precision": 0.0, "context_recall": 0.0}}"""


def _clamp_score(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if num != num:  # NaN check
        return 0.0
    return round(max(0.0, min(1.0, num)), 3)


def _is_fallback_answer(answer: str) -> bool:
    low = (answer or "").lower()
    return any(marker in low for marker in _FALLBACK_MARKERS)


def _content_tokens(text: str) -> set[str]:
    words = re.findall(r"\b\w+\b", (text or "").lower())
    filtered = {w for w in words if len(w) > 1 and w not in _VI_STOPWORDS}
    return filtered or set(words)


class RAGASEvaluator:
    """
    Bộ chấm điểm RAGAS bằng Gemini LLM-Judge trực tiếp qua `google.genai`.
    Tự động fallback sang heuristic Token F1 nếu không có Gemini API key hoặc LLM lỗi.
    """

    def __init__(
        self,
        gemini_api_key: Optional[str] = None,
        gemini_model: str = "gemini-2.5-flash",
        gemini_client: Any = None,
    ):
        self.gemini_api_key = gemini_api_key
        self.gemini_model = gemini_model or "gemini-2.5-flash"
        self._gemini_client = gemini_client
        self._llm_judge_available = self._check_llm_judge()

    def _check_llm_judge(self) -> bool:
        """Bật LLM-Judge khi có Gemini client hoặc API key + SDK google.genai."""
        if self._gemini_client is not None:
            return True
        if not self.gemini_api_key:
            return False
        try:
            from google import genai  # noqa: F401
            return True
        except ImportError:
            logger.warning("Không tìm thấy SDK google-genai để chạy RAGAS LLM-Judge.")
            return False

    def _get_client(self):
        if self._gemini_client is None:
            from google import genai
            self._gemini_client = genai.Client(api_key=self.gemini_api_key)
        return self._gemini_client

    def evaluate(self, samples: list[dict]) -> dict:
        """
        Đánh giá danh sách samples theo 4 chỉ số RAGAS.

        Args:
            samples: List[dict] mỗi item có keys:
                - question: str
                - answer: str (câu trả lời từ RAG)
                - contexts: List[str] (các chunks đã retrieve)
                - ground_truth: str (câu trả lời mong đợi)
        """
        if not samples:
            return {
                "faithfulness": None,
                "answer_relevancy": None,
                "context_precision": None,
                "context_recall": None,
                "evaluation_type": "heuristic",
                "per_sample": [],
            }

        if self._llm_judge_available:
            return self._evaluate_with_gemini_judge(samples)

        logger.warning("Dùng heuristic evaluation vì không có Gemini client/API key.")
        return self._evaluate_heuristic(samples)

    def _parse_judge_json(self, raw_text: str) -> Optional[dict[str, float]]:
        text = (raw_text or "").strip()
        if not text:
            return None
        # Strip optional ```json ... ``` fences
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            return None
        data = json.loads(match.group(0))
        required = ("faithfulness", "answer_relevancy", "context_precision", "context_recall")
        if not any(k in data for k in required):
            return None
        return {k: _clamp_score(data.get(k, 0.0)) for k in required}

    def _judge_single_sample(self, client: Any, sample: dict) -> dict[str, float]:
        from google.genai import types

        question = (sample.get("question") or "").strip()
        answer = (sample.get("answer") or "").strip()
        ground_truth = (sample.get("ground_truth") or "").strip()
        contexts = [c.strip() for c in (sample.get("contexts") or []) if isinstance(c, str) and c.strip()]

        if not answer:
            return {
                "faithfulness": 0.0,
                "answer_relevancy": 0.0,
                "context_precision": 0.0,
                "context_recall": 0.0,
            }

        if contexts:
            contexts_block = "\n\n".join(
                f"[Đoạn {idx}] {ctx[:1500]}" for idx, ctx in enumerate(contexts[:6], 1)
            )
        else:
            contexts_block = "(KHÔNG CÓ NGỮ CẢNH NÀO ĐƯỢC TRUY XUẤT)"

        prompt = _JUDGE_PROMPT_TEMPLATE.format(
            question=question,
            ground_truth=ground_truth or "(Không có)",
            contexts_block=contexts_block,
            answer=answer[:2500],
        )

        config_kwargs: dict[str, Any] = {
            "temperature": 0.0,
            "max_output_tokens": 200,
        }
        try:
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass

        response = client.models.generate_content(
            model=self.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(**config_kwargs),
        )
        parsed = self._parse_judge_json(getattr(response, "text", "") or "")
        if not parsed:
            raise ValueError(f"Không parse được JSON điểm từ LLM-Judge: {(getattr(response, 'text', '') or '')[:120]}")

        # Guardrails: empty contexts can never have non-zero grounding/context scores
        if not contexts:
            parsed["faithfulness"] = 0.0
            parsed["context_precision"] = 0.0
            parsed["context_recall"] = 0.0
        if _is_fallback_answer(answer):
            parsed["answer_relevancy"] = min(parsed["answer_relevancy"], 0.15)

        return parsed

    def _evaluate_with_gemini_judge(self, samples: list[dict]) -> dict:
        """Chấm 4 chỉ số RAGAS bằng Gemini LLM-Judge cho từng sample."""
        try:
            client = self._get_client()
        except Exception as exc:
            logger.error("Không khởi tạo được Gemini client cho LLM-Judge: %s", exc)
            return self._evaluate_heuristic(samples)

        per_sample: list[dict[str, float]] = []
        judged_count = 0

        for idx, sample in enumerate(samples, 1):
            try:
                scores = self._judge_single_sample(client, sample)
                per_sample.append(scores)
                judged_count += 1
            except Exception as exc:
                logger.warning("LLM-Judge lỗi ở sample #%s (%s); dùng heuristic cho sample này.", idx, exc)
                fallback_single = self._score_single_heuristic(sample)
                per_sample.append(fallback_single)

        if judged_count == 0:
            logger.error("Toàn bộ %s sample đều lỗi LLM-Judge. Fallback sang heuristic.", len(samples))
            return self._evaluate_heuristic(samples)

        def avg(key: str) -> float:
            vals = [item[key] for item in per_sample]
            return round(sum(vals) / len(vals), 3) if vals else 0.0

        return {
            "faithfulness": avg("faithfulness"),
            "answer_relevancy": avg("answer_relevancy"),
            "context_precision": avg("context_precision"),
            "context_recall": avg("context_recall"),
            "evaluation_type": "ragas",
            "judge_model": self.gemini_model,
            "per_sample": per_sample,
        }

    def _score_single_heuristic(self, s: dict) -> dict[str, float]:
        answer = s.get("answer", "")
        contexts = [c for c in (s.get("contexts") or []) if isinstance(c, str) and c.strip()]
        ground_truth = s.get("ground_truth", "")
        question = s.get("question", "")

        answer_tokens = _content_tokens(answer)
        gt_tokens = _content_tokens(ground_truth)
        q_tokens = _content_tokens(question)
        context_tokens = _content_tokens(" ".join(contexts))

        # Faithfulness: tỷ lệ content tokens của answer xuất hiện trong context
        if answer_tokens and context_tokens:
            faith = min(len(answer_tokens & context_tokens) / len(answer_tokens), 1.0)
        else:
            faith = 0.0

        # Answer relevancy: Token F1 với ground truth (không phạt quá nặng câu trả lời chi tiết hơn đáp án mẫu)
        if answer_tokens and gt_tokens:
            shared = len(answer_tokens & gt_tokens)
            prec = shared / len(answer_tokens)
            rec = shared / len(gt_tokens)
            relevancy = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        else:
            relevancy = 0.0
        if _is_fallback_answer(answer):
            relevancy = min(relevancy, 0.15)

        # Context precision: tỷ lệ chunk có chồng lấp từ khóa với câu hỏi hoặc đáp án chuẩn
        if contexts:
            ref_tokens = q_tokens | gt_tokens
            relevant_chunks = 0
            for ctx in contexts:
                ctx_toks = _content_tokens(ctx)
                if ref_tokens and (len(ctx_toks & ref_tokens) / max(len(q_tokens), 1)) >= 0.2:
                    relevant_chunks += 1
            precision = relevant_chunks / len(contexts)
        else:
            precision = 0.0

        # Context recall: tỷ lệ content tokens của ground_truth xuất hiện trong contexts
        if context_tokens and gt_tokens:
            recall = min(len(context_tokens & gt_tokens) / len(gt_tokens), 1.0)
        else:
            recall = 0.0

        return {
            "faithfulness": round(faith, 3),
            "answer_relevancy": round(relevancy, 3),
            "context_precision": round(precision, 3),
            "context_recall": round(recall, 3),
        }

    def _evaluate_heuristic(self, samples: list[dict]) -> dict:
        """
        Heuristic evaluation không cần LLM API (dùng Token F1 & coverage).
        """
        per_sample = [self._score_single_heuristic(s) for s in samples]

        def avg(key: str) -> Optional[float]:
            vals = [item[key] for item in per_sample]
            return round(sum(vals) / len(vals), 3) if vals else None

        return {
            "faithfulness": avg("faithfulness"),
            "answer_relevancy": avg("answer_relevancy"),
            "context_precision": avg("context_precision"),
            "context_recall": avg("context_recall"),
            "evaluation_type": "heuristic",
            "per_sample": per_sample,
            "note": "Dùng heuristic Token F1 — bật Gemini LLM-Judge để có kết quả chính xác hơn",
        }

    def prepare_sample(
        self,
        question: str,
        answer: str,
        retrieved_chunks: list[dict],
        expected_answer: str,
    ) -> dict:
        """
        Chuẩn bị một sample theo format RAGAS.
        """
        contexts = [chunk.get("text", "") for chunk in retrieved_chunks if chunk.get("text")]
        return {
            "question": question,
            "answer": answer,
            "contexts": contexts,
            "ground_truth": expected_answer,
        }
