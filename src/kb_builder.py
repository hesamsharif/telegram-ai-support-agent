"""Builds the Two-Layer Hybrid Knowledge Base and personal Style Profile from raw Q&A pairs."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter, defaultdict
from typing import Any

from google import genai

from src.config import Config
from src.database import KBEntry, SupportDatabase
from src.telegram_export_parser import RawQAPair

logger = logging.getLogger(__name__)

_TRIVIAL_REPLIES = {
    "بله درسته",
    "سلام وقت شما هم بخیر",
    "سلام وقتتون بخیر",
    "خواهش میکنم",
    "خواهش می‌کنم",
    "بفرمایید",
    "ممنون",
    "مرسی",
    "اوکی",
    "باشه",
    "چشم",
}

_DISTILL_SYSTEM_INSTRUCTION = """
You are building a structured technical support Knowledge Base for a Persian mobile graphic design course (apps like Alight Motion, CapCut, InShot, Pixellab, VN, Canva, Lightroom, Snapseed, font installation on Android/iOS, VPN/proxy issues, licensing, export bugs, etc.).

Given a batch of representative student-question + supporter-answer clusters from Telegram:
1. Extract ONLY real technical support / course / app / licensing troubleshooting entries (skip pure chatter).
2. Merge duplicate or near-identical problems within this batch into a single clean entry, summing `source_count`.
3. CRITICAL — PRESERVE EXACT LINKS AND HANDLES: Never drop, shorten, or alter Telegram links (`https://t.me/...`), channel names (`جعبه ابزار`), or referral usernames (`@fahime_moradi`, etc.) that appear in the supporter's answers!
4. Keep the supporter's practical solution and natural Persian tone in `canonical_answer`.
5. Return ONLY valid JSON matching the schema.
""".strip()

_STYLE_SYSTEM_INSTRUCTION = """
Analyze these real Telegram support replies written by a Persian technical supporter for a mobile graphic design course.
Write a concise Markdown Style Profile (in Persian + clear bullet rules) that captures:
1. Greeting & closing habits (e.g. «سلام وقت شما هم بخیر» / «سلام دوست عزیز» / 🙏).
2. Tone (polite, patient, semi-colloquial Persian, concise vs detailed).
3. Emoji usage habits.
4. How they handle referrals, links, or asking students for screenshots/screen-recordings.
This profile will be used by an AI assistant to sound authentically like this exact supporter.
""".strip()


def _fallback_models(primary: str) -> list[str]:
    raw = [primary, "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-4-hydrogen", "gemma-4-26b-a4b-it"]
    seen: set[str] = set()
    out: list[str] = []
    for m in raw:
        mc = m.strip()
        if mc and mc not in seen:
            seen.add(mc)
            out.append(mc)
    return out


_OVERLOADED_TOKENS = (
    "503",
    "429",
    "service_unavailable",
    "high demand",
    "too many requests",
    "resource_exhausted",
    "rate limit",
    "quota",
    "timed out",
    "timeout",
    "readtimeout",
    "overloaded",
    "unavailable",
)


def is_ai_overloaded_error(exc: Exception) -> bool:
    """Return True when an AI API exception indicates upstream overload, rate limit, or timeout."""
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    combined = f"{cls_name} {msg}"
    return any(tok in combined for tok in _OVERLOADED_TOKENS)


_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_COOLDOWN_LOCK = threading.Lock()
_MODEL_COOLDOWN_SECONDS = 180.0


def _ordered_models_with_cooldown(primary: str, now: float | None = None) -> list[str]:
    """Return fallback models with currently healthy models first, cooling models last."""
    ref = time.monotonic() if now is None else now
    models = _fallback_models(primary)
    healthy: list[str] = []
    cooling: list[tuple[float, str]] = []
    with _COOLDOWN_LOCK:
        for m in models:
            until = _MODEL_COOLDOWN_UNTIL.get(m, 0.0)
            if until > ref:
                cooling.append((until, m))
            else:
                healthy.append(m)
    cooling.sort(key=lambda item: item[0])
    return healthy + [m for _u, m in cooling]


def call_gemini_json(
    client: Any,
    primary_model: str,
    system_instruction: str,
    input_payload: Any,
    schema: dict[str, Any],
) -> dict[str, Any]:
    """Call Gemini Interactions API with model fallback, cooldown, and strict JSON schema."""
    last_exc: Exception | None = None
    for model_name in _ordered_models_with_cooldown(primary_model):
        req_timeout = 55.0 if model_name.startswith("gemma-") else 45.0
        try:
            inter = client.interactions.create(
                model=model_name,
                system_instruction=system_instruction,
                input=input_payload,
                store=False,
                timeout=req_timeout,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            with _COOLDOWN_LOCK:
                _MODEL_COOLDOWN_UNTIL.pop(model_name, None)
            return json.loads(inter.output_text or "{}")
        except Exception as exc:
            last_exc = exc
            if is_ai_overloaded_error(exc):
                with _COOLDOWN_LOCK:
                    _MODEL_COOLDOWN_UNTIL[model_name] = time.monotonic() + _MODEL_COOLDOWN_SECONDS
                logger.warning(
                    "Gemini model %s overloaded (%s); cooling down %ds and trying next fallback...",
                    model_name,
                    exc,
                    int(_MODEL_COOLDOWN_SECONDS),
                )
            else:
                logger.warning("Gemini model %s failed (%s); trying next fallback...", model_name, exc)
    assert last_exc is not None
    raise last_exc


def embed_text(client: Any, embed_model: str, text: str) -> list[float] | None:
    """Compute vector embedding via `gemini-embedding-001`, returning None on quota/error."""
    if not text.strip():
        return None
    try:
        resp = client.models.embed_content(model=embed_model, contents=text[:4000])
        embeddings = getattr(resp, "embeddings", None)
        if embeddings and len(embeddings) > 0:
            vals = getattr(embeddings[0], "values", None)
            if vals:
                return [float(v) for v in vals]
    except Exception as exc:
        logger.debug("Embedding skipped (%s); falling back to FTS5 only.", exc)
    return None


def _is_substantive_answer(ans: str) -> bool:
    norm = " ".join(ans.split()).strip()
    if len(norm) < 20:
        return False
    stripped = norm.rstrip("🙏😊🌹✅❤️👍 ")
    if stripped in _TRIVIAL_REPLIES:
        return False
    return True


def prepare_training_sets(
    pairs: list[RawQAPair],
) -> tuple[list[tuple[str, str, str, int, str]], list[dict[str, Any]], list[str]]:
    """
    Prepare:
      1. `raw_rows`: deduplicated substantive Q&A pairs for Layer A (`raw_qa` FTS5).
      2. `clusters`: ~220 high-signal representative Q&A clusters for Layer B Gemini distillation.
      3. `style_samples`: ~60 diverse supporter replies for `style_profile.md`.
    """
    pair_counts: Counter[tuple[str, str]] = Counter()
    pair_meta: dict[tuple[str, str], tuple[str, str]] = {}
    ans_to_questions: defaultdict[str, list[str]] = defaultdict(list)
    ans_freq: Counter[str] = Counter()

    for p in pairs:
        ans_norm = " ".join(p.answer_text.split()).strip()
        q_norm = " ".join(p.question_text.split()).strip()
        if not _is_substantive_answer(ans_norm) or len(q_norm) < 4:
            continue

        key = (q_norm, ans_norm)
        pair_counts[key] += 1
        if key not in pair_meta:
            pair_meta[key] = (p.chat_type, p.timestamp)

        ans_freq[ans_norm] += 1
        if q_norm not in ans_to_questions[ans_norm] and len(ans_to_questions[ans_norm]) < 3:
            ans_to_questions[ans_norm].append(q_norm)

    raw_rows: list[tuple[str, str, str, int, str]] = []
    for (q_norm, ans_norm), cnt in pair_counts.most_common():
        chat_type, ts = pair_meta[(q_norm, ans_norm)]
        raw_rows.append((chat_type, q_norm, ans_norm, cnt, ts))

    clusters: list[dict[str, Any]] = []
    used_prefixes: set[str] = set()

    # Top 120 most frequent answers
    for ans_norm, cnt in ans_freq.most_common(120):
        used_prefixes.add(ans_norm[:60])
        clusters.append(
            {
                "repeat_count": cnt,
                "sample_questions": " | ".join(ans_to_questions[ans_norm])[:600],
                "answer": ans_norm[:1000],
            }
        )

    # Plus up to 100 diverse long technical answers for long-tail coverage
    long_candidates = sorted(
        (ans for ans in ans_freq if len(ans) >= 90 and ans[:60] not in used_prefixes),
        key=len,
        reverse=True,
    )
    for ans_norm in long_candidates:
        prefix = ans_norm[:60]
        if prefix in used_prefixes:
            continue
        used_prefixes.add(prefix)
        clusters.append(
            {
                "repeat_count": ans_freq[ans_norm],
                "sample_questions": " | ".join(ans_to_questions[ans_norm])[:600],
                "answer": ans_norm[:1000],
            }
        )
        if len(clusters) >= 220:
            break

    # 60 diverse style samples (mix of top frequent + varied lengths)
    style_samples = [c["answer"] for c in clusters[:60]]
    return raw_rows, clusters, style_samples


def build_knowledge_base(
    pairs: list[RawQAPair],
    config: Config,
    db: SupportDatabase,
    *,
    client: Any | None = None,
    batch_size: int = 25,
    reset: bool = True,
) -> dict[str, Any]:
    """Distill raw Q&A pairs into Layer A (`raw_qa`), Layer B (`kb_entries`), `style_profile.md`, and exports."""
    if not pairs:
        raise ValueError("No Q&A pairs found to build knowledge base.")

    ai_client = client or genai.Client(api_key=config.gemini_api_key)
    if reset:
        db.clear_kb()
        db.clear_raw_qa()

    raw_rows, clusters, style_samples = prepare_training_sets(pairs)
    if not clusters:
        # Fallback for tiny synthetic test sets with short answers
        raw_rows = [(p.chat_type, p.question_text, p.answer_text, 1, p.timestamp) for p in pairs]
        clusters = [
            {"repeat_count": 1, "sample_questions": p.question_text[:600], "answer": p.answer_text[:1000]}
            for p in pairs
        ]
        style_samples = [p.answer_text for p in pairs[:60]]

    # Populate Layer A (full historical FTS5 archive)
    raw_inserted = db.bulk_insert_raw_qa(raw_rows)
    logger.info("Layer A: indexed %d unique substantive Q&A pairs into raw_qa.", raw_inserted)

    # 1. Generate personal Style Profile
    style_md = ""
    try:
        style_inter = None
        for model_name in _fallback_models(config.gemini_text_model):
            try:
                style_inter = ai_client.interactions.create(
                    model=model_name,
                    system_instruction=_STYLE_SYSTEM_INSTRUCTION,
                    input=json.dumps(style_samples, ensure_ascii=False),
                    store=False,
                    timeout=30.0,
                )
                break
            except Exception as exc:
                logger.warning("Style profile model %s failed (%s); trying next...", model_name, exc)
        if style_inter and style_inter.output_text:
            style_md = style_inter.output_text.strip()
    except Exception as exc:
        logger.warning("Could not generate style profile (%s); using default.", exc)

    if not style_md:
        style_md = "- لحن صمیمی، محترمانه و کاربردی با توضیح مرحله‌به‌مرحله.\n"

    config.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
    config.style_profile_path.write_text(style_md + "\n", encoding="utf-8")

    # 2. Distill Layer B batches into structured troubleshooting entries
    schema = {
        "type": "object",
        "properties": {
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "category": {"type": "string"},
                        "app_name": {"type": "string"},
                        "problem_summary": {"type": "string"},
                        "sample_questions": {"type": "string"},
                        "canonical_answer": {"type": "string"},
                        "keywords": {"type": "string"},
                        "source_count": {"type": "integer"},
                    },
                    "required": [
                        "category",
                        "app_name",
                        "problem_summary",
                        "sample_questions",
                        "canonical_answer",
                        "keywords",
                        "source_count",
                    ],
                },
            }
        },
        "required": ["entries"],
    }

    added_entries: list[KBEntry] = []
    total_batches = (len(clusters) + batch_size - 1) // batch_size
    for b_idx, start in enumerate(range(0, len(clusters), batch_size), 1):
        batch = clusters[start : start + batch_size]
        logger.info("Distilling Layer B batch %d/%d (%d clusters)...", b_idx, total_batches, len(batch))
        res = call_gemini_json(
            ai_client,
            config.gemini_text_model,
            _DISTILL_SYSTEM_INSTRUCTION,
            json.dumps(batch, ensure_ascii=False),
            schema,
        )
        for item in res.get("entries") or []:
            problem = str(item.get("problem_summary") or "").strip()
            answer = str(item.get("canonical_answer") or "").strip()
            if not problem or not answer:
                continue

            embed_input = f"{problem}\n{item.get('sample_questions', '')}\n{item.get('keywords', '')}"
            emb = embed_text(ai_client, config.gemini_embed_model, embed_input)

            entry = KBEntry(
                id=None,
                category=str(item.get("category") or "عمومی").strip(),
                app_name=str(item.get("app_name") or "").strip(),
                problem_summary=problem,
                sample_questions=str(item.get("sample_questions") or "").strip(),
                canonical_answer=answer,
                keywords=str(item.get("keywords") or "").strip(),
                source_count=max(1, int(item.get("source_count") or 1)),
                embedding=emb,
            )
            entry_id = db.add_entry(entry)
            entry.id = entry_id
            added_entries.append(entry)

        if b_idx < total_batches:
            time.sleep(1.5)

    # 3. Export human-readable JSON + Markdown summary
    export_data = [
        {
            "id": e.id,
            "category": e.category,
            "app_name": e.app_name,
            "problem_summary": e.problem_summary,
            "sample_questions": e.sample_questions,
            "canonical_answer": e.canonical_answer,
            "keywords": e.keywords,
            "source_count": e.source_count,
        }
        for e in added_entries
    ]
    config.kb_export_path.parent.mkdir(parents=True, exist_ok=True)
    config.kb_export_path.write_text(
        json.dumps(export_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    summary_path = config.data_dir / "kb_summary.md"
    lines = ["# خلاصه پایگاه دانش پشتیبانی فنی هوشمند\n"]
    lines.append(f"- **کل مکالمات جفت‌شده:** {len(pairs)}")
    lines.append(f"- **آرشیو تاریخی جستجوپذیر (Layer A):** {raw_inserted} مورد یکتا")
    lines.append(f"- **مسائل دسته‌بندی‌شده (Layer B):** {len(added_entries)} موضوع اصلی\n")
    for e in sorted(added_entries, key=lambda x: x.source_count, reverse=True)[:40]:
        app_part = f" ({e.app_name})" if e.app_name else ""
        lines.append(f"### [{e.category}]{app_part} — {e.problem_summary} *(تکرار: {e.source_count})*")
        lines.append(f"{e.canonical_answer}\n")
    summary_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "raw_pairs": len(pairs),
        "raw_qa_indexed": raw_inserted,
        "kb_entries": len(added_entries),
        "style_profile": str(config.style_profile_path),
        "kb_export": str(config.kb_export_path),
        "kb_summary": str(summary_path),
    }
