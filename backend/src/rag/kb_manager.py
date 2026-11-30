"""
KnowledgeBaseManager — multi-KB management with BM25 + Vector + RRF fusion.

Manages multiple knowledge bases, each with its own:
- ChromaDB collection
- Embedding model
- BM25 index
- Chunk method (hybrid / agent)
"""

import os
import re
import time
import uuid
import pickle
import asyncio
import logging
import math
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Optional
from dataclasses import dataclass

from sqlalchemy import func, or_
from sqlalchemy.orm import Session as DBSession

from app.db.models import KnowledgeBase, KnowledgeDoc, BigChunk
from app.db.database import SessionLocal
from app.api.auth import encrypt_key, decrypt_key

from src.rag.vector_store import HardwareVectorStore, SearchResult
from src.rag.document_loader import CHROMA_DIR
from src.config.settings import settings

logger = logging.getLogger(__name__)

# ─── Paths ───
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
_DATA_DIR = _BACKEND_DIR / "data"
BUILTIN_KB_DIR = _DATA_DIR / "builtin_kb"
USER_CHROMA_DIR = Path(settings.chroma_persist_dir)
BM25_DIR = _DATA_DIR / "bm25"

BUILTIN_KB_ID = "builtin-001"
BUILTIN_KB_NAME = "硬件手册库"

# Allowed small_chunk_size values for large-chunk subdivision
ALLOWED_SMALL_CHUNK_SIZES: tuple[int, ...] = (500, 800, 1200, 2000)

# Reranker thresholds are configurable via settings (env vars).
# bge-reranker-base outputs RAW LOGITS (can be negative), not probabilities.
# Relevant technical chunks often have logits in [-2, 5]; a 0.1 threshold was
# too aggressive and dropped valid chunks, causing context=0 regressions.
# -2.0 corresponds to sigmoid ≈ 0.12 (cross-encoder judges ~12% relevant),
# filtering only obviously irrelevant chunks (e.g. table/config chunks that RRF
# ranked highly but the cross-encoder flags as off-topic).
_RERANKER_MIN_SCORE: float = settings.reranker_min_score

# Minimum number of chunks to retain after reranker filtering. If filtering
# drops below this floor, top-N from reranked order is kept to avoid a thin
# result set that would starve the LLM of context.
_RERANKER_MIN_KEEP: int = settings.reranker_min_keep

# Single-source penalty: chunks only hit by BM25 (no vector semantic match)
# get dampened — BM25 is relative scoring (top-1=1.0), less reliable than
# cosine absolute similarity. Prevents BM25-only chunks from showing 100%.
_BM25_ONLY_PENALTY: float = 0.85

# Soft-normalize factor for BM25 scores: top-1 → ~0.87 instead of 1.0, so
# BM25 scores stay comparable to cosine similarity (0-1 absolute) in RRF fusion.
_BM25_NORM_FACTOR: float = 1.15
_SEARCH_CACHE_REVISION = 0
_SEARCH_CACHE_REVISION_LOCK = threading.Lock()
_SEARCHABLE_DOCUMENT_SCOPE: ContextVar[tuple[str, frozenset[str]] | None] = ContextVar(
    "searchable_document_scope", default=None,
)
_RETRIEVER_SEARCH_SIGNATURE: ContextVar[tuple | None] = ContextVar(
    "retriever_search_signature", default=None,
)
# A loaded CPU cross-encoder may take tens of seconds on a large candidate set.
# Bound it so a slow prediction cannot wedge the SSE request or health check.
_RERANKER_TIMEOUT_S: float = 20.0


def validate_small_chunk_size(size: int) -> bool:
    """Return True if size is in allowed small chunk sizes."""
    return size in ALLOWED_SMALL_CHUNK_SIZES


@dataclass
class FusedResult:
    """A single search result after RRF fusion."""

    content: str
    metadata: dict
    score: float
    doc_id: str
    kb_id: str
    kb_name: str
    rank_score: float | None = None


# Reranker score blending weights for internal ordering. Display scores remain
# the original vector/BM25 relevance values and are never used as rank scores.
_RERANKER_WEIGHT: float = 0.7
_RRF_WEIGHT: float = 0.3


def _sigmoid(logit: float) -> float:
    """Numerically stable sigmoid for reranker raw logits."""
    if logit >= 0:
        return 1.0 / (1.0 + math.exp(-logit))
    exp_val = math.exp(logit)
    return exp_val / (1.0 + exp_val)


def _blend_reranker_score(rrf_score: float, raw_logit: float) -> float:
    """Blend the cross-encoder score with the actual RRF score for ordering."""
    return _RERANKER_WEIGHT * _sigmoid(raw_logit) + _RRF_WEIGHT * rrf_score


def _apply_reranker_score(
    results: list[FusedResult], kept: list[tuple[int, float]]
) -> list[FusedResult]:
    """Write blended internal rank scores without changing display scores."""
    seen: set[int] = set()
    updates: list[tuple[FusedResult, float]] = []
    for i, raw_score in kept:
        if isinstance(i, bool) or not isinstance(i, int) or i < 0 or i >= len(results):
            raise ValueError("reranker returned an invalid result index")
        if i in seen:
            raise ValueError("reranker returned a duplicate result index")
        seen.add(i)
        r = results[i]
        rrf_score = r.rank_score if r.rank_score is not None else 0.0
        updates.append((r, _blend_reranker_score(rrf_score, raw_score)))
    for result, rank_score in updates:
        result.rank_score = rank_score
    return [result for result, _ in updates]


def _rank_order_key(result: FusedResult) -> tuple[float, str, str, str, str, str]:
    """Sort by internal rank, then stable identity rather than database order."""
    rank_score = result.rank_score
    chunk_index = (result.metadata or {}).get("chunk_index")
    return (
        -float(rank_score) if rank_score is not None else math.inf,
        str(result.kb_id or ""),
        str(result.doc_id or ""),
        str(chunk_index if chunk_index is not None else ""),
        str((result.metadata or {}).get("big_chunk_id") or ""),
        str((result.metadata or {}).get("small_chunk_id") or ""),
    )


class BM25Index:
    """BM25 index using jieba tokenization (lazy-loaded)."""

    # Regex protecting compound tech terms from jieba fragmentation.
    # Pure jieba.lcut splits GPIOx_MODER → ['GPIO','x','_','MODER'] and
    # SWJ-DP → ['SWJ','-','DP'], which breaks BM25 exact-match for register
    # table queries (stm32f4-q005/q006 root cause).
    _TECH_TERM_RE = re.compile(
        r'[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+'  # GPIOx_MODER, SWJ-DP, Deep-sleep
        r'|[A-Z]{2,}[A-Za-z0-9]*'                       # MODER, AFRL, PA13, OSPEEDR
    )

    @classmethod
    def _tokenize_for_bm25(cls, text: str) -> list[str]:
        """Tokenize preserving compound tech terms as whole tokens.

        Regex extracts tech terms first; remaining Chinese/mixed text goes
        through jieba.lcut. Keeps MODERy/PA13/OSPEEDR intact (jieba already
        handles them) and fixes GPIOx_MODER/SWJ-DP/Deep-sleep fragmentation.
        """
        import jieba
        parts: list[str] = []
        pos = 0
        for m in cls._TECH_TERM_RE.finditer(text):
            parts += [t for t in jieba.lcut(text[pos:m.start()]) if t.strip()]
            parts.append(m.group())
            pos = m.end()
        parts += [t for t in jieba.lcut(text[pos:]) if t.strip()]
        return parts

    # Hardware terms that jieba would otherwise split into fragments.
    # Adding them to jieba's dictionary ensures exact-match for BM25.
    _HARDWARE_TERMS = [
        # Chip families
        "STM32", "STM32F1", "STM32F4", "STM32H7", "STM32G4", "STM32L4",
        "ESP32", "ESP32-S3", "ESP32-C3", "ESP32-C6", "ESP8266",
        "Arduino", "Raspberry", "RP2040", "GD32", "CH32", "N32",
        # Protocols
        "I2C", "IIC", "SPI", "UART", "USART", "CAN", "USB", "DMA",
        "PWM", "ADC", "DAC", "GPIO", "JTAG", "SWD", "QSPI",
        # Packages
        "LQFP", "QFN", "BGA", "SOP", "TSSOP", "MSOP",
        # Units
        "MHz", "GHz", "kHz", "kbyte", "Mbyte",
        # Common modules
        "MPU6050", "BME280", "DHT22", "DHT11", "OLED", "SSD1306",
        "WS2812", "NEOPIXEL", "HC-SR04", "INA219", "MAX7219",
        # Concepts
        "Strapping", "Bootloader", "Flash", "EEPROM", "Watchdog",
        "Interrupt", "Timer", "Counter", "Oscillator", "Crystal",
        "Pull-up", "Pull-down", "Open-drain", "Push-pull",
        "HAL", "LL", "CMSIS", "FreeRTOS", "Arduino",
        # Sensors
        "BMP280", "SHT30", "AHT20", "SHTC3", "CCS811", "MAX30102",
        "HX711", "DS18B20", "BNO055", "SGP30",
        # Displays
        "ST7789", "ILI9341", "SH1106", "TFT", "E-Paper", "LVGL", "u8g2",
        # Power
        "AMS1117", "TPS63031", "MP1584", "LM2596", "TP4056", "DW01", "FS8205A",
        # Communication
        "LoRa", "NB-IoT", "Zigbee", "Bluetooth", "BLE", "NFC", "MQTT", "CoAP",
        # Embedded Linux
        "Device-Tree", "DTB", "U-Boot", "MTD", "Yocto", "Buildroot",
        # STM32 new series
        "STM32F0", "STM32F7", "STM32L0", "STM32G0", "STM32WB", "STM32MP1",
        # ESP new series
        "ESP32-S2", "ESP32-H2", "ESP32-P4",
        # Toolchains
        "OpenOCD", "ST-Link", "J-Link", "PlatformIO", "STM32CubeIDE", "Keil", "IAR",
        # Protocol supplements
        "1-Wire", "I2S", "SMBus", "CAN-FD", "Modbus", "RS485", "RS232",
    ]

    _dict_loaded = False

    def __init__(self, corpus: list[str], metadatas: list[dict] | None = None,
                 k1: float = 1.5, b: float = 0.75):
        self.corpus = corpus
        self.metadatas = metadatas or [{} for _ in corpus]
        self._k1 = k1
        self._b = b
        self._bm25 = None
        self._tokenized = None

    @classmethod
    def _load_hardware_dict(cls):
        """Load hardware terms into jieba dictionary (once per process)."""
        if cls._dict_loaded:
            return
        import jieba
        for term in cls._HARDWARE_TERMS:
            jieba.add_word(term, freq=1000)
        cls._dict_loaded = True

    def _ensure_index(self):
        if self._bm25 is not None:
            return
        import jieba  # Lazy load (~2s first time)
        from rank_bm25 import BM25Okapi

        self._load_hardware_dict()
        self._tokenized = [self._tokenize_for_bm25(doc) for doc in self.corpus]
        self._bm25 = BM25Okapi(self._tokenized, k1=self._k1, b=self._b)
        logger.info(f"BM25 index built: {len(self.corpus)} docs, k1={self._k1}, b={self._b}")

    def search(self, query: str, k: int) -> list[tuple[int, float]]:
        """Return top-k (doc_index, score)."""
        self._ensure_index()
        self._load_hardware_dict()

        tokenized_query = self._tokenize_for_bm25(query)
        scores = self._bm25.get_scores(tokenized_query)
        # Sort by score descending
        ranked = sorted(enumerate(scores), key=lambda x: x[1], reverse=True)
        return ranked[:k]

    def save(self, path: Path):
        """Save BM25 index to disk."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_index()
        with open(path, "wb") as f:
            pickle.dump({
                "corpus": self.corpus,
                "tokenized": self._tokenized,
                "metadatas": self.metadatas,
                "k1": self._k1,
                "b": self._b,
            }, f)

    @classmethod
    def load(cls, path: Path) -> "BM25Index":
        """Load BM25 index from disk."""
        with open(path, "rb") as f:
            data = pickle.load(f)
        # Old pkls without k1/b default to 1.5/0.75
        k1 = data.get("k1", 1.5)
        b = data.get("b", 0.75)
        idx = cls(data["corpus"], data.get("metadatas"), k1=k1, b=b)
        idx._tokenized = data["tokenized"]
        # Rebuild BM25 from tokenized corpus
        from rank_bm25 import BM25Okapi
        idx._bm25 = BM25Okapi(data["tokenized"], k1=k1, b=b)
        return idx


def _make_rrf_key(r: SearchResult, fallback_idx: int) -> str:
    """Build a dedup key for RRF fusion: 'doc_id#chunk_index'.

    Handles chunk_index being None (explicitly set) by falling back to
    fallback_idx. Without this, dict.get('chunk_index', i) returns None
    (not i) when the key exists with value None, causing the same chunk
    to be split into separate entries across vector/BM25 lists.
    """
    ci = r.metadata.get("chunk_index")
    if ci is None:
        ci = fallback_idx
    return f"{r.doc_id}#{ci}"


def _row_to_doc_dict(doc: "KnowledgeDoc", kb: "KnowledgeBase") -> dict:
    """Flatten a (KnowledgeDoc, KnowledgeBase) row into a dict for list_all_docs.

    T3 rag-retrieval-efficiency §1B: returns the fields the Agent needs to
    pick a doc_filter — title (filename) + chunk_count + kb_name.
    """
    return {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "category": doc.category or "",
        "file_type": doc.file_type or "",
        "chunk_count": doc.chunk_count or 0,
        "kb_id": kb.id,
        "kb_name": kb.name,
    }


# T3 rag-retrieval-efficiency §2C: doc_filter pool multiplier.
# When a doc_filter is set, vector and BM25 fetch k * this multiplier so the
# post-fusion filter still has enough candidates to fill the top-k.
_DOC_FILTER_POOL_MULTIPLIER: int = 3


def _matches_doc_filter(metadata: dict, doc_id: str, doc_filter: str) -> bool:
    """Return True if a chunk's title or doc_id contains doc_filter (case-insensitive).

    T3 rag-retrieval-efficiency §2C. We match both fields because:
    - title is the human-readable filename (esp32-s3_datasheet.pdf)
    - doc_id may also embed the name (baseline-esp32-s3-datasheet-v2)
    Matching either ensures the filter works regardless of which field the
    ingestion pipeline populated.
    """
    if not doc_filter:
        return True
    needle = doc_filter.lower()
    title = (metadata.get("title") or "").lower()
    meta_doc_id = (metadata.get("doc_id") or "").lower()
    result_doc_id = (doc_id or "").lower()
    return needle in title or needle in meta_doc_id or needle in result_doc_id


def rrf_fusion(
    vector_results: list[SearchResult],
    bm25_results: list[SearchResult],
    constant_k: int = 60,
) -> list[SearchResult]:
    """
    Reciprocal Rank Fusion: uses RRF for *ranking*, but preserves the original
    0-1 similarity scores for *display*.

    RRF score = sum(1/(k + rank_v + 1)) + sum(1/(k + rank_b + 1))
    Display score = average(vector_cosine, bm25_normalized) — both are 0-1.

    Args:
        vector_results: Results from vector search (cosine 0-1), sorted by score.
        bm25_results: Results from BM25 search (normalized 0-1), sorted by score.
        constant_k: RRF constant (default 60, must be >= 1).

    Returns:
        Fused results sorted by RRF score, with original 0-1 scores restored.
    """
    # P1: Validate constant_k to prevent division by zero or negative RRF scores
    if constant_k < 1:
        logger.warning(f"[RRF] constant_k={constant_k} is too small, clamping to 1")
        constant_k = 1

    # ── Diagnostic logging: input summary ──
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            f"[RRF] Input: vector={len(vector_results)} results, "
            f"bm25={len(bm25_results)} results, k={constant_k}"
        )
        for i, r in enumerate(vector_results[:5]):
            logger.debug(
                f"[RRF]   v[{i}] doc={r.doc_id} chunk={r.metadata.get('chunk_index', '?')} "
                f"score={r.score:.4f}"
            )
        for i, r in enumerate(bm25_results[:5]):
            logger.debug(
                f"[RRF]   b[{i}] doc={r.doc_id} chunk={r.metadata.get('chunk_index', '?')} "
                f"score={r.score:.4f}"
            )

    # Build rank maps + original score maps by doc_id + chunk_index
    v_rank: dict[str, int] = {}
    v_orig: dict[str, float] = {}
    for i, r in enumerate(vector_results):
        key = _make_rrf_key(r, i)
        v_rank[key] = i
        v_orig[key] = r.score

    b_rank: dict[str, int] = {}
    b_orig: dict[str, float] = {}
    for i, r in enumerate(bm25_results):
        key = _make_rrf_key(r, i)
        b_rank[key] = i
        b_orig[key] = r.score

    # Collect all unique results (use same key logic as rank maps)
    all_results: dict[str, SearchResult] = {}
    for i, r in enumerate(vector_results):
        key = _make_rrf_key(r, i)
        all_results[key] = r
    for i, r in enumerate(bm25_results):
        key = _make_rrf_key(r, i)
        if key not in all_results:
            all_results[key] = r

    # Compute RRF scores for ranking; preserve original 0-1 scores for display
    scored: list[tuple[float, float, SearchResult]] = []
    for key, result in all_results.items():
        rrf_score = 0.0
        orig_scores: list[float] = []
        source_parts: list[str] = []

        if key in v_rank:
            v_contrib = 1.0 / (constant_k + v_rank[key] + 1)
            rrf_score += v_contrib
            orig_scores.append(v_orig[key])
            source_parts.append(f"v(rank={v_rank[key]},contrib={v_contrib:.5f},score={v_orig[key]:.4f})")

        if key in b_rank:
            b_contrib = 1.0 / (constant_k + b_rank[key] + 1)
            rrf_score += b_contrib
            orig_scores.append(b_orig[key])
            source_parts.append(
                f"b(rank={b_rank[key]},contrib={b_contrib:.5f},score={b_orig[key]:.4f}[avg])"
            )

        # Average of collected scores (vector + BM25) instead of max — prevents
        # BM25 top-1 (normalized to 1.0) from propagating directly to display score.
        orig_score = sum(orig_scores) / len(orig_scores) if orig_scores else 0.0

        # Single-source penalty: chunk only hit by BM25 (no vector semantic match)
        # gets dampened — BM25 is relative scoring (top-1=1.0), less reliable than
        # cosine absolute similarity. Prevents BM25-only chunks from showing 100%.
        if key in b_rank and key not in v_rank:
            orig_score *= _BM25_ONLY_PENALTY

        # P1: Clamp orig_score to 0-1 to defend against negative BM25 scores
        # (rank_bm25 can return negatives for very short docs) or negative cosine.
        orig_score = max(0.0, min(1.0, orig_score))

        scored.append((rrf_score, orig_score, result))

        # ── Diagnostic logging: per-result RRF computation ──
        if logger.isEnabledFor(logging.DEBUG):
            content_preview = result.content[:50].replace("\n", " ")
            penalty_tag = f" [bm25-only ×{_BM25_ONLY_PENALTY}]" if (key in b_rank and key not in v_rank) else ""
            logger.debug(
                f"[RRF] key={key} | rrf={rrf_score:.5f} | orig={orig_score:.4f}{penalty_tag} | "
                f"{' + '.join(source_parts)} | {content_preview}"
            )

    # Sort by RRF score for ranking
    scored.sort(key=lambda x: (-x[0], _make_rrf_key(x[2], 0)))

    # ── Diagnostic logging: final ranking ──
    if logger.isEnabledFor(logging.DEBUG) and scored:
        logger.debug(f"[RRF] Output: {len(scored)} fused results (sorted by RRF score)")
        for rank, (rrf_s, orig_s, r) in enumerate(scored[:10]):
            logger.debug(
                f"[RRF]   #{rank} doc={r.doc_id} chunk={r.metadata.get('chunk_index', '?')} "
                f"rrf={rrf_s:.5f} display_score={orig_s:.4f}"
            )

    # Return with original 0-1 scores restored (not RRF scores)
    return [
        SearchResult(
            content=r.content,
            metadata=r.metadata,
            score=orig_score,
            doc_id=r.doc_id,
            rank_score=rrf_score,
        )
        for rrf_score, orig_score, r in scored
    ]


class KnowledgeBaseManager:
    """Manages multiple knowledge bases: creation, deletion, search routing."""

    def __init__(self, db_session_factory=SessionLocal):
        self._db_factory = db_session_factory
        self._stores: dict[str, HardwareVectorStore] = {}  # kb_id → store
        self._bm25_indices: dict[str, BM25Index] = {}  # kb_id → BM25
        self._bm25_stale: set[str] = set()  # kb_ids needing BM25 rebuild

    def invalidate_search_cache(self) -> None:
        """Advance the local search-content revision after a mutation."""
        global _SEARCH_CACHE_REVISION
        with _SEARCH_CACHE_REVISION_LOCK:
            _SEARCH_CACHE_REVISION += 1

    def get_search_cache_signature(self, kb_ids: Optional[list[str]] = None) -> tuple:
        """Return a signature covering enabled KBs and their document eligibility state."""
        db = self._db_factory()
        try:
            if kb_ids:
                requested_ids = sorted(set(kb_ids))
                rows = (
                    db.query(KnowledgeBase.id, KnowledgeBase.enabled, KnowledgeBase.name)
                    .filter(KnowledgeBase.id.in_(requested_ids))
                    .all()
                )
                by_id = {row.id: (bool(row.enabled), row.name) for row in rows}
                scope = tuple(
                    (kb_id, *by_id.get(kb_id, (False, None)))
                    for kb_id in requested_ids
                )
                enabled_ids = [
                    kb_id for kb_id in requested_ids
                    if by_id.get(kb_id, (False, None))[0]
                ]
            else:
                rows = (
                    db.query(KnowledgeBase.id, KnowledgeBase.name)
                    .filter(KnowledgeBase.enabled == True)
                    .order_by(KnowledgeBase.id)
                    .all()
                )
                scope = tuple((row.id, row.name) for row in rows)
                enabled_ids = [row.id for row in rows]

            document_rows = []
            if enabled_ids:
                document_rows = (
                    db.query(KnowledgeDoc)
                    .filter(KnowledgeDoc.kb_id.in_(enabled_ids))
                    .order_by(KnowledgeDoc.kb_id, KnowledgeDoc.doc_id)
                    .all()
                )
            document_state = tuple(
                (row.kb_id, row.doc_id, row.status, bool(row.error_message))
                for row in document_rows
            )
        finally:
            db.close()

        with _SEARCH_CACHE_REVISION_LOCK:
            revision = _SEARCH_CACHE_REVISION
        return revision, scope, document_state

    def _get_searchable_document_ids(
        self, kb_ids: list[str],
    ) -> dict[str, frozenset[str]]:
        """Read the exact indexed, error-free document IDs for enabled KB scope.

        A query failure is deliberately allowed to propagate so callers cannot
        fall back to searching every vector or BM25 candidate.
        """
        scoped_ids = tuple(dict.fromkeys(kb_ids))
        searchable: dict[str, set[str]] = {kb_id: set() for kb_id in scoped_ids}
        if not scoped_ids:
            return {kb_id: frozenset() for kb_id in scoped_ids}

        db = self._db_factory()
        try:
            rows = (
                db.query(KnowledgeDoc)
                .filter(KnowledgeDoc.kb_id.in_(scoped_ids))
                .filter(KnowledgeDoc.status == "indexed")
                .filter(or_(KnowledgeDoc.error_message.is_(None), KnowledgeDoc.error_message == ""))
                .all()
            )
            for row in rows:
                row_kb_id = getattr(row, "kb_id", None)
                doc_id = getattr(row, "doc_id", None)
                if row_kb_id in searchable and isinstance(doc_id, str) and doc_id:
                    searchable[row_kb_id].add(doc_id)
        finally:
            db.close()

        return {kb_id: frozenset(doc_ids) for kb_id, doc_ids in searchable.items()}

    def _capture_searchable_document_scope(
        self, kb_id: str,
    ) -> tuple[tuple, frozenset[str]]:
        """Capture an enabled KB's eligible docs and verify the read was stable."""
        before = self.get_search_cache_signature([kb_id])
        if not isinstance(before, tuple) or len(before) < 2:
            raise RuntimeError("cannot verify knowledge-base search scope")

        scope = before[1]
        enabled = any(
            isinstance(entry, tuple)
            and len(entry) >= 2
            and entry[0] == kb_id
            and bool(entry[1])
            for entry in scope
        ) if isinstance(scope, tuple) else False
        if not enabled:
            return before, frozenset()

        searchable_doc_ids = self._get_searchable_document_ids([kb_id]).get(
            kb_id, frozenset(),
        )
        after = self.get_search_cache_signature([kb_id])
        if after != before:
            raise RuntimeError("document eligibility changed while opening the search scope")
        return after, searchable_doc_ids

    # ═══════════════════════════════════════
    # KB CRUD
    # ═══════════════════════════════════════

    def create_kb(
        self,
        name: str,
        chunk_method: str = "hybrid",
        small_chunk_size: Optional[int] = None,
        embedding_model: str = "text-embedding-3-small",
        embedding_base_url: str = "",
        embedding_api_key: str = "",
        agent_chunker_model: str = "gpt-4o-mini",
        agent_chunker_base_url: str = "https://api.openai.com/v1",
        agent_chunker_api_key: str = "",
        context_window: int = 256000,
        description: str = "",
    ) -> KnowledgeBase:
        """Create a new knowledge base."""
        kb_id = f"kb-{uuid.uuid4().hex[:8]}"
        collection_name = f"kb_{kb_id.replace('-', '_')}"

        # Encrypt API keys
        emb_key_enc = encrypt_key(embedding_api_key) if embedding_api_key else None
        agent_key_enc = encrypt_key(agent_chunker_api_key) if agent_chunker_api_key else None

        # Normalize small_chunk_size: None → default 800 (model default)
        effective_chunk_size = small_chunk_size if validate_small_chunk_size(small_chunk_size) else 800

        db = self._db_factory()
        try:
            kb = KnowledgeBase(
                id=kb_id,
                name=name,
                description=description,
                collection_name=collection_name,
                chunk_method=chunk_method,
                small_chunk_size=effective_chunk_size,
                embedding_model=embedding_model,
                embedding_base_url=embedding_base_url or None,
                embedding_api_key_encrypted=emb_key_enc,
                agent_chunker_model=agent_chunker_model,
                agent_chunker_base_url=agent_chunker_base_url,
                agent_chunker_api_key_encrypted=agent_key_enc,
                context_window=context_window,
                enabled=True,
                is_builtin=False,
            )
            db.add(kb)
            db.commit()
            db.refresh(kb)
            self.invalidate_search_cache()
            logger.info(f"Created KB: {kb_id} ({name})")
            return kb
        finally:
            db.close()

    def _kb_has_data(self, db: DBSession, kb_id: str) -> bool:
        """Check if KB has any indexed documents."""
        count = db.query(KnowledgeDoc).filter(KnowledgeDoc.kb_id == kb_id).count()
        return count > 0

    def _validate_embedding_model_change(
        self, db: DBSession, kb_id: str, old_model: str, new_model: str
    ) -> None:
        """Reject embedding model switch when KB already has vector data."""
        if new_model == old_model:
            return
        if self._kb_has_data(db, kb_id):
            raise ValueError(
                "切换 embedding 模型需要先删除知识库中所有文档后重新上传"
            )

    def update_kb_config(
        self,
        kb_id: str,
        embedding_model: Optional[str] = None,
        embedding_base_url: Optional[str] = None,
        embedding_api_key: Optional[str] = None,
        agent_chunker_model: Optional[str] = None,
        agent_chunker_base_url: Optional[str] = None,
        agent_chunker_api_key: Optional[str] = None,
        chunk_method: Optional[str] = None,
        small_chunk_size: Optional[int] = None,
        context_window: Optional[int] = None,
        description: Optional[str] = None,
    ) -> Optional[KnowledgeBase]:
        """Update KB configuration. Pass None to skip a field.
        For api_key fields, pass empty string to CLEAR, None to KEEP existing.
        Invalidates store cache so next access creates a fresh store.
        """
        db = self._db_factory()
        try:
            kb = db.query(KnowledgeBase).filter(KnowledgeBase.id == kb_id).first()
            if not kb:
                return None

            if embedding_model is not None:
                self._validate_embedding_model_change(db, kb_id, kb.embedding_model, embedding_model)
                kb.embedding_model = embedding_model
            if embedding_base_url is not None:
                kb.embedding_base_url = embedding_base_url or None
            if embedding_api_key is not None:
                kb.embedding_api_key_encrypted = encrypt_key(embedding_api_key) if embedding_api_key else None
            if agent_chunker_model is not None:
                kb.agent_chunker_model = agent_chunker_model
            if agent_chunker_base_url is not None:
                kb.agent_chunker_base_url = agent_chunker_base_url
            if agent_chunker_api_key is not None:
                kb.agent_chunker_api_key_encrypted = encrypt_key(agent_chunker_api_key) if agent_chunker_api_key else None
            if chunk_method is not None:
                kb.chunk_method = chunk_method
            if small_chunk_size is not None:
                kb.small_chunk_size = small_chunk_size
            if context_window is not None:
                kb.context_window = context_window
            if description is not None:
                kb.description = description

            db.commit()
            db.refresh(kb)

            # Invalidate store cache — next _get_store will create fresh store with new config
            self._stores.pop(kb_id, None)
            # Note: BM25 index is not invalidated here because BM25 only depends
            # on the text corpus (not embedding config), which hasn't changed.
            self.invalidate_search_cache()

            logger.info(f"Updated KB config: {kb_id} (cache invalidated)")
            return kb
        finally:
            db.close()

    def list_kbs(self) -> list[dict]:
        """List all knowledge bases with stats.

        Single GROUP BY query (no N+1): one outerjoin + group_by fetches
        every KB together with its doc_count and chunk_sum. Previously this
        ran 1 + 2N queries (N = number of KBs); now it runs exactly 1.
        """
        db = self._db_factory()
        try:
            rows = (
                db.query(
                    KnowledgeBase,
                    func.count(KnowledgeDoc.id).label("doc_count"),
                    func.coalesce(func.sum(KnowledgeDoc.chunk_count), 0).label("chunk_sum"),
                )
                .outerjoin(KnowledgeDoc, KnowledgeDoc.kb_id == KnowledgeBase.id)
                .group_by(KnowledgeBase.id)
                .order_by(KnowledgeBase.created_at.desc())
                .all()
            )
            result = []
            for kb, doc_count, chunk_sum in rows:
                result.append({
                    "id": kb.id,
                    "name": kb.name,
                    "description": kb.description or "",
                    "collection_name": kb.collection_name,
                    "chunk_method": kb.chunk_method,
                    "small_chunk_size": kb.small_chunk_size or 800,
                    "embedding_model": kb.embedding_model,
                    "embedding_base_url": kb.embedding_base_url or "",
                    "agent_chunker_model": kb.agent_chunker_model,
                    "agent_chunker_base_url": kb.agent_chunker_base_url or "",
                    "context_window": kb.context_window or 0,
                    "enabled": kb.enabled,
                    "is_builtin": kb.is_builtin,
                    "doc_count": doc_count,
                    "chunk_count": chunk_sum,
                    "created_at": kb.created_at.isoformat() if kb.created_at else "",
                })
            return result
        finally:
            db.close()

    def list_all_docs(self, kb_ids: Optional[list[str]] = None) -> list[dict]:
        """List documents across enabled KBs (T3 rag-retrieval-efficiency §1B).

        Lets the Agent discover what documents exist before searching, so it
        can pick the right doc_filter instead of blind-querying 9 times.

        Args:
            kb_ids: Optional filter; None/empty = all enabled KBs.

        Returns:
            List of dicts: {doc_id, title, category, file_type, chunk_count,
            kb_id, kb_name}.
        """
        db = self._db_factory()
        try:
            q = (
                db.query(KnowledgeDoc, KnowledgeBase)
                .join(KnowledgeBase, KnowledgeDoc.kb_id == KnowledgeBase.id)
                .filter(KnowledgeBase.enabled == True)
            )
            if kb_ids:
                q = q.filter(KnowledgeBase.id.in_(kb_ids))
            rows = q.order_by(KnowledgeBase.name, KnowledgeDoc.title).all()
            return [_row_to_doc_dict(doc, kb) for doc, kb in rows]
        finally:
            db.close()

    def get_kb(self, kb_id: str) -> Optional[KnowledgeBase]:
        """Get a single KB by ID."""
        db = self._db_factory()
        try:
            return db.query(KnowledgeBase).filter(KnowledgeBase.id == kb_id).first()
        finally:
            db.close()

    def delete_kb(self, kb_id: str) -> bool:
        """Delete KB: DB record + ChromaDB collection + BM25 index."""
        db = self._db_factory()
        mutation_started = False
        try:
            kb = db.query(KnowledgeBase).filter(KnowledgeBase.id == kb_id).first()
            if not kb:
                return False
            if kb.is_builtin:
                raise ValueError("Cannot delete builtin knowledge base")

            self.invalidate_search_cache()
            mutation_started = True

            # Delete ChromaDB collection first; keep DB rows when it fails.
            store = self._get_store(kb)
            if store:
                try:
                    collection_deleted = store.delete_collection()
                except Exception:
                    logger.exception("ChromaDB collection delete failed for KB %s", kb_id)
                    return False
                if collection_deleted is False:
                    logger.warning("ChromaDB collection delete failed for KB %s", kb_id)
                    return False

            # Delete DB rows in one transaction.
            db.query(KnowledgeDoc).filter(KnowledgeDoc.kb_id == kb_id).delete()
            db.query(BigChunk).filter(BigChunk.kb_id == kb_id).delete(
                synchronize_session=False,
            )
            db.delete(kb)
            db.commit()

            # Delete BM25 index file after the DB commit.
            bm25_path = BM25_DIR / f"{kb.collection_name}.pkl"
            if bm25_path.exists():
                try:
                    bm25_path.unlink()
                except Exception:
                    logger.warning("Failed to delete BM25 index for KB %s", kb_id)

            # Clear caches
            self._stores.pop(kb_id, None)
            self._bm25_indices.pop(kb_id, None)
            self._bm25_stale.discard(kb_id)

            logger.info(f"Deleted KB: {kb_id}")
            return True
        finally:
            if mutation_started:
                self.invalidate_search_cache()
            db.close()

    def toggle_kb(self, kb_id: str, enabled: bool) -> bool:
        """Toggle KB search on/off."""
        db = self._db_factory()
        try:
            kb = db.query(KnowledgeBase).filter(KnowledgeBase.id == kb_id).first()
            if not kb:
                return False
            kb.enabled = enabled
            db.commit()
            self.invalidate_search_cache()
            logger.info(f"KB {kb_id} enabled={enabled}")
            return True
        finally:
            db.close()

    # ═══════════════════════════════════════
    # Ingest
    # ═══════════════════════════════════════

    def ingest_chunks(self, kb_id: str, chunks: list, doc_id: str) -> int:
        """Ingest pre-chunked data into KB's ChromaDB + rebuild BM25 eagerly.

        Delegates to HardwareVectorStore.ingest_chunks() which handles
        embedding checks and metadata enrichment.

        P2-3: BM25 is rebuilt eagerly here (ingest runs in a background task,
        so this doesn't block user requests). This avoids blocking the next
        search with a synchronous BM25 rebuild.
        """
        kb = self.get_kb(kb_id)
        if not kb:
            raise ValueError(f"KB not found: {kb_id}")

        store = self._get_store(kb)
        if not store:
            logger.warning(f"No store for KB {kb_id}, skipping ingest")
            return 0

        # Inject kb_id into each chunk's metadata so it's persisted in ChromaDB
        for chunk in chunks:
            if hasattr(chunk, "metadata") and isinstance(chunk.metadata, dict):
                chunk.metadata["kb_id"] = kb_id

        # Dedup by (fingerprint, section_title) before ingest (Task 2: dup root cause fix)
        # Same content in same section should only be ingested once
        seen_keys: set = set()
        unique_chunks: list = []
        for chunk in chunks:
            fp = getattr(chunk, "fingerprint", "") or ""
            section = ""
            if hasattr(chunk, "metadata") and isinstance(chunk.metadata, dict):
                section = chunk.metadata.get("section_title", "") or ""
            if hasattr(chunk, "section_title"):
                section = chunk.section_title or section
            key = (fp, section)
            if key in seen_keys:
                logger.debug(f"Dedup: skipping chunk with fp={fp[:8]}... section='{section}'")
                continue
            seen_keys.add(key)
            unique_chunks.append(chunk)

        if len(unique_chunks) < len(chunks):
            logger.info(
                f"Dedup before ingest: {len(chunks)} -> {len(unique_chunks)} chunks "
                f"(removed {len(chunks) - len(unique_chunks)} duplicates)"
            )
        chunks = unique_chunks

        self.invalidate_search_cache()
        try:
            # Delegate to store's ingest_chunks (handles embeddings check + metadata)
            ingested = store.ingest_chunks(chunks, doc_id)

            # P2-3: Eagerly rebuild BM25 so search doesn't block on rebuild later.
            # Only rebuild if chunks were actually vectorized (ingested > 0). If
            # embedding is not configured, BM25 would be empty anyway.
            if ingested > 0:
                try:
                    self._rebuild_bm25(kb_id)
                    self._bm25_stale.discard(kb_id)
                except Exception:
                    # Fallback: mark stale so search rebuilds lazily
                    self._bm25_stale.add(kb_id)
                    logger.warning(f"BM25 eager rebuild failed for KB {kb_id}, will rebuild on next search")

            logger.info(f"Ingested {ingested} chunks into KB {kb_id}")
            return ingested
        finally:
            self.invalidate_search_cache()

    def get_doc_chunks(self, kb_id: str, doc_id: str) -> list[dict]:
        """Get all chunks for a specific document in a KB."""
        kb = self.get_kb(kb_id)
        if not kb:
            return []
        store = self._get_store(kb)
        if not store:
            return []
        return store.get_chunks_by_doc(doc_id)

    def get_chunk_by_small_id(self, kb_id: str, small_chunk_id: str) -> Optional[dict]:
        """Get a single chunk by its small_chunk_id metadata field."""
        kb = self.get_kb(kb_id)
        if not kb:
            return None
        store = self._get_store(kb)
        if not store:
            return None
        return store.get_chunk_by_small_id(small_chunk_id)

    def export_kb(self, kb_id: str) -> dict:
        """Export KB data (documents + embeddings + metadatas) for migration.

        Returns a dict with KB metadata and ChromaDB data, suitable for JSON serialization.
        """
        kb = self.get_kb(kb_id)
        if not kb:
            raise ValueError(f"KB not found: {kb_id}")

        store = self._get_store(kb)
        if not store:
            return {"kb_id": kb_id, "name": kb.name, "data": {"ids": [], "documents": [], "embeddings": [], "metadatas": []}}

        data = store.export_data()
        return {
            "kb_id": kb_id,
            "name": kb.name,
            "embedding_model": kb.embedding_model,
            "embedding_base_url": kb.embedding_base_url,
            "chunk_method": kb.chunk_method,
            "exported_at": __import__("datetime").datetime.now().isoformat(),
            "chunk_count": len(data.get("documents", [])),
            "data": data,
        }

    def import_kb(self, kb_id: str, export_data: dict) -> int:
        """Import previously exported KB data into an existing KB.

        This directly writes embeddings into ChromaDB without re-embedding.
        The target KB should use the same embedding model as the source.

        Args:
            kb_id: Target KB ID (must already exist).
            export_data: Dict from export_kb().

        Returns:
            Number of chunks imported.
        """
        kb = self.get_kb(kb_id)
        if not kb:
            raise ValueError(f"KB not found: {kb_id}")

        store = self._get_store(kb)
        if not store:
            raise ValueError(f"Store not available for KB {kb_id}")

        data = export_data.get("data", {})
        self.invalidate_search_cache()
        try:
            imported = store.import_data(data)

            # P2-3: Eagerly rebuild BM25 instead of marking stale.
            if imported > 0:
                # Invalidate store cache to force reload
                self._stores.pop(kb_id, None)
                try:
                    self._rebuild_bm25(kb_id)
                    self._bm25_stale.discard(kb_id)
                except Exception:
                    self._bm25_stale.add(kb_id)
                    logger.warning(f"BM25 eager rebuild failed for KB {kb_id}, will rebuild on next search")

            logger.info(f"Imported {imported} chunks into KB {kb_id}")
            return imported
        finally:
            self.invalidate_search_cache()

    # ═══════════════════════════════════════
    # Search
    # ═══════════════════════════════════════

    def search(self, kb_id: str, query: str, k: int = 5, score_threshold: float = 0.0,
               doc_filter: str = "") -> list[FusedResult]:
        """Search a single KB: BM25 + Vector → RRF fusion.

        Standalone calls verify the enabled KB and eligible document scope
        before retrieval; search_all_enabled supplies its prevalidated scope.

        Args:
            score_threshold: Minimum cosine similarity (0.0-1.0) for vector results.
                             Applied at the vector search stage (ChromaDB filters by
                             cosine score). BM25-only matches are not filtered by
                             this threshold.
            doc_filter: Optional document-name substring filter (case-insensitive).
                        When non-empty, both vector and BM25 fetch a wider pool
                        (k * _DOC_FILTER_POOL_MULTIPLIER) and the fused results
                        are filtered by title/doc_id before truncating to k.
        """
        from src.rag.timing import measure_stage, retrieval_timing
        timing = retrieval_timing.get()
        kb_timing = timing["by_kb"].get(kb_id) if timing is not None else None
        kb = self.get_kb(kb_id)
        if not kb or not kb.enabled:
            return []

        document_scope = _SEARCHABLE_DOCUMENT_SCOPE.get()
        searchable_doc_ids: frozenset[str] | None = None
        standalone_signature: tuple | None = None
        if document_scope is not None:
            scoped_kb_id, searchable_doc_ids = document_scope
            if scoped_kb_id != kb_id or not searchable_doc_ids:
                return []
        else:
            standalone_signature, searchable_doc_ids = self._capture_searchable_document_scope(kb_id)
            if not searchable_doc_ids:
                return []

        with measure_stage(kb_timing, "store_setup"):
            store = self._get_store(kb)
        if not store:
            return []

        # When a doc_filter is set, fetch a wider candidate pool so that
        # post-fusion filtering doesn't starve the top-k results.
        fetch_k = k * _DOC_FILTER_POOL_MULTIPLIER if doc_filter else k

        # Vector search (with optional score threshold filtering)
        t0 = time.perf_counter()
        with measure_stage(kb_timing, "vector"):
            vector_results = store.search(query, k=fetch_k, score_threshold=score_threshold)
            if searchable_doc_ids is not None:
                vector_results = [r for r in vector_results if r.doc_id in searchable_doc_ids]
        logger.info("search_stage kb=%s stage=vector elapsed_ms=%d",
                    kb_id, int((time.perf_counter() - t0) * 1000))

        # BM25 search
        t0 = time.perf_counter()
        with measure_stage(kb_timing, "bm25"):
            bm25_results = self._bm25_search(kb_id, query, fetch_k)
            if searchable_doc_ids is not None:
                bm25_results = [r for r in bm25_results if r.doc_id in searchable_doc_ids]
        logger.info("search_stage kb=%s stage=bm25 elapsed_ms=%d",
                    kb_id, int((time.perf_counter() - t0) * 1000))

        # Recheck immediately before fusion so an eligibility change during
        # either candidate search cannot send the stale batch into RRF.
        if standalone_signature is not None and self.get_search_cache_signature([kb_id]) != standalone_signature:
            return []

        # RRF fusion
        t0 = time.perf_counter()
        with measure_stage(kb_timing, "rrf"):
            fused = rrf_fusion(vector_results, bm25_results)
        logger.info("search_stage kb=%s stage=rrf elapsed_ms=%d",
                    kb_id, int((time.perf_counter() - t0) * 1000))
        if standalone_signature is not None and self.get_search_cache_signature([kb_id]) != standalone_signature:
            return []

        # Apply doc_filter: keep chunks whose title or doc_id contains the
        # filter substring (case-insensitive). Done post-fusion so RRF ranks
        # are preserved within the filtered set.
        if doc_filter:
            pre_filter_n = len(fused)
            fused = [r for r in fused if _matches_doc_filter(r.metadata, r.doc_id, doc_filter)]
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    f"[DOC_FILTER] KB={kb_id} filter='{doc_filter}' "
                    f"pool={pre_filter_n} → kept={len(fused)}"
                )

        # ── Reranker moved to search_all_enabled ──
        # Per-KB reranking caused serial latency: 13 KBs × ~47s = 611s on CPU.
        # Reranker is now applied once on the merged fused results across all
        # KBs (batch predict). See search_all_enabled for batch_reranker stage.
        # Falls back to RRF order if search() is called standalone.

        # ── Diagnostic logging: final search summary ──
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                f"[SEARCH] KB={kb_id} query='{query[:60]}' | "
                f"vector={len(vector_results)} bm25={len(bm25_results)} "
                f"fused={len(fused)} (vector_threshold={score_threshold:.2f})"
            )
            for i, r in enumerate(fused[:5]):
                logger.debug(
                    f"[SEARCH]   #{i} doc={r.doc_id} chunk={r.metadata.get('chunk_index', '?')} "
                    f"score={r.score:.4f} | {r.content[:50]}"
                )

        if standalone_signature is not None and self.get_search_cache_signature([kb_id]) != standalone_signature:
            return []

        return [
            FusedResult(
                content=r.content,
                metadata=r.metadata,
                score=r.score,
                doc_id=r.doc_id,
                kb_id=kb_id,
                kb_name=kb.name,
                rank_score=r.rank_score,
            )
            for r in fused[:k]
        ]

    def as_retriever(
        self, kb_id: str, k: int = 5, score_threshold: float = 0.0,
    ) -> object:
        """Return a LangChain retriever with a verified per-query document scope.

        Enables LangChain ecosystem tools (MultiQueryRetriever,
        ContextualCompressionRetriever, langgraph dev studio) to consume
        the custom RRF algorithm. Both providers are filtered before fusion; a
        changed or unverifiable source signature fails closed.
        """
        from src.rag.rrf_retriever import RRFEnsembleRetriever
        kb = self.get_kb(kb_id)
        store = self._get_store(kb) if kb else None

        def _eligible_ids_for_current_query() -> frozenset[str]:
            scope = _SEARCHABLE_DOCUMENT_SCOPE.get()
            if scope is None or scope[0] != kb_id:
                raise RuntimeError("retriever candidates require a verified document scope")
            return scope[1]

        def vector_fn(query: str) -> list[SearchResult]:
            eligible_ids = _eligible_ids_for_current_query()
            if not eligible_ids or not store:
                return []
            candidates = store.search(query, k=k, score_threshold=score_threshold)
            return [candidate for candidate in candidates if candidate.doc_id in eligible_ids]

        def bm25_fn(query: str) -> list[SearchResult]:
            eligible_ids = _eligible_ids_for_current_query()
            signature = _RETRIEVER_SEARCH_SIGNATURE.get()
            if signature is None:
                raise RuntimeError("retriever source signature is unavailable")
            if self.get_search_cache_signature([kb_id]) != signature:
                raise RuntimeError("document eligibility changed before BM25 retrieval")
            candidates = self._bm25_search(kb_id, query, k)
            if self.get_search_cache_signature([kb_id]) != signature:
                raise RuntimeError("document eligibility changed during BM25 retrieval")
            return [candidate for candidate in candidates if candidate.doc_id in eligible_ids]

        class _EligibilityCheckedRetriever(RRFEnsembleRetriever):
            manager: Any
            scope_kb_id: str

            def _get_relevant_documents(
                self, query: str, *, run_manager: Any = None,
            ):
                signature, eligible_ids = self.manager._capture_searchable_document_scope(
                    self.scope_kb_id,
                )
                if not eligible_ids:
                    return []

                document_token = _SEARCHABLE_DOCUMENT_SCOPE.set(
                    (self.scope_kb_id, eligible_ids),
                )
                signature_token = _RETRIEVER_SEARCH_SIGNATURE.set(signature)
                try:
                    documents = super()._get_relevant_documents(
                        query, run_manager=run_manager,
                    )
                    if self.manager.get_search_cache_signature([self.scope_kb_id]) != signature:
                        return []
                    return documents
                finally:
                    _RETRIEVER_SEARCH_SIGNATURE.reset(signature_token)
                    _SEARCHABLE_DOCUMENT_SCOPE.reset(document_token)

        return _EligibilityCheckedRetriever(
            vector_retriever=vector_fn,
            bm25_retriever=bm25_fn,
            manager=self,
            scope_kb_id=kb_id,
        )

    def as_compressor(self, top_k: int = 0) -> object:
        """Return a LangChain BaseDocumentCompressor wrapping rerank.

        Enables ContextualCompressionRetriever to apply the custom
        cross-encoder rerank. rerank logic is zero-modified.
        """
        from src.rag.reranker_compressor import BgeRerankerCompressor
        return BgeRerankerCompressor(top_k=top_k)

    async def search_all_enabled(
        self, query: str, k: int = 3, kb_ids: Optional[list[str]] = None,
        score_threshold: float = 0.0, doc_filter: str = "",
    ) -> list[FusedResult]:
        from src.rag.timing import elapsed_ms, retrieval_timing
        timing = retrieval_timing.get()
        start = time.perf_counter()
        try:
            return await self._search_all_enabled_impl(query, k, kb_ids, score_threshold, doc_filter)
        finally:
            if timing is not None and timing["recall_status"] == "failed" and timing["recall_ms"] is None:
                timing["recall_ms"] = elapsed_ms(start)

    async def _search_all_enabled_impl(
        self, query: str, k: int = 3, kb_ids: Optional[list[str]] = None,
        score_threshold: float = 0.0, doc_filter: str = "",
    ) -> list[FusedResult]:
        """Search all enabled KBs in parallel (asyncio.gather), merge results.

        Each KB's search (ChromaDB + BM25 + RRF) is wrapped in asyncio.to_thread
        because the underlying retrieval is synchronous; asyncio.gather runs them
        concurrently so total latency approximates the slowest KB, not the sum.

        Args:
            query: Search query text
            k: Top-k results to return
            kb_ids: If provided, only search these KBs; if None/empty, search all enabled KBs
            score_threshold: Minimum cosine similarity (0.0-1.0) for vector results.
            doc_filter: Optional document-name substring filter (case-insensitive).
        """
        from src.rag.timing import elapsed_ms, new_kb_timing, retrieval_timing
        timing = retrieval_timing.get()
        recall_start = time.perf_counter()
        if timing is not None:
            timing["recall_status"] = "failed"
        db = self._db_factory()
        try:
            query_q = db.query(KnowledgeBase).filter(KnowledgeBase.enabled == True)
            if kb_ids:
                query_q = query_q.filter(KnowledgeBase.id.in_(kb_ids))
            kbs = query_q.all()
        finally:
            db.close()

        if not kbs:
            if timing is not None:
                timing.update(recall_ms=elapsed_ms(recall_start), recall_status="completed")
            return []

        # Parallel: each KB search runs in its own thread (ChromaDB/BM25 are sync).
        # return_exceptions=True keeps one KB's failure from aborting the rest.
        # Resolve eligible document IDs before any vector/BM25 work. If this DB
        # read fails, let the error reach search_docs_core so the whole request
        # fails closed instead of producing a partial or unfiltered result set.
        searchable_by_kb = self._get_searchable_document_ids([kb.id for kb in kbs])

        if timing is not None:
            timing["by_kb"] = {kb.id: new_kb_timing() for kb in kbs}

        def _search_with_document_scope(kb_id: str, searchable_doc_ids: frozenset[str]):
            token = _SEARCHABLE_DOCUMENT_SCOPE.set((kb_id, searchable_doc_ids))
            kb_timing = timing["by_kb"][kb_id] if timing is not None else None
            if kb_timing is not None:
                kb_timing["status"] = "failed"
            try:
                results = self.search(kb_id, query, k, score_threshold, doc_filter)
                if kb_timing is not None:
                    kb_timing["status"] = "completed"
                return results
            finally:
                _SEARCHABLE_DOCUMENT_SCOPE.reset(token)

        tasks = [
            asyncio.to_thread(
                _search_with_document_scope,
                kb.id,
                searchable_by_kb.get(kb.id, frozenset()),
            )
            for kb in kbs
        ]
        results_nested = await asyncio.gather(*tasks, return_exceptions=True)

        if timing is not None:
            failures = sum(isinstance(res, Exception) for res in results_nested)
            timing.update(recall_ms=elapsed_ms(recall_start),
                          recall_status="failed" if failures == len(kbs) else "partial_failure" if failures else "completed")
        all_results: list[FusedResult] = []
        for kb, res in zip(kbs, results_nested):
            if isinstance(res, Exception):
                logger.warning(f"Search failed for KB {kb.id}: {res}", exc_info=res)
                continue
            all_results.extend(res)

        # ── Cross-KB batch rerank: one predict call for all fused results ──
        # Previously each KB ran rerank independently inside search(), causing
        # serial latency: 13 KBs × ~47s = 611s on CPU. Now we merge first and
        # rerank once — a single batch predict ~50s.
        # Keep ranking state separate from display score. A successful
        # cross-encoder blends with the actual per-KB RRF score; a failed or
        # unavailable reranker leaves that RRF ordering intact.
        if len(all_results) > 1:
            rerank_start = time.perf_counter()
            if timing is not None:
                timing["rerank_status"] = "failed"
            try:
                from src.rag.reranker import rerank as rerank_chunks
                t0 = time.perf_counter()
                chunk_texts = [r.content for r in all_results]
                reranked = await asyncio.wait_for(
                    asyncio.to_thread(rerank_chunks, query, chunk_texts),
                    timeout=_RERANKER_TIMEOUT_S,
                )
                logger.info("search_stage stage=batch_reranker elapsed_ms=%d chunk_count=%d",
                            int((time.perf_counter() - t0) * 1000), len(all_results))
                if timing is not None:
                    timing["rerank_status"] = "fallback"
                if reranked and any(s != 0.0 for _, s in reranked):  # skip if fallback (all 0 scores)
                    # Score-based filter: drop chunks the cross-encoder judges
                    # irrelevant. Keep minimum floor to avoid context starvation.
                    kept = [(i, s) for i, s in reranked if s >= _RERANKER_MIN_SCORE]
                    if len(kept) < _RERANKER_MIN_KEEP:
                        kept = reranked[:_RERANKER_MIN_KEEP]
                    all_results = _apply_reranker_score(all_results, kept)
                    if timing is not None:
                        timing["rerank_status"] = "completed"
            except asyncio.TimeoutError:
                if timing is not None:
                    timing["rerank_status"] = "timeout"
                logger.warning(
                    "[Reranker] batch rerank exceeded %.1fs, keeping RRF order",
                    _RERANKER_TIMEOUT_S,
                )
            except Exception as e:
                if timing is not None:
                    timing["rerank_status"] = "failed"
                logger.warning(f"[Reranker] batch rerank failed, keeping RRF order: {e}")
            finally:
                if timing is not None:
                    timing["rerank_ms"] = elapsed_ms(rerank_start)

        # ── Parent-document retrieval: lookup big chunks + dedup by big_chunk_id ──
        # Reranker ranks small chunks; here each group of small chunks sharing the
        # same big_chunk_id is promoted to a single big-chunk result (highest small
        # score wins). FusedResult.content becomes the big chunk text; small chunk
        # details are preserved in metadata.small_chunks for frontend highlighting.
        parent_start = time.perf_counter()
        try:
            all_results = self._apply_big_chunk_lookup(all_results)
        finally:
            if timing is not None:
                timing["parent_lookup_ms"] = elapsed_ms(parent_start)

        # The same internal ranking rule is used for single- and multi-KB
        # results. Stable identity breaks exact ties without favoring KB query order.
        all_results.sort(key=_rank_order_key)
        return all_results[:k]  # Return top-k fused results across all KBs

    # ═══════════════════════════════════════
    # Builtin KB
    # ═══════════════════════════════════════

    def ensure_builtin_kb(self):
        """Ensure builtin KB exists if path is present."""
        db = self._db_factory()
        try:
            existing = db.query(KnowledgeBase).filter(
                KnowledgeBase.is_builtin == True
            ).first()

            if existing:
                return existing

            # The prebuilt manual package is optional and not committed. A
            # fresh install still needs a usable default KB, otherwise the UI's
            # default builtin-001 makes the first upload fail. Create an empty
            # builtin collection; users can upload manuals into it immediately.
            if not BUILTIN_KB_DIR.exists():
                BUILTIN_KB_DIR.mkdir(parents=True, exist_ok=True)
                logger.info("Created empty builtin KB directory: %s", BUILTIN_KB_DIR)

            # Create builtin KB record
            kb = KnowledgeBase(
                id=BUILTIN_KB_ID,
                name=BUILTIN_KB_NAME,
                description="系统内置硬件手册知识库",
                collection_name="hardware-docs",
                chunk_method="hybrid",
                embedding_model=settings.embedding_model,
                embedding_base_url=settings.embedding_base_url,
                embedding_api_key_encrypted=(
                    encrypt_key(settings.embedding_api_key)
                    if settings.embedding_api_key else None
                ),
                enabled=True,
                is_builtin=True,
                builtin_path=str(BUILTIN_KB_DIR),
            )
            db.add(kb)
            db.commit()
            db.refresh(kb)
            logger.info(f"Created builtin KB: {BUILTIN_KB_ID}")
            return kb
        finally:
            db.close()

    # ═══════════════════════════════════════
    # Internal helpers
    # ═══════════════════════════════════════

    def _get_store(self, kb: KnowledgeBase) -> Optional[HardwareVectorStore]:
        """Get or create HardwareVectorStore for a KB."""
        if kb.id in self._stores:
            return self._stores[kb.id]

        # Determine persist directory
        if kb.is_builtin and kb.builtin_path:
            persist_dir = Path(kb.builtin_path)
        else:
            persist_dir = USER_CHROMA_DIR

        # Decrypt embedding API key
        emb_key = None
        if kb.embedding_api_key_encrypted:
            try:
                emb_key = decrypt_key(kb.embedding_api_key_encrypted)
            except Exception:
                logger.warning(f"Failed to decrypt embedding key for KB {kb.id}")

        store = HardwareVectorStore(
            collection_name=kb.collection_name,
            persist_dir=persist_dir,
            embedding_api_key=emb_key,
            embedding_base_url=kb.embedding_base_url,
            embedding_model=kb.embedding_model,
            ef_search=settings.hnsw_ef_search,
        )
        self._stores[kb.id] = store
        return store

    def _bm25_search(self, kb_id: str, query: str, k: int) -> list[SearchResult]:
        """BM25 search for a KB."""
        # P2-3: Stale rebuild is a fallback. Normally BM25 is rebuilt eagerly
        # in ingest_chunks/import_kb/delete_doc, so this path rarely triggers.
        if kb_id in self._bm25_stale:
            self._rebuild_bm25(kb_id)
            self._bm25_stale.discard(kb_id)

        # Load index
        if kb_id not in self._bm25_indices:
            kb = self.get_kb(kb_id)
            if not kb:
                return []
            bm25_path = BM25_DIR / f"{kb.collection_name}.pkl"
            if not bm25_path.exists():
                return []
            try:
                self._bm25_indices[kb_id] = BM25Index.load(bm25_path)
            except Exception:
                logger.warning(f"Failed to load BM25 index for KB {kb_id}")
                return []

        bm25 = self._bm25_indices[kb_id]
        results = bm25.search(query, k)

        # Normalize BM25 scores to 0-1 range so they're comparable with
        # cosine similarity from vector search. Without this, raw BM25
        # scores (which can be thousands) leak into FusedResult.score and
        # show up as "2000%" relevance in the UI.
        # P1: rank_bm25.BM25Okapi can return NEGATIVE scores for very short
        # documents (IDF goes negative when a term appears in most docs).
        # We clamp both max_score fallback and per-doc normalized score to
        # avoid leaking negatives into RRF fusion / display.
        max_score = results[0][1] if results and results[0][1] > 0 else 1.0

        # ── Diagnostic logging: BM25 raw + normalized scores ──
        if logger.isEnabledFor(logging.DEBUG) and results:
            logger.debug(
                f"[BM25] KB={kb_id} query='{query[:60]}' k={k} | "
                f"{len(results)} results, max_raw={max_score:.4f}"
            )
            for rank, (doc_idx, raw_score) in enumerate(results[:5]):
                # P1: Clamp negative raw scores to 0 for display
                norm = max(0.0, min(1.0, raw_score / (max_score * _BM25_NORM_FACTOR))) if max_score > 0 else 0.0
                meta = bm25.metadatas[doc_idx] if doc_idx < len(bm25.metadatas) else {}
                doc_id = meta.get("doc_id", "?")
                content_preview = bm25.corpus[doc_idx][:40].replace("\n", " ") if doc_idx < len(bm25.corpus) else ""
                logger.debug(
                    f"[BM25]   #{rank} doc_idx={doc_idx} doc_id={doc_id} "
                    f"raw={raw_score:.4f} norm={norm:.4f} | {content_preview}"
                )

        # Convert to SearchResult with metadata from BM25 index
        search_results = []
        for doc_idx, score in results:
            if doc_idx < len(bm25.corpus):
                meta = bm25.metadatas[doc_idx] if doc_idx < len(bm25.metadatas) else {}
                # P1: Clamp negative BM25 scores to 0 — BM25Okapi can return
                # negatives for very short docs (IDF < 0 when term is common).
                normalized = max(0.0, min(1.0, score / (max_score * _BM25_NORM_FACTOR))) if max_score > 0 else 0.0
                search_results.append(SearchResult(
                    content=bm25.corpus[doc_idx],
                    metadata={**meta, "bm25_score": score, "bm25_score_normalized": normalized, "doc_idx": doc_idx},
                    score=normalized,
                    doc_id=meta.get("doc_id", ""),
                ))

        return search_results

    def _rebuild_bm25(self, kb_id: str):
        """Rebuild BM25 index for a KB from ChromaDB."""
        kb = self.get_kb(kb_id)
        if not kb:
            return

        store = self._get_store(kb)
        if not store:
            return

        # Get all texts + metadatas from ChromaDB
        try:
            collection = store.db.get()
            texts = collection.get("documents", [])
            metadatas = collection.get("metadatas", [])

            # Empty corpus (e.g. last doc deleted): clear stale index + pkl
            # file so subsequent searches don't return deleted documents.
            if not texts:
                self._bm25_indices.pop(kb_id, None)
                bm25_path = BM25_DIR / f"{kb.collection_name}.pkl"
                if bm25_path.exists():
                    try:
                        bm25_path.unlink()
                    except Exception:
                        logger.warning(f"Failed to remove BM25 pkl for KB {kb_id}")
                logger.info(f"BM25 index cleared for KB {kb_id} (empty corpus)")
                return

            if not metadatas:
                metadatas = [{} for _ in texts]

            from src.config.settings import settings
            bm25 = BM25Index(texts, metadatas, k1=settings.bm25_k1, b=settings.bm25_b)
            bm25_path = BM25_DIR / f"{kb.collection_name}.pkl"
            bm25.save(bm25_path)
            self._bm25_indices[kb_id] = bm25
            logger.info(
                f"Rebuilt BM25 index for KB {kb_id}: {len(texts)} docs, "
                f"k1={settings.bm25_k1}, b={settings.bm25_b}"
            )
        except Exception:
            logger.exception(f"Failed to rebuild BM25 for KB {kb_id}")
            # Clear stale in-memory index so we don't return deleted docs.
            self._bm25_indices.pop(kb_id, None)

    # ═══════════════════════════════════════
    # Parent-document retrieval helpers
    # ═══════════════════════════════════════

    def _apply_big_chunk_lookup(self, results: list[FusedResult]) -> list[FusedResult]:
        """Lookup big chunks for reranked small chunks, then dedup by big_chunk_id."""
        t0 = time.perf_counter()
        big_chunks = self._lookup_big_chunks(results)
        deduped = self._dedup_by_big_chunk(results, big_chunks)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        logger.info(
            "search_stage stage=big_chunk_lookup elapsed_ms=%d big_count=%d small_count=%d",
            elapsed_ms, len(big_chunks), len(results),
        )
        return deduped

    def _lookup_big_chunks(self, results: list[FusedResult]) -> dict[str, dict]:
        """Batch-query the big_chunks table for all big_chunk_ids in results."""
        bc_ids = {r.metadata.get("big_chunk_id", "") or "" for r in results} - {""}
        store = next(iter(self._stores.values()), None)
        if not bc_ids or store is None:
            return {}
        try:
            return store.get_big_chunks_by_ids(list(bc_ids))
        except Exception:
            logger.warning("[BigChunk] batch lookup failed", exc_info=True)
            return {}

    def _dedup_by_big_chunk(
        self, results: list[FusedResult], big_chunks: dict[str, dict],
    ) -> list[FusedResult]:
        """Group small chunks by big_chunk_id; merge each group into one big result."""
        grouped, standalone = self._group_by_big_chunk(results, big_chunks)
        merged = [
            self._merge_big_chunk_group(bc_id, group, big_chunks)
            for bc_id, group in grouped.items()
        ]
        return standalone + merged

    def _group_by_big_chunk(
        self, results: list[FusedResult], big_chunks: dict[str, dict],
    ) -> tuple[dict[str, list[FusedResult]], list[FusedResult]]:
        """Partition results into (grouped_by_big_chunk_id, standalone_no_big_chunk)."""
        grouped: dict[str, list[FusedResult]] = {}
        standalone: list[FusedResult] = []
        for r in results:
            bc_id = r.metadata.get("big_chunk_id", "") or ""
            bucket = grouped.setdefault(bc_id, []) if bc_id in big_chunks else standalone
            bucket.append(r)
        return grouped, standalone

    def _merge_big_chunk_group(
        self, bc_id: str, group: list[FusedResult], big_chunks: dict[str, dict],
    ) -> FusedResult:
        """Merge a group of small chunks into a single big-chunk FusedResult."""
        ordered = sorted(group, key=_rank_order_key)
        top = ordered[0]
        meta = self._build_big_chunk_meta(top, bc_id, ordered)
        return FusedResult(
            content=big_chunks[bc_id]["text"], metadata=meta,
            score=top.score, doc_id=top.doc_id,
            kb_id=top.kb_id, kb_name=top.kb_name,
            rank_score=top.rank_score,
        )

    def _build_big_chunk_meta(
        self, top: FusedResult, bc_id: str, ordered: list[FusedResult],
    ) -> dict:
        """Build metadata dict for a merged big-chunk result."""
        small_infos = [self._small_chunk_info(r) for r in ordered]
        small_ids = [info["id"] for info in small_infos]
        return {
            **top.metadata,
            "big_chunk_id": bc_id,
            "small_chunk_ids": small_ids,
            "small_chunks": small_infos,
        }

    @staticmethod
    def _small_chunk_info(r: FusedResult) -> dict:
        """Extract small-chunk info dict for frontend highlighting."""
        return {
            "id": r.metadata.get("small_chunk_id", "") or "",
            "score": r.score,
            "chunk_index": r.metadata.get("chunk_index"),
            "text": r.content,
        }


# ─── Singleton ───
_kb_manager: Optional[KnowledgeBaseManager] = None


def get_kb_manager() -> KnowledgeBaseManager:
    """Get the global KnowledgeBaseManager singleton."""
    global _kb_manager
    if _kb_manager is None:
        _kb_manager = KnowledgeBaseManager()
    return _kb_manager
