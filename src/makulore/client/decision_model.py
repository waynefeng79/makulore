"""Optional System-1 decision model client (TypeSafe AI Jev & Google Gemini Decisions API)."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal

import httpx

from makulore.config import ClientConfig
from makulore.models import (
    ChunkTriageMatch,
    DecisionAskTriageResult,
    DecisionHeadingScore,
    DecisionIngestTriageResult,
    FolderCatalogItem,
    HeadingCatalogResponse,
    SourceChunk,
    TitleOutlineItem,
)
from makulore.utils import allocate_elastic_quota, truncate_text

if TYPE_CHECKING:
    from makulore.client.api_client import MakuloreClient

DEFAULT_DECISION_ENDPOINTS: dict[str, str] = {
    "jev": "https://api.typesafe.ai/v1/systemone",
    "google": "https://generativelanguage.googleapis.com/v1beta/decisions",
}

DEFAULT_DECISION_MODELS: dict[str, str] = {
    "jev": "jev-latest",
    "google": "gemini-decision-1",
}

MAX_QUESTIONS_PER_BATCH = 500
ASK_DECISION_HEADING_CAP_RATIO = 0.85


class DecisionModelError(RuntimeError):
    """Raised when a decision model HTTP request fails or returns an invalid schema."""


def validate_decision_request(
    cfg: ClientConfig,
    *,
    use_decision_model: bool | None = None,
    decision_client: DecisionClient | None = None,
) -> None:
    """Raise ValueError if decision model is explicitly requested without credentials."""
    if (
        use_decision_model is True
        and decision_client is None
        and not cfg.decision_enabled()
    ):
        raise ValueError(
            "Decision model requested, but decision_provider and decision_api_key are not configured."
        )


@contextmanager
def resolve_decision_client(
    cfg: ClientConfig,
    *,
    use_decision_model: bool | None = None,
    decision_client: DecisionClient | None = None,
) -> Iterator[DecisionClient | None]:
    """Validate and yield an active DecisionClient (or None when disabled)."""
    validate_decision_request(
        cfg, use_decision_model=use_decision_model, decision_client=decision_client
    )
    should_use = (
        use_decision_model
        if use_decision_model is not None
        else (decision_client is not None or cfg.decision_enabled())
    )
    if not should_use:
        yield None
        return
    if decision_client is not None:
        yield decision_client
        return
    dc = DecisionClient.from_config(cfg)
    if dc is None:
        yield None
        return
    with dc as active_dc:
        yield active_dc


class DecisionClient:
    """Thin client supporting parallel `noul` binary decision scoring on Jev or Google."""

    def __init__(
        self,
        provider: Literal["jev", "google"],
        api_key: str,
        *,
        model: str = "",
        base_url: str = "",
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if provider not in {"jev", "google"}:
            raise ValueError(f"Unsupported decision provider: {provider!r}")
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError(f"API key is required for decision provider {provider!r}")

        self.provider: Literal["jev", "google"] = provider
        self.api_key = cleaned_key
        self.model = model.strip() or DEFAULT_DECISION_MODELS[provider]
        self.endpoint = base_url.strip() or DEFAULT_DECISION_ENDPOINTS[provider]

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if provider == "jev":
            headers["Authorization"] = f"Bearer {cleaned_key}"
        else:
            headers["x-goog-api-key"] = cleaned_key

        self._client = httpx.Client(
            headers=headers,
            transport=transport,
            timeout=timeout,
        )

    @classmethod
    def from_config(
        cls, cfg: ClientConfig, *, transport: httpx.BaseTransport | None = None
    ) -> DecisionClient | None:
        if not cfg.decision_enabled():
            return None
        provider = cfg.decision_provider
        if provider == "none":
            return None
        return cls(
            provider=provider,
            api_key=cfg.decision_api_key,
            model=cfg.decision_model,
            base_url=cfg.decision_base_url,
            timeout=cfg.decision_timeout,
            transport=transport,
        )

    def __enter__(self) -> DecisionClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _score_batch(
        self, state: str, batch_items: list[tuple[str, str]]
    ) -> dict[str, float]:
        q_payload = {
            key: {"type": "noul", "instructions": instr}
            for key, instr in batch_items
        }
        state_key = "state" if self.provider == "jev" else "input"
        body = {
            "model": self.model,
            state_key: state,
            "questions": q_payload,
        }
        last_err: DecisionModelError | None = None
        for attempt in range(3):
            try:
                resp = self._client.post(self.endpoint, json=body)
            except httpx.HTTPError as exc:
                last_err = DecisionModelError(
                    f"Decision API request failed ({self.provider}): {exc}"
                )
                if attempt < 2:
                    time.sleep(0.5 * (2**attempt))
                    continue
                raise last_err from exc

            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = DecisionModelError(
                    f"Decision API HTTP {resp.status_code} ({self.provider}): {resp.text[:300]}"
                )
                if attempt < 2:
                    time.sleep(0.5 * (2**attempt))
                    continue
                raise last_err
            break

        if resp.status_code >= 400:
            raise DecisionModelError(
                f"Decision API HTTP {resp.status_code} ({self.provider}): {resp.text[:300]}"
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise DecisionModelError(
                f"Invalid JSON response from {self.provider} decision API"
            ) from exc

        if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
            raise DecisionModelError(
                f"Missing 'answers' map in {self.provider} decision API response"
            )

        answers = data["answers"]
        scores: dict[str, float] = {}
        for key, _ in batch_items:
            entry = answers.get(key)
            if not isinstance(entry, dict) or "noul" not in entry:
                raise DecisionModelError(
                    f"Missing 'noul' score for question {key!r} in {self.provider} response"
                )
            raw_val = entry["noul"]
            if isinstance(raw_val, bool):
                raise DecisionModelError(
                    f"Invalid numeric 'noul' score for {key!r}: {raw_val!r}"
                )
            try:
                val = float(raw_val)
            except (TypeError, ValueError) as exc:
                raise DecisionModelError(
                    f"Invalid numeric 'noul' score for {key!r}: {raw_val!r}"
                ) from exc
            if not math.isfinite(val):
                raise DecisionModelError(
                    f"Invalid non-finite 'noul' score for {key!r}: {raw_val!r}"
                )
            scores[key] = max(0.0, min(1.0, val))
        return scores

    def score_noul(self, state: str, questions: dict[str, str]) -> dict[str, float]:
        """Evaluate binary yes/no (`noul`) questions in sequential batches of parallel questions."""
        if not questions:
            return {}
        items = list(questions.items())
        out: dict[str, float] = {}
        for idx in range(0, len(items), MAX_QUESTIONS_PER_BATCH):
            batch = items[idx : idx + MAX_QUESTIONS_PER_BATCH]
            out.update(self._score_batch(state, batch))
        return out


def triage_ask_headings(
    decision_client: DecisionClient,
    question: str,
    titles: list[TitleOutlineItem],
    folders: list[FolderCatalogItem],
    *,
    threshold: float = 0.3,
    max_headings: int = 25,
) -> DecisionAskTriageResult:
    """Screen Stage 1 Q&A headings using parallel binary `noul` probabilities."""
    folder_desc_by_path = {
        f.path: f.description for f in folders if f.description.strip()
    }
    questions: dict[str, str] = {}
    meta_by_hid: dict[str, tuple[str, str, int]] = {}

    for t in titles:
        t_ctx = f"{t.full_path}"
        if t.description.strip():
            t_ctx += f" ({truncate_text(t.description, 120)})"
        f_desc = folder_desc_by_path.get(t.folder_path, "")
        for h in t.headings:
            h_path = " > ".join(h.path)
            parts = [
                f"Does heading '{h_path}' in knowledge base title '{t_ctx}' contain information helpful to answer the user's question?"
            ]
            if f_desc:
                parts.append(f"Folder context: {truncate_text(f_desc, 100)}.")
            if h.bm25_hits > 0 and h.sample_snippet:
                parts.append(
                    f"Keyword match snippet: {truncate_text(h.sample_snippet, 120)}"
                )
            questions[h.id] = " ".join(parts)
            meta_by_hid[h.id] = (t.full_path, h_path, h.bm25_hits)

    if not questions:
        return DecisionAskTriageResult(
            provider=decision_client.provider,
            model=decision_client.model,
            threshold=threshold,
        )

    state = f"User Question:\n{question.strip()}"
    raw_scores = decision_client.score_noul(state, questions)

    decision_candidates = sorted(
        ((hid, score) for hid, score in raw_scores.items() if score >= threshold),
        key=lambda item: (item[1], meta_by_hid[item[0]][2]),
        reverse=True,
    )
    bm25_candidates = sorted(
        (
            (hid, score)
            for hid, score in raw_scores.items()
            if score < threshold and meta_by_hid[hid][2] > 0
        ),
        key=lambda item: (meta_by_hid[item[0]][2], item[1]),
        reverse=True,
    )

    take_d, take_b = allocate_elastic_quota(
        len(decision_candidates),
        len(bm25_candidates),
        max_headings,
        primary_ratio=ASK_DECISION_HEADING_CAP_RATIO,
    )

    selected = [
        *[
            DecisionHeadingScore(
                id=hid,
                title_path=meta_by_hid[hid][0],
                path=meta_by_hid[hid][1],
                score=round(score, 4),
                channel="decision",
            )
            for hid, score in decision_candidates[:take_d]
        ],
        *[
            DecisionHeadingScore(
                id=hid,
                title_path=meta_by_hid[hid][0],
                path=meta_by_hid[hid][1],
                score=round(score, 4),
                channel="bm25",
            )
            for hid, score in bm25_candidates[:take_b]
        ],
    ]

    ranked = sorted(
        raw_scores.items(),
        key=lambda item: (item[1], meta_by_hid[item[0]][2]),
        reverse=True,
    )
    top_candidates = [
        DecisionHeadingScore(
            id=hid,
            title_path=meta_by_hid[hid][0],
            path=meta_by_hid[hid][1],
            score=round(score, 4),
            channel="bm25" if (score < threshold and meta_by_hid[hid][2] > 0) else "decision",
        )
        for hid, score in ranked[:10]
    ]
    return DecisionAskTriageResult(
        provider=decision_client.provider,
        model=decision_client.model,
        threshold=threshold,
        selected_headings=selected,
        top_candidates=top_candidates,
    )


def triage_ingest_chunks(
    decision_client: DecisionClient,
    chunks: list[SourceChunk],
    catalog: HeadingCatalogResponse,
    *,
    threshold: float = 0.3,
    max_headings_per_chunk: int = 10,
    max_new_titles_per_chunk: int = 5,
    max_total_headings: int = 200,
    max_total_titles: int = 50,
    max_workers: int = 4,
) -> DecisionIngestTriageResult:
    """Screen each source chunk against all active headings and Titles in Stage 1 ingest."""
    folder_desc_by_path = {
        f.path: f.description for f in catalog.folders_catalog if f.description.strip()
    }
    questions: dict[str, str] = {}
    heading_to_title: dict[str, str] = {}

    for t in catalog.titles:
        t_desc = (
            f" ({truncate_text(t.description, 120)})" if t.description.strip() else ""
        )
        f_desc = folder_desc_by_path.get(t.folder_path, "")
        f_note = f" Folder: {truncate_text(f_desc, 100)}." if f_desc else ""

        questions[f"t:{t.id}"] = (
            f"Should facts from this source chunk be stored in knowledge base title '{t.full_path}'{t_desc}?{f_note}"
        )
        for h in t.headings:
            h_path = " > ".join(h.path)
            heading_to_title[h.id] = t.id
            questions[f"h:{h.id}"] = (
                f"Should facts from this source chunk be filed under heading '{h_path}' in title '{t.full_path}'{t_desc}?{f_note}"
            )

    if not chunks or not questions:
        return DecisionIngestTriageResult(
            provider=decision_client.provider,
            model=decision_client.model,
            threshold=threshold,
            skipped_chunk_ids=[c.chunk_id for c in chunks],
        )

    def _score_chunk(chunk: SourceChunk) -> dict[str, float]:
        loc_line = f"Locator: {chunk.locator}\n" if chunk.locator else ""
        state = f"Source Chunk ({chunk.chunk_id}, ref={chunk.source_ref}):\n{loc_line}\n{chunk.content_md}"
        return decision_client.score_noul(state, questions)

    chunk_scores_list: list[dict[str, float]]
    if len(chunks) > 1 and max_workers > 1:
        worker_count = min(max_workers, len(chunks))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            chunk_scores_list = list(pool.map(_score_chunk, chunks))
    else:
        chunk_scores_list = [_score_chunk(c) for c in chunks]

    chunk_matches: list[ChunkTriageMatch] = []
    skipped_chunk_ids: list[str] = []
    matched_hids_ordered: list[str] = []
    best_h_scores: dict[str, float] = {}
    covered_title_ids: set[str] = set()
    new_title_ids_ordered: list[str] = []
    best_t_scores: dict[str, float] = {}

    for chunk, raw_scores in zip(chunks, chunk_scores_list, strict=True):
        h_hits = sorted(
            (
                (key[2:], score)
                for key, score in raw_scores.items()
                if key.startswith("h:") and score >= threshold
            ),
            key=lambda item: item[1],
            reverse=True,
        )[:max_headings_per_chunk]

        chunk_covered_tids = {heading_to_title[hid] for hid, _ in h_hits if hid in heading_to_title}
        t_hits = sorted(
            (
                (key[2:], score)
                for key, score in raw_scores.items()
                if key.startswith("t:")
                and score >= threshold
                and key[2:] not in chunk_covered_tids
            ),
            key=lambda item: item[1],
            reverse=True,
        )[:max_new_titles_per_chunk]

        if not h_hits and not t_hits:
            skipped_chunk_ids.append(chunk.chunk_id)
            continue

        scores_summary: dict[str, float] = {
            **{f"h:{hid}": round(sc, 4) for hid, sc in h_hits},
            **{f"t:{tid}": round(sc, 4) for tid, sc in t_hits},
        }
        chunk_hids = [hid for hid, _ in h_hits]
        chunk_tids = [tid for tid, _ in t_hits]
        chunk_matches.append(
            ChunkTriageMatch(
                chunk_id=chunk.chunk_id,
                source_ref=chunk.source_ref,
                locator=chunk.locator,
                heading_ids=chunk_hids,
                new_heading_title_ids=chunk_tids,
                scores=scores_summary,
            )
        )
        for hid, sc in h_hits:
            if hid not in best_h_scores:
                matched_hids_ordered.append(hid)
                best_h_scores[hid] = sc
            elif sc > best_h_scores[hid]:
                best_h_scores[hid] = sc
        covered_title_ids.update(chunk_covered_tids)
        for tid, sc in t_hits:
            if tid not in best_t_scores:
                new_title_ids_ordered.append(tid)
                best_t_scores[tid] = sc
            elif sc > best_t_scores[tid]:
                best_t_scores[tid] = sc

    # Cap globally to stay within HeadingContextRequest limits, ranked by best score across chunks
    if len(matched_hids_ordered) > max_total_headings:
        h_order = {hid: idx for idx, hid in enumerate(matched_hids_ordered)}
        matched_hids_ordered = sorted(
            matched_hids_ordered,
            key=lambda hid: (-best_h_scores[hid], h_order[hid]),
        )[:max_total_headings]

    kept_hids = set(matched_hids_ordered)
    covered_title_ids = {
        heading_to_title[hid] for hid in matched_hids_ordered if hid in heading_to_title
    }

    # Exclude Titles from new-heading list if any kept heading belongs to that Title
    remaining_new_titles = [
        tid for tid in new_title_ids_ordered if tid not in covered_title_ids
    ]
    if len(remaining_new_titles) > max_total_titles:
        t_order = {tid: idx for idx, tid in enumerate(remaining_new_titles)}
        remaining_new_titles = sorted(
            remaining_new_titles,
            key=lambda tid: (-best_t_scores[tid], t_order[tid]),
        )[:max_total_titles]

    kept_tids = set(remaining_new_titles)
    pruned_matches: list[ChunkTriageMatch] = []
    for cm in chunk_matches:
        new_hids = [hid for hid in cm.heading_ids if hid in kept_hids]
        new_tids = [tid for tid in cm.new_heading_title_ids if tid in kept_tids]
        if not new_hids and not new_tids:
            skipped_chunk_ids.append(cm.chunk_id)
            continue
        allowed_score_keys = {f"h:{hid}" for hid in new_hids} | {f"t:{tid}" for tid in new_tids}
        pruned_matches.append(
            ChunkTriageMatch(
                chunk_id=cm.chunk_id,
                source_ref=cm.source_ref,
                locator=cm.locator,
                heading_ids=new_hids,
                new_heading_title_ids=new_tids,
                scores={k: v for k, v in cm.scores.items() if k in allowed_score_keys},
            )
        )

    return DecisionIngestTriageResult(
        provider=decision_client.provider,
        model=decision_client.model,
        threshold=threshold,
        chunk_matches=pruned_matches,
        skipped_chunk_ids=skipped_chunk_ids,
        matched_heading_ids=matched_hids_ordered,
        matched_title_ids=remaining_new_titles,
    )


def prepare_and_maybe_retrieve_ask(
    client: MakuloreClient,
    question: str,
    *,
    cfg: ClientConfig | None = None,
    record_hit_quota: int | None = None,
    record_quota: int | None = None,
    use_decision_model: bool | None = None,
    decision_client: DecisionClient | None = None,
) -> dict[str, Any]:
    """Run ask Stage 1 and, when a decision model is enabled, auto-retrieve Stage 2 records in one pass."""
    active_cfg = cfg or ClientConfig.load()
    validate_decision_request(
        active_cfg,
        use_decision_model=use_decision_model,
        decision_client=decision_client,
    )

    server_url = (getattr(client, "server_url", "") or active_cfg.server_url).rstrip("/")
    prep = client.ask_prepare(question, record_hit_quota=record_hit_quota)
    if not prep.titles:
        out = prep.to_compact_dict()
        out["server_url"] = server_url
        return out

    try:
        with resolve_decision_client(
            active_cfg,
            use_decision_model=use_decision_model,
            decision_client=decision_client,
        ) as dc:
            if dc is None:
                out = prep.to_compact_dict()
                out["server_url"] = server_url
                return out
            triage = triage_ask_headings(
                dc,
                question,
                prep.titles,
                prep.folders_catalog,
                threshold=active_cfg.decision_threshold,
            )
    except DecisionModelError as exc:
        if use_decision_model is True:
            raise
        out = prep.to_compact_dict()
        out["server_url"] = server_url
        out["auto_retrieved"] = False
        out["decision_triage_error"] = str(exc)
        return out

    if not triage.selected_headings:
        out = prep.to_compact_dict()
        out["server_url"] = server_url
        out["auto_retrieved"] = False
        out["decision_triage"] = triage.model_dump()
        return out

    ret = client.ask_retrieve(
        prep.ask_id,
        heading_ids=[h.id for h in triage.selected_headings],
        record_quota=record_quota,
    )
    compact_ret = ret.to_compact_dict()
    return {
        "ask_id": prep.ask_id,
        "server_url": server_url,
        "auto_retrieved": True,
        "decision_triage": triage.model_dump(),
        "total_matching_records": compact_ret["total_matching_records"],
        "records_truncated": compact_ret["records_truncated"],
        "records": compact_ret["records"],
    }
