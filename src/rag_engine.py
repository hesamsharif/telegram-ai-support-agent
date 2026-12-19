"""Multimodal RAG support brain using Knowledge Base + Style Profile + Gemini."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any

from google import genai

from src.config import Config
from src.database import KBEntry, SupportDatabase
from src.kb_builder import call_gemini_json, embed_text


@dataclass(slots=True)
class SupportDecision:
    """Structured AI assessment and draft reply for an incoming student message."""

    is_support_question: bool
    confidence: float
    matched_category: str
    detected_app: str
    draft_reply: str
    reasoning: str
    needs_human: bool
    recommended_forwards: list[dict[str, Any]] = field(default_factory=list)
    is_thank_you: bool = False


_BRAIN_SYSTEM_TEMPLATE = """
You are acting as the technical supporter for a Persian mobile graphic design course.
Follow the supporter's personal Style Profile below so your reply sounds naturally like them:

<STYLE_PROFILE>
{style_profile}
</STYLE_PROFILE>

Rules:
1. First decide if the incoming message (and optional screenshot) is an actual course/app technical support question (`is_support_question=true`) or just casual chatter/thanks/unrelated talk (`is_support_question=false`). Set `is_thank_you=true` ONLY when `is_support_question=false` and the student is expressing pure gratitude / appreciation / "it worked, thanks" with no remaining question or issue.
2. Rely strictly on the retrieved Knowledge Base entries (`kb_matches`) and real past replies (`historical_examples`). Do NOT invent app menus, links, usernames, or course policies that are not in the retrieved context or clearly visible in the user's screenshot.
3. CRITICAL — PRESERVE EXACT LINKS AND REFERRALS: Whenever `kb_matches` or `historical_examples` include a specific Telegram link (`https://t.me/...`), channel name (`جعبه ابزار`), or referral username (`@fahime_moradi`, etc.) relevant to the question, copy it accurately into `draft_reply`.
4. If the student's issue requires seeing their settings or workflow (just as the supporter asks in real chats), politely ask them to send a screenshot or screen-recording.
5. Set `include_recommended_forwards=true` whenever a matched `kb_matches` entry has `recommended_forwards` that directly solve the student's question.
6. Set `confidence` (`0.0` to `1.0`) honestly:
   - `0.85 - 1.0`: Clear match in KB or historical examples or unmistakable screenshot error with a known fix.
   - `0.50 - 0.84`: Partial match; draft a helpful answer but set `needs_human=true` if unsure.
   - `< 0.50`: Unknown issue, account/payment/private issue, or ambiguous question -> set `needs_human=true`.
7. Write `draft_reply` in natural Persian matching the Style Profile, formatted cleanly for mobile Telegram reading:
   - Check `already_greeted_today` in the input JSON:
     * If `already_greeted_today` is `true`, NEVER start `draft_reply` with "سلام", "وقت بخیر", "درود", or any greeting — jump straight into the answer naturally as a continuation of today's conversation.
     * If `already_greeted_today` is `false`, put a friendly greeting on its own first line.
   - Break distinct ideas, explanations, steps, links, and closing questions into short separate paragraphs using newline characters (`\n\n` between paragraphs, or `\n` for short bullet/numbered steps).
   - Keep each paragraph concise (1–2 sentences). NEVER write the entire reply as one continuous wall of text.
8. Return ONLY valid JSON matching the schema.
""".strip()

_GREETING_LINE_RE = re.compile(
    r"^\s*(?:سلام(?:\s+دوست\s+عزیز|\s+عزیز|\s+علیکم)?|درود|وقت(?:تون)?\s+بخیر|صبح\s+بخیر|عصر\s+بخیر|شب\s+بخیر|روز\s+بخیر)"
    r"(?:[\s،,!.:🌱✨❤️❤🌹🙏💐]+(?:دوست\s+عزیز|عزیز|وقت(?:تون)?\s+بخیر|روز\s+بخیر|صبح\s+بخیر|عصر\s+بخیر|شب\s+بخیر))*[\s،,!.:🌱✨❤️❤🌹🙏💐]*",
    re.UNICODE,
)


def strip_leading_greeting(reply: str) -> str:
    """Remove a leading Persian greeting line/prefix when continuing a same-day conversation."""
    text = (reply or "").strip()
    if not text:
        return ""
    stripped = _GREETING_LINE_RE.sub("", text, count=1).lstrip(" \t\r\n،,!.:-")
    return stripped if len(stripped) >= 4 else text


_ANALYZE_CHAT_SYSTEM_TEMPLATE = """
You are a senior AI knowledge-base trainer for a Persian mobile graphic design course technical supporter.
Study the real conversation (`transcript`) that the supporter already answered, plus the list of outgoing media/forwarded items (`outgoing_attachments`, indexed 0..N-1) the supporter sent.

Style Profile of the supporter:
<STYLE_PROFILE>
{style_profile}
</STYLE_PROFILE>

Your task:
1. Identify the core technical/course problem the student asked about and how the supporter solved it.
2. Produce a clean, reusable Knowledge Base entry in natural Persian:
   - `category`: concise Persian category (e.g. "ابزارها و ادیتورها", "فونت", "خطای نصب و لایسنس", "صادرات و کیفیت", "حساب و دسترسی")
   - `app_name`: detected app name if any (e.g. "Alight Motion", "CapCut", "Pixellab", "InShot"), or ""
   - `problem_summary`: concise 1-sentence Persian summary of the problem
   - `sample_questions`: 2-3 natural Persian ways students might ask this question
   - `canonical_answer`: reusable, friendly Persian reply matching the Style Profile, formatted into clean short paragraphs (`\n\n` between greeting, explanation/steps, links, and closing question — never one continuous wall of text)
   - `keywords`: space-separated Persian & English keywords for search
   - `recommended_forwards`: list of `{{"index": int, "label": str}}` selecting which items from `outgoing_attachments` should be forwarded in future similar cases (empty list if none are needed)
   - `analysis_summary`: 1-2 sentence Persian explanation of what the AI learned from this chat.
Return ONLY valid JSON matching the schema.
""".strip()


class SupportBrain:
    """Analyzes student text + screenshots against the SQLite/Vector KB and drafts replies."""

    def __init__(self, config: Config, db: SupportDatabase, client: Any | None = None) -> None:
        self.config = config
        self.db = db
        if client is not None:
            self._client = client
        elif config.webapp_public_url and config.relay_secret:
            from google.genai import types

            proxy_base = f"{config.webapp_public_url.rstrip('/')}/_gemini"
            self._client = genai.Client(
                api_key=config.gemini_api_key,
                http_options=types.HttpOptions(
                    base_url=proxy_base,
                    headers={"X-Relay-Secret": config.relay_secret},
                ),
            )
        else:
            self._client = genai.Client(api_key=config.gemini_api_key)

    def _load_style_profile(self) -> str:
        if self.config.style_profile_path.exists():
            return self.config.style_profile_path.read_text(encoding="utf-8").strip()
        return "- لحن صمیمی، محترمانه و راهنمای مرحله‌به‌مرحله."

    def answer_question(
        self,
        question_text: str,
        *,
        image_bytes: bytes | None = None,
        image_mime: str = "image/jpeg",
        chat_context: str = "",
        already_greeted_today: bool = False,
    ) -> SupportDecision:
        """Retrieve relevant KB entries and generate a grounded Persian draft reply."""
        query_emb = embed_text(self._client, self.config.gemini_embed_model, question_text)
        matches: list[KBEntry] = self.db.hybrid_search(question_text, query_embedding=query_emb, limit=5)
        historical_examples = self.db.search_raw_qa(question_text, limit=4)

        kb_context = [
            {
                "category": m.category,
                "app_name": m.app_name,
                "problem_summary": m.problem_summary,
                "canonical_answer": m.canonical_answer,
                "relevance_score": m.score,
                "recommended_forwards": m.recommended_forwards,
            }
            for m in matches
        ]

        prompt_obj = {
            "chat_context": chat_context,
            "already_greeted_today": already_greeted_today,
            "student_message": question_text,
            "has_screenshot": image_bytes is not None,
            "kb_matches": kb_context,
            "historical_examples": historical_examples,
        }
        prompt_text = json.dumps(prompt_obj, ensure_ascii=False)

        if image_bytes is not None:
            b64_img = base64.b64encode(image_bytes).decode("ascii")
            input_payload: Any = [
                {"type": "text", "text": prompt_text},
                {"type": "image", "data": b64_img, "mime_type": image_mime},
            ]
        else:
            input_payload = prompt_text

        schema = {
            "type": "object",
            "properties": {
                "is_support_question": {"type": "boolean"},
                "confidence": {"type": "number"},
                "matched_category": {"type": "string"},
                "detected_app": {"type": "string"},
                "draft_reply": {"type": "string"},
                "reasoning": {"type": "string"},
                "needs_human": {"type": "boolean"},
                "include_recommended_forwards": {"type": "boolean"},
                "is_thank_you": {"type": "boolean"},
            },
            "required": [
                "is_support_question",
                "confidence",
                "matched_category",
                "detected_app",
                "draft_reply",
                "reasoning",
                "needs_human",
            ],
        }

        sys_prompt = _BRAIN_SYSTEM_TEMPLATE.format(style_profile=self._load_style_profile())
        res = call_gemini_json(
            self._client,
            self.config.gemini_text_model,
            sys_prompt,
            input_payload,
            schema,
        )

        include_fwds = bool(res.get("include_recommended_forwards", False))
        collected_fwds: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, int]] = set()
        for idx, m in enumerate(matches):
            if not m.recommended_forwards:
                continue
            if include_fwds or (idx == 0 and m.score >= 0.45):
                for f in m.recommended_forwards:
                    key = (str(f.get("from_chat_id", "")), int(f.get("message_id", 0)))
                    if key[1] and key not in seen_keys:
                        seen_keys.add(key)
                        collected_fwds.append(f)

        draft_reply = str(res.get("draft_reply") or "").strip()
        if already_greeted_today and draft_reply:
            draft_reply = strip_leading_greeting(draft_reply)

        return SupportDecision(
            is_support_question=bool(res.get("is_support_question", True)),
            confidence=min(1.0, max(0.0, float(res.get("confidence", 0.0)))),
            matched_category=str(res.get("matched_category") or "عمومی"),
            detected_app=str(res.get("detected_app") or ""),
            draft_reply=draft_reply,
            reasoning=str(res.get("reasoning") or "").strip(),
            needs_human=bool(res.get("needs_human", False)),
            recommended_forwards=collected_fwds,
            is_thank_you=bool(res.get("is_thank_you", False)),
        )

    def analyze_resolved_chat(
        self,
        transcript: str,
        outgoing_attachments: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Analyze a supporter-resolved chat to extract a reusable KB entry and recommended forwards."""
        indexed_attachments = [
            {
                "index": i,
                "media_type": a.get("media_type", ""),
                "file_name": a.get("file_name", ""),
                "source_title": a.get("source_title", ""),
                "text": (a.get("text") or "")[:200],
            }
            for i, a in enumerate(outgoing_attachments)
        ]
        prompt_obj = {
            "transcript": transcript,
            "outgoing_attachments": indexed_attachments,
        }
        schema = {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "app_name": {"type": "string"},
                "problem_summary": {"type": "string"},
                "sample_questions": {"type": "string"},
                "canonical_answer": {"type": "string"},
                "keywords": {"type": "string"},
                "recommended_forwards": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "label": {"type": "string"},
                        },
                        "required": ["index", "label"],
                    },
                },
                "analysis_summary": {"type": "string"},
            },
            "required": [
                "category",
                "app_name",
                "problem_summary",
                "sample_questions",
                "canonical_answer",
                "keywords",
                "recommended_forwards",
                "analysis_summary",
            ],
        }
        sys_prompt = _ANALYZE_CHAT_SYSTEM_TEMPLATE.format(style_profile=self._load_style_profile())
        res = call_gemini_json(
            self._client,
            self.config.gemini_text_model,
            sys_prompt,
            json.dumps(prompt_obj, ensure_ascii=False),
            schema,
        )

        mapped_fwds: list[dict[str, Any]] = []
        seen_idx: set[int] = set()
        for item in res.get("recommended_forwards") or []:
            try:
                idx = int(item.get("index", -1))
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(outgoing_attachments) and idx not in seen_idx:
                seen_idx.add(idx)
                src = outgoing_attachments[idx]
                mapped_fwds.append(
                    {
                        "from_chat_id": src.get("from_chat_id"),
                        "message_id": src.get("message_id"),
                        "source_title": src.get("source_title", ""),
                        "media_type": src.get("media_type", ""),
                        "file_name": src.get("file_name", ""),
                        "label": str(item.get("label") or src.get("file_name") or "پیام/فایل آموزشی").strip(),
                    }
                )

        return {
            "category": str(res.get("category") or "یادگیری از چت").strip(),
            "app_name": str(res.get("app_name") or "").strip(),
            "problem_summary": str(res.get("problem_summary") or "").strip(),
            "sample_questions": str(res.get("sample_questions") or "").strip(),
            "canonical_answer": str(res.get("canonical_answer") or "").strip(),
            "keywords": str(res.get("keywords") or "").strip(),
            "recommended_forwards": mapped_fwds,
            "analysis_summary": str(res.get("analysis_summary") or "").strip(),
        }

    def learn_new_entry(
        self,
        question: str,
        answer: str,
        category: str = "یادگیری زنده",
        app_name: str = "",
        problem_summary: str = "",
        sample_questions: str = "",
        keywords: str = "",
        recommended_forwards: list[dict[str, Any]] | None = None,
    ) -> int:
        """Store a newly approved/edited/analyzed Q&A directly into the live Knowledge Base."""
        summary_text = problem_summary.strip() or question[:240]
        samples_text = sample_questions.strip() or question[:400]
        emb = embed_text(
            self._client,
            self.config.gemini_embed_model,
            f"{summary_text}\n{samples_text}\n{answer}",
        )
        return self.db.add_entry(
            KBEntry(
                id=None,
                category=category,
                app_name=app_name,
                problem_summary=summary_text,
                sample_questions=samples_text,
                canonical_answer=answer,
                keywords=keywords.strip(),
                source_count=1,
                embedding=emb,
                recommended_forwards=list(recommended_forwards or []),
            )
        )
