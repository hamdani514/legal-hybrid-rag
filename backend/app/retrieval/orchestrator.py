"""
The retrieval pipeline's single entry point.

STEP 10 of retrieval: runs every stage in order and returns the finished
response. This is the only module that imports from several pipeline steps at
once; it reimplements none of their logic.

    STAGE 1   preprocess         app.retrieval.query_preprocessor
    STAGE 2   embed              app.retrieval.query_embedder   (v1 path only)
    STAGE 3   chunk search       app.retrieval.chroma_client
    STAGE 3.5 rerank             app.retrieval.reranker
    STAGE 4   rank judgments     app.retrieval.chroma_client
    STAGE 5   section search     app.retrieval.node_searcher
    STAGE 6   expand context     app.retrieval.context_expander
    STAGE 7   assemble context   app.retrieval.context_assembler
    STAGE 8   generate answer    app.retrieval.llm_responder

Why the rerank sits between search and ranking
----------------------------------------------
The bi-encoder scores query and passage separately, which is what makes the
index searchable and also what limits it: measured on this corpus, sections
within a judgment sit only 0.029 cosine closer together than sections across
judgments. Ranking judgments on that margin is stable at eleven cases and
arbitrary at a thousand.

So stage 3 pulls a wide pool cheaply, stage 3.5 rescores the top of it with a
cross-encoder that reads query and passage together, and stage 4 ranks
judgments on those scores instead. The same reranked pool then feeds stage 5,
so the expensive model runs once per query rather than once per stage.

Many users at once
------------------
* **The event loop never runs model or CPU work.** Embedding, chunk search,
  reranking, section search and context assembly (a tiktoken loop) run in
  worker threads; the query record is written in a thread, fire-and-forget.
  Previously one search's embedding and its ~94 KB synchronous json.dump
  stalled every other request in the process.
* **The query is not embedded here on the v2 path.** v2 embeds for itself; the
  vector this module used to compute first was thrown away.
* **Only the top judgment is analysed with the search** (``ANSWER_TOP_ONLY``).
  Gemini's free tier allows 15 requests a minute for the whole project; three
  answers per search capped the system at ~5 searches a minute. The others
  carry ``answer_status="on_demand"`` and are analysed by
  :func:`answer_for_judgment` (POST /query/answer) when the user asks.
* **Every result carries an ``answer_status``** (contracts.ANSWER_STATUSES).
  A spent quota is "rate_limited" with no answer text, never the error
  sentinel rendered as if it were the analysis.
* **Answers are cached** by (normalised query, judgment) in an in-process LRU,
  with single-flight so two clicks on the same case spend one request. The
  context each judgment was given during the search is cached too, so an
  on-demand analysis reads exactly what the search assembled.

Every query's artefacts are recorded through app.retrieval.query_recorder
(slim by default; see that module).
"""

import asyncio
import sys
import time
from collections import OrderedDict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import HTTPException
from loguru import logger

from app.config import settings
from app.database import db
from app.retrieval.chroma_client import rank_judgments, search_chunks
from app.retrieval.context_assembler import assemble_all_judgments, assemble_judgment_context
from app.retrieval.context_expander import expand_all_judgments
from app.retrieval.contracts import (
    ANSWER_ERROR,
    ANSWER_ON_DEMAND,
    ANSWER_RATE_LIMITED,
    ANSWER_READY,
)
from app.retrieval.index_loader import get_nodes_for_judgment
from app.retrieval.llm_responder import generate_answer, generate_summary, status_of
from app.retrieval.mongo_fetcher import ID_FIELD, fetch_nodes
from app.retrieval.node_searcher import search_all_judgments
from app.retrieval.query_embedder import embed_query
from app.retrieval.query_preprocessor import preprocess
from app.retrieval.reranker import (
    RELEVANCE_KEY,
    RERANK_SCORE_KEY,
    is_enabled as rerank_enabled,
    rerank,
)
# Called through this module's global so the evaluation can swap it for a
# no-op (eval/evallib.quiet_pipeline patches orchestrator.record_query).
from app.retrieval.query_recorder import record_query

# Ingestion writes level 1 for root nodes; the index mirrors it as node_type.
ROOT_NODE_TYPE = "root"

MODE_ANSWER = "answer"
MODE_RETRIEVE_ONLY = "retrieve_only"

# Shown when nothing in the corpus answers the query. The wording matters: it
# says the archive does not hold an answer, not that no such law exists.
NO_RESULTS_MESSAGE = (
    "No relevant case is available in our data centre for this query. "
    "The archive holds reported judgments of the Supreme Court of Pakistan, "
    "and none of them address this question."
)

# The case-card fields a result carries, so an un-analysed result still says
# what the case is about (the frontend's "on demand" view).
# "bench" is the list of judges; the results list filters by judge name, and
# nothing else in the UI can supply it.
CARD_FIELDS = ("case_display", "subject", "headnote", "holding", "outcome",
               "appellant", "respondent", "decision_date", "bench", "card_status")


# ── Caches ──────────────────────────────────────────────────────────────────

class _LRU:
    """A small bounded mapping, most-recently-used last. Event-loop only."""

    def __init__(self, maxsize: int):
        self.maxsize = max(1, int(maxsize))
        self._data: OrderedDict = OrderedDict()

    def get(self, key):
        if key not in self._data:
            return None
        self._data.move_to_end(key)
        return self._data[key]

    def put(self, key, value) -> None:
        self._data[key] = value
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def __len__(self) -> int:
        return len(self._data)

    def clear(self) -> None:
        self._data.clear()


_answer_cache = _LRU(int(getattr(settings, "ANSWER_CACHE_SIZE", 512) or 512))
_context_cache = _LRU(int(getattr(settings, "ANSWER_CONTEXT_CACHE_SIZE", 256) or 256))
_inflight: dict[tuple[str, str], asyncio.Future] = {}
_background: set[asyncio.Task] = set()


def normalise_query(query: str) -> str:
    """The cache key form of a query: case and whitespace do not matter."""
    return " ".join((query or "").lower().split())


# ── Search results cache ─────────────────────────────────────────────────────
# A search is CPU-bound (~3 s, mostly the cross-encoder over long passages) and
# deterministic for a given query and index, so the same search within
# SEARCH_CACHE_TTL_S is served from memory: identical results, no model work.
# The key includes the number of indexed passages, so adding or removing a
# judgment never serves a stale result. Copies go in and out (callers mutate).
#
# Two more things make a crowd asking the same thing cheap:
# * the cache is checked BEFORE taking a place in the search queue
#   (app/api/search_slots.py), since a cached answer needs no CPU;
# * the same search already running is joined, not started again: 50 people
#   asking about bail at once cost one search, not 50 (and not 46 "busy").
_search_cache = _LRU(int(getattr(settings, "SEARCH_CACHE_SIZE", 256) or 256))
_inflight: dict = {}
search_cache_stats = {"hits": 0, "misses": 0, "joined": 0}


def _index_stamp() -> int:
    try:
        from app.retrieval.chroma_client import collection
        return int(collection.count())
    except Exception:  # noqa: BLE001 - no stamp means no caching for this call
        return -1


async def _retrieve_v2_cached(raw_query: str, top_k_judgments: int, top_k_sections: int) -> dict:
    import copy

    from app.retrieval.pipeline_v2 import retrieve_v2

    ttl = float(getattr(settings, "SEARCH_CACHE_TTL_S", 600) or 0)
    stamp = await asyncio.to_thread(_index_stamp) if ttl > 0 else -1
    key = (normalise_query(raw_query), int(top_k_judgments), int(top_k_sections), stamp)
    if stamp >= 0:
        hit = _search_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < ttl:
            search_cache_stats["hits"] += 1
            return copy.deepcopy(hit[1])
        running = _inflight.get(key)
        if running is not None:
            search_cache_stats["joined"] += 1
            return copy.deepcopy(await asyncio.shield(running))
    search_cache_stats["misses"] += 1
    future = asyncio.get_running_loop().create_future()
    if stamp >= 0:
        _inflight[key] = future
    try:
        # Only a search that really computes takes a place in the queue (503
        # "busy" when it is full; the route then refunds the daily count).
        from app.api.search_slots import search_slots

        async with search_slots().slot():
            result = await retrieve_v2(raw_query, top_k_judgments=top_k_judgments, top_k_sections=top_k_sections)
        if stamp >= 0:
            _search_cache.put(key, (time.monotonic(), copy.deepcopy(result)))
        future.set_result(copy.deepcopy(result))
        return result
    except BaseException as e:
        if not future.done():
            future.set_exception(e)
            future.exception()  # marked retrieved: no "never retrieved" warning when nobody joined
        raise
    finally:
        _inflight.pop(key, None)


async def _answer_cached(raw_query: str, judgment_id: str, context: str) -> tuple[str | None, str]:
    """Generate (or reuse) one judgment's analysis. Returns (answer, status).

    Only ready answers are cached: a rate-limited attempt must be retryable.
    Concurrent requests for the same (query, judgment) share one generation.
    """
    key = (normalise_query(raw_query), judgment_id)
    cached = _answer_cache.get(key)
    if cached is not None:
        return cached, ANSWER_READY

    pending = _inflight.get(key)
    if pending is not None:
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            if not pending.cancelled():
                raise  # this request itself was cancelled
            # The request that was generating went away (client disconnect);
            # generate here instead of failing a request that is still live.

    future: asyncio.Future = asyncio.get_running_loop().create_future()
    _inflight[key] = future
    try:
        response = await generate_answer(raw_query, context)
        status = status_of(response)
        result = (str(response), ANSWER_READY) if status == ANSWER_READY else (None, status)
        if status == ANSWER_READY:
            _answer_cache.put(key, result[0])
        future.set_result(result)
        return result
    except asyncio.CancelledError:
        if not future.done():
            future.cancel()  # waiters see a cancelled future and generate themselves
        raise
    except BaseException as e:
        if not future.done():
            future.set_exception(e)
            future.exception()  # mark retrieved: waiters re-raise, nobody logs it twice
        raise
    finally:
        _inflight.pop(key, None)


def _record_in_background(**kwargs) -> None:
    """Write the query record in a worker thread without awaiting it."""
    recorder = record_query  # module global, possibly replaced by the eval
    try:
        task = asyncio.get_running_loop().create_task(asyncio.to_thread(recorder, **kwargs))
    except Exception as e:  # recording is diagnostic; never fail a search over it
        logger.warning(f"Could not schedule the query record: {e}")
        return
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _documents_meta_for(judgment_ids: list[str]) -> dict[str, dict]:
    """Map judgment ids to their original PDF filenames and drive information.

    Node documents do not carry the filename; it lives on the `documents`
    collection, keyed by pdf_id.
    """
    if db.database is None or not judgment_ids:
        return {}

    cursor = db.database.documents.find(
        {"pdf_id": {"$in": judgment_ids}}, {"pdf_id": 1, "filename": 1, "drive": 1}
    )
    meta = {}
    async for d in cursor:
        drive_info = d.get("drive") if isinstance(d.get("drive"), dict) else {}
        meta[d["pdf_id"]] = {
            "filename": d.get("filename", ""),
            "has_drive_file": bool(drive_info.get("file_id")),
            "drive_file_id": drive_info.get("file_id"),
        }
    return meta


# The benches, built from every card on first use and kept for BENCH_NAMES_TTL_S:
#   names    each judge's name as the archive knows it (bench.canonical_names)
#   headers  for a card whose bench the extractor missed (about one in seven),
#            the judges listed at the head of the judgment (bench.bench_from_header)
BENCH_NAMES_TTL_S = 6 * 3600
_benches: dict = {"at": 0.0, "names": {}, "headers": {}}
_benches_lock = asyncio.Lock()


async def benches() -> dict:
    """{"names": {name key: name}, "headers": {judgment id: [judges]}}; empty
    when the cards cannot be read."""
    if _benches["names"] and time.monotonic() - _benches["at"] < BENCH_NAMES_TTL_S:
        return _benches
    async with _benches_lock:
        if _benches["names"] and time.monotonic() - _benches["at"] < BENCH_NAMES_TTL_S:
            return _benches
        if db.database is None:
            return _benches
        from collections import Counter
        from app.retrieval.bench import bench_from_header, canonical_names, clean_bench
        try:
            counts: Counter = Counter()
            missing: list[str] = []
            async for c in db.database.case_cards.find({}, {"_id": 0, "judgment_id": 1, "bench": 1}):
                judges = clean_bench(c.get("bench"))
                if judges:
                    counts.update(judges)
                elif c.get("judgment_id"):
                    missing.append(c["judgment_id"])
            headers: dict[str, list[str]] = {}
            if missing:
                async for n in db.database.nodes.find({"pdf_id": {"$in": missing}, "section_type": "HEADER_CORAM"},
                                                      {"_id": 0, "pdf_id": 1, "text": 1}):
                    if n["pdf_id"] not in headers:
                        judges = bench_from_header(n.get("text"))
                        if judges:
                            headers[n["pdf_id"]] = judges
                            counts.update(judges)
            names = await asyncio.to_thread(canonical_names, dict(counts))
        except Exception as e:  # names as cleaned, without the archive-wide spelling
            logger.warning(f"Judge names could not be built: {e}")
            return _benches
        _benches.update(at=time.monotonic(), names=names, headers=headers)
        logger.info(f"Benches: {len(names)} judge names; {len(headers)} of {len(missing)} missing benches read from headers")
        return _benches


async def _cards_for(judgment_ids: list[str]) -> dict[str, dict]:
    """Map judgment ids to the display fields of their case cards ({} if none)."""
    if db.database is None or not judgment_ids:
        return {}
    from app.retrieval.bench import tidy_bench
    from app.retrieval.case_sections import case_sections, provisions
    known = await benches()
    names, headers = known["names"], known["headers"]
    try:
        cursor = db.database.case_cards.find(
            {"judgment_id": {"$in": judgment_ids}},
            {"_id": 0, "judgment_id": 1, "statutes": 1, "issues": 1, **{f: 1 for f in CARD_FIELDS}},
        )
        cards = {}
        async for c in cursor:
            card = {f: c[f] for f in CARD_FIELDS if c.get(f) not in (None, "", [])}
            # One entry per judge, each named one way across the archive: the
            # results, summary, analysis, comparison and Judge filter all use it.
            judges = tidy_bench(card.get("bench") or headers.get(c["judgment_id"]), names)
            if judges:
                card["bench"] = judges
            # Which sections the case is about (shown on the result, its summary
            # and its analysis), and every provision it involves (what the
            # Section filter matches): app/retrieval/case_sections.py.
            shown = case_sections(c)
            if shown["sections"]:
                card["sections"] = shown["sections"]
                card["sections_source"] = shown["source"]
            involved = provisions(c)
            if involved:
                card["provisions"] = involved
            if card:
                cards[c["judgment_id"]] = card
        return cards
    except Exception as e:  # a card is a nicety; the result stands without it
        logger.warning(f"Case cards unavailable for results: {e}")
        return {}


async def retrieve_and_answer(
    raw_query: str,
    top_k_judgments: int = 5,
    top_k_sections: int = 3,
    mode: str = MODE_ANSWER,
    user_id: str | None = None,
) -> dict:
    """Run the whole retrieval pipeline for one query.

    Args:
        raw_query: The researcher's question or case description, as typed.
        top_k_judgments: How many judgments stage 3 should return.
        top_k_sections: How many sections stage 4 keeps per judgment.
        mode: ``"answer"`` to analyse the best match (all matches when
            ANSWER_TOP_ONLY is off), ``"retrieve_only"`` to stop after
            assembling context.
        user_id: The authenticated user, recorded with the query.

    Returns:
        The finished response: the query, its intent, the ranked judgments with
        their assembled context and ``answer_status``, and the answer for the
        top match.
    """
    timings: dict[str, float] = {}
    started = time.perf_counter()

    def mark(stage: str, since: float) -> float:
        now = time.perf_counter()
        timings[stage] = (now - since) * 1000
        return now

    # STAGE 1 — preprocess (regex and a dictionary; microseconds)
    cleaned_query, intent = preprocess(raw_query)
    t = mark("preprocess", started)

    # STAGES 2-5 come from one of two pipelines.
    #
    # v1 is the dense-only path below. v2 (app.retrieval.pipeline_v2) runs the
    # query analyzer, five retrievers, judgment-level fusion, the cross-encoder
    # over each judgment's best passages and, optionally, the LLM judge — and
    # returns parent_results and stage2_results in exactly v1's shapes, so
    # everything from abstention onward is shared.
    #
    # v2 is opt-in (USE_V2_PIPELINE) and read on every call, so the evaluation
    # harness can switch between the two without a restart. Any failure inside
    # v2 falls back to v1 for that query: a search must never fail because the
    # newer path did.
    pipeline = "v2" if getattr(settings, "USE_V2_PIPELINE", False) else "v1"
    reasons: dict[str, str] = {}
    # v2 may explain an empty result ("too general") or flag a browse ("broad
    # query: judgments about family matters"); v1 never sets these.
    v2_message = ""
    notice = ""
    stage2_results: dict = {}
    candidates: list = []
    reranked = False
    parent_results: list = []
    query_vector = None
    # Whether more_results can fetch further judgments (v2 only).
    has_more = False

    if pipeline == "v2":
        try:
            v2 = await _retrieve_v2_cached(raw_query, top_k_judgments, top_k_sections)
            candidates = v2.get("candidates") or []
            reranked = bool(v2.get("reranked"))
            parent_results = v2.get("parent_results") or []
            stage2_results = v2.get("stage2_results") or {}
            reasons = v2.get("reasons") or {}
            has_more = bool(v2.get("has_more"))
            v2_message = v2.get("message") or ""
            notice = v2.get("notice") or ""
            query_vector = v2.get("query_vector")  # only for the full (non-slim) record
            for stage, ms in (v2.get("timings_ms") or {}).items():
                timings[f"v2.{stage}"] = float(ms)
            t = time.perf_counter()
        except HTTPException:
            # "Search is busy" from the queue: tell the user (not counted). Falling
            # back to v1 here would run an uncapped search instead.
            raise
        except Exception:
            logger.exception("Pipeline v2 failed; falling back to v1 for this query")
            pipeline = "v1"
            t = time.perf_counter()

    if pipeline == "v1":
        # STAGE 2 — embed (v1 only; in a thread, through the inference slots)
        query_vector = await asyncio.to_thread(embed_query, cleaned_query)
        t = mark("embed", t)

        # STAGE 3 — chunk-level search across the corpus
        candidates = await asyncio.to_thread(search_chunks, query_vector)
        t = mark("chunk_search", t)

        # STAGE 3.5 — rerank the top of the pool with a cross-encoder
        candidates = await asyncio.to_thread(rerank, cleaned_query, candidates)
        reranked = rerank_enabled() and any(RERANK_SCORE_KEY in c for c in candidates)
        t = mark("rerank", t)

        # STAGE 4 — group the scored chunks into a judgment ranking, discarding
        # anything that does not clear the relevance floor.
        parent_results = rank_judgments(
            candidates,
            top_k=top_k_judgments,
            # Rank and display on the calibrated figure: the raw logit is
            # unbounded and negative, and this score reaches the UI.
            score_key=RELEVANCE_KEY if reranked else "score",
        )
        t = mark("judgment_rank", t)

    judgment_ids = [r["judgment_id"] for r in parent_results]

    # Nothing cleared the floor. Stop here: do not expand context, do not
    # assemble it, and above all do not call the LLM. Handing an unrelated
    # judgment to a model and asking it to answer a legal question is how a
    # query about a bail case comes back with another case's disposition
    # attached — which is not a poor answer but a fabricated one.
    if not parent_results:
        logger.info(f"No judgment cleared the relevance floor for query: {cleaned_query!r}")
        _record_in_background(
            original_query=raw_query,
            cleaned_query=cleaned_query,
            intent=intent,
            embedding=query_vector,
            user_id=user_id,
            extra={
                "mode": mode,
                "pipeline": pipeline,
                "reranked": reranked,
                "stage1_candidates": len(candidates),
                "no_results": True,
                "best_relevance": max(
                    (c.get(RELEVANCE_KEY, 0.0) for c in candidates), default=0.0
                ),
                "timings_ms": {k: round(v, 1) for k, v in timings.items()},
            },
        )
        return {
            "query": raw_query,
            "cleaned_query": cleaned_query,
            "intent": intent,
            "mode": mode,
            "pipeline": pipeline,
            "reranked": reranked,
            "judgments": [],
            "top_judgment_answer": None,
            "no_results": True,
            "message": v2_message or NO_RESULTS_MESSAGE,
        }

    # STAGE 5 — section-level search, reusing the reranked scores where it can.
    # v2 has already chosen each judgment's sections from its evidence.
    if pipeline == "v1":
        stage2_results = await asyncio.to_thread(
            search_all_judgments,
            query_vector,
            judgment_ids,
            top_k_per_judgment=top_k_sections,
            candidates=candidates,
        )
        t = mark("section_search", t)

    # STAGES 6-7 — expand and assemble each judgment's context.
    expanded, assembled, docs_meta, cards = await _assemble(raw_query, judgment_ids, stage2_results)
    t = mark("assemble", t)

    # STAGE 8 — analyse. Only judgments that survived the relevance floor reach
    # this point, so no call is spent on an unrelated case. With ANSWER_TOP_ONLY
    # only the best match is analysed now; the rest are "on_demand" and cost
    # nothing unless the user opens them. The model receives the RAW query: its
    # fit check compares the judgment with the user's own description, which
    # the keyword-cleaned form no longer contains.
    answers: list[str | None] = [None] * len(assembled)
    statuses: list[str] = [ANSWER_ON_DEMAND] * len(assembled)
    if mode == MODE_ANSWER and assembled:
        top_only = bool(getattr(settings, "ANSWER_TOP_ONLY", True))
        targets = [0] if top_only else list(range(len(assembled)))
        answerable = [i for i in targets if assembled[i].get("context")]
        for i in targets:
            if i not in answerable:
                statuses[i] = ANSWER_ERROR  # nothing to analyse it from
        if answerable:
            generated = await asyncio.gather(*(
                _answer_cached(raw_query, assembled[i]["judgment_id"], assembled[i]["context"])
                for i in answerable
            ))
            for index, (answer, status) in zip(answerable, generated):
                answers[index], statuses[index] = answer, status

    top_judgment_answer = answers[0] if answers else None
    mark("generate", t)

    judgments = _describe(parent_results, expanded, assembled, docs_meta, cards, reasons, answers, statuses)

    total_ms = (time.perf_counter() - started) * 1000
    logger.info(
        "Retrieval complete in {:.0f}ms | ".format(total_ms)
        + " | ".join(f"{stage} {ms:.0f}ms" for stage, ms in timings.items())
    )

    _record_in_background(
        original_query=raw_query,
        cleaned_query=cleaned_query,
        intent=intent,
        embedding=query_vector,
        user_id=user_id,
        extra={
            "mode": mode,
            "reranked": reranked,
            "stage1_candidates": len(candidates),
            "stage1_judgments": parent_results,
            "stage2_sections": stage2_results,
            "expanded_context": expanded,
            "assembled_contexts": assembled,
            "pipeline": pipeline,
            "judge_reasons": reasons,
            "answer": top_judgment_answer,
            "answer_statuses": {j["judgment_id"]: j["answer_status"] for j in judgments},
            "timings_ms": {k: round(v, 1) for k, v in timings.items()},
        },
    )

    return {
        "query": raw_query,
        "cleaned_query": cleaned_query,
        "intent": intent,
        "mode": mode,
        "pipeline": pipeline,
        "reranked": reranked,
        "judgments": judgments,
        "top_judgment_answer": top_judgment_answer,
        "has_more": has_more,
        "no_results": False,
        "message": "",
        "notice": notice,
    }


async def _assemble(raw_query: str, judgment_ids: list[str], stage2_results: dict):
    """Stages 6-7 for the judgments shown: expand and assemble each one's
    context (cached for an on-demand analysis), with its document and card.

    Returns ``(expanded, assembled, docs_meta, cards)``.
    """
    # Judgments concurrently, alongside the lookups the response needs anyway.
    expanded, docs_meta, cards = await asyncio.gather(
        expand_all_judgments(stage2_results),
        _documents_meta_for(judgment_ids),
        _cards_for(judgment_ids),
    )
    # tiktoken counting: CPU, so in a thread
    assembled = await asyncio.to_thread(assemble_all_judgments, expanded)

    norm = normalise_query(raw_query)
    for c in assembled:
        if c.get("context"):
            _context_cache.put((norm, c["judgment_id"]), c["context"])
    return expanded, assembled, docs_meta, cards


def _describe(parent_results, expanded, assembled, docs_meta, cards, reasons,
              answers=None, statuses=None) -> list[dict]:
    """One response entry per assembled judgment, in ranked order."""
    answers = answers or []
    statuses = statuses or []
    # Section labels come from the expanded documents; the Chroma metadata that
    # stage 4 returns does not carry section_type.
    sections_by_judgment = {
        e["judgment_id"]: [s["section_type"] for s in e["retrieved_sections"]]
        for e in expanded
    }
    scores_by_judgment = {r["judgment_id"]: r["score"] for r in parent_results}
    # v2 labels each result "high" or "medium"; v1 results carry no label.
    confidence_by_judgment = {r["judgment_id"]: r.get("confidence", "") for r in parent_results}

    return [
        {
            "judgment_id": c["judgment_id"],
            "filename": docs_meta.get(c["judgment_id"], {}).get("filename", ""),
            "heading": c.get("heading", ""),
            "similarity_score": scores_by_judgment.get(c["judgment_id"], 0.0),
            "confidence": confidence_by_judgment.get(c["judgment_id"], ""),
            "sections_retrieved": sections_by_judgment.get(c["judgment_id"], []),
            "context": c["context"],
            "token_count": c["token_count"],
            "llm_answer": answers[idx] if idx < len(answers) else None,
            "answer_status": statuses[idx] if idx < len(statuses) else ANSWER_ON_DEMAND,
            "card": cards.get(c["judgment_id"]),
            "download_url": f"/api/admin/judgments/{c['judgment_id']}/download",
            "has_drive_file": docs_meta.get(c["judgment_id"], {}).get("has_drive_file", False),
            # The LLM judge's one-line justification, when v2 ran it.
            "reason": reasons.get(c["judgment_id"], ""),
        }
        for idx, c in enumerate(assembled)
    ]


def _card_date(raw) -> "date | None":
    """A case card's decision date ("28.12.2021", DD.MM.YYYY; or ISO) as a date."""
    import re
    from datetime import date

    text = str(raw or "").strip()
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", text)
    try:
        if m:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return None


# Titles that are not part of a judge's name: "Justice Mian Saqib Nisar, HCJ"
# is found by "Saqib Nisar", "Mian Saqib Nisar" or "Justice Saqib Nisar".
_JUDGE_TITLES = {"justice", "mr", "mrs", "ms", "miss", "j", "cj", "hcj", "acj", "chief",
                 "the", "hon", "honourable", "honorable", "sir", "dr"}
# Between two judges typed in the Judge field.
_JUDGE_SPLIT = __import__("re").compile(r"\s*(?:[,;&]|\band\b)\s*", __import__("re").I)
# Words that join parties in a case title, not part of a name.
_PARTY_JOINERS = {"v", "vs", "versus", "and", "others", "other", "ors", "another", "anr", "through", "thr",
                  "its", "etc", "the"}


def _compact(text) -> str:
    """Lower-case letters and digits only: "judgement_C_P_L_A_3031_2021" ->
    "judgementcpla30312021"."""
    import re
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _words(text, drop: set[str] = frozenset()) -> list[str]:
    """The words of a filter field. Dots are removed first, so an abbreviation
    stays one word: "C.P.L.A. 3031 2021" -> ["cpla", "3031", "2021"]."""
    import re
    flat = str(text or "").lower().replace(".", "")
    return [w for w in re.split(r"[^a-z0-9]+", flat) if w and w not in drop]


def filters_active(filters: dict | None) -> bool:
    return bool(filters) and any(str(v or "").strip() for v in filters.values())


def matches_filters(judgment_id: str, card: dict, filename: str, filters: dict) -> bool:
    """Whether one judgment matches the researcher's filters. Empty fields never
    exclude; the fields combine with AND. Mirrors matchesFilters in
    frontend/src/user/components/ResultsFilter.jsx."""
    from datetime import date

    outcome = str(filters.get("outcome") or "").strip()
    if outcome and str(card.get("outcome") or "") != outcome:
        return False

    # Judge: each judge typed ("Mansoor Ali Shah, Ayesha Malik", "A and B")
    # must be on the bench; one judge carries all the words of its name.
    judge_groups = [g for g in (_words(part, _JUDGE_TITLES) for part in _JUDGE_SPLIT.split(str(filters.get("judge") or "")))
                    if g]
    if judge_groups:
        from app.retrieval.bench import clean_bench
        bench = card.get("bench")
        judges = clean_bench(bench) or ([str(j) for j in bench if j] if isinstance(bench, list) else [])
        for group in judge_groups:
            if not any(all(w in _compact(j) for w in group) for j in judges):
                return False

    start, end = str(filters.get("from") or "").strip(), str(filters.get("to") or "").strip()
    if start or end:
        when = _card_date(card.get("decision_date"))
        if when is None:   # no usable date cannot be shown to fall inside a range
            return False
        try:
            if start and when < date.fromisoformat(start):
                return False
            if end and when > date.fromisoformat(end):
                return False
        except ValueError:
            return False

    # Case number or party: every word typed must appear, ignoring spaces, dots
    # and underscores — "C.P.L.A. 3031 2021" finds judgement_C_P_L_A_3031_2021,
    # "3031 of 2021" finds "Civil Petition No. 3031 of 2021".
    # Words that join two parties are not part of either: "Agha Siraj Durrani
    # vs NAB" finds the case, as does "versus", "and others", "through".
    query_words = _words(filters.get("query"), _PARTY_JOINERS)
    if query_words:
        hay = _compact(" ".join(str(x) for x in (card.get("case_display"), filename, judgment_id,
                                                card.get("appellant"), card.get("respondent"),
                                                card.get("subject")) if x))
        if not all(w in hay for w in query_words):
            return False

    # Section: "302", "302(b) PPC", "489-F", "302, 34" (every one must apply).
    section = str(filters.get("section") or "").strip()
    if section:
        from app.retrieval.case_sections import matches_sections
        if not matches_sections(card, section):
            return False
    return True


def _filter_matcher(filters: dict):
    """An async ``ids -> matching ids`` for pipeline_v2.more_v2, from case cards
    and document filenames (two indexed lookups, whatever the candidate count)."""
    async def matcher(judgment_ids: list[str]) -> set[str]:
        cards = await _cards_for(judgment_ids)
        meta = await _documents_meta_for(judgment_ids)
        return {
            jid for jid in judgment_ids
            if matches_filters(jid, cards.get(jid, {}), meta.get(jid, {}).get("filename", ""), filters)
        }
    return matcher


async def more_results(
    raw_query: str, shown: list[str], top_k_sections: int = 3, filters: dict | None = None,
    known: list[str] | None = None,
) -> dict:
    """The next page of judgments for a search ("More relevant cases").

    ``shown`` is every judgment already on screen for this query. The pipeline
    scores the next part of the same candidate list (pipeline_v2.more_v2), so
    nothing here repeats the search. No analysis is generated: every result is
    ``on_demand`` and spends Gemini quota only if the user opens it.

    With ``filters`` (outcome, from, to, query, judge, section), the page is
    the next judgments that match them, drawn from every candidate the query
    found — not only from those already on screen. ``known``: the judgments
    the search itself showed, always among those candidates (see MoreRequest).

    Returns:
        ``{"judgments": [...], "has_more": bool}`` — empty on the v1 pipeline,
        which has no candidate list to page through.
    """
    if not getattr(settings, "USE_V2_PIPELINE", False):
        return {"judgments": [], "has_more": False}

    from app.retrieval.pipeline_v2 import more_v2

    matcher = _filter_matcher(filters) if filters_active(filters) else None
    page = await more_v2(raw_query, shown, top_k_sections=top_k_sections, matcher=matcher, known=known)
    parent_results = page.get("parent_results") or []
    if not parent_results:
        return {"judgments": [], "has_more": False}

    judgment_ids = [r["judgment_id"] for r in parent_results]
    expanded, assembled, docs_meta, cards = await _assemble(
        raw_query, judgment_ids, page.get("stage2_results") or {}
    )
    judgments = _describe(parent_results, expanded, assembled, docs_meta, cards, page.get("reasons") or {})
    return {"judgments": judgments, "has_more": bool(page.get("has_more"))}


async def answer_for_judgment(raw_query: str, judgment_id: str) -> dict:
    """Analyse one judgment against a query on demand (POST /query/answer).

    Reads the context the search assembled for this (query, judgment) when it
    is still cached, otherwise the judgment's full context. Answers are cached
    by (normalised query, judgment).

    Returns:
        ``{"judgment_id", "answer", "answer_status", "cached", "found"}``;
        ``found`` is False for an unknown judgment.
    """
    key = (normalise_query(raw_query), judgment_id)
    cached = _answer_cache.get(key)
    if cached is not None:
        return {"judgment_id": judgment_id, "answer": cached, "answer_status": ANSWER_READY,
                "cached": True, "found": True}

    context = _context_cache.get(key)
    if not context:
        _, context = await build_judgment_context(judgment_id)
    if not context:
        return {"judgment_id": judgment_id, "answer": None, "answer_status": ANSWER_ERROR,
                "cached": False, "found": False}

    answer, status = await _answer_cached(raw_query, judgment_id, context)
    return {"judgment_id": judgment_id, "answer": answer, "answer_status": status,
            "cached": False, "found": True}


async def build_judgment_context(judgment_id: str) -> tuple[str, str]:
    """Assemble the full context of one judgment, independent of any query.

    Used by summarisation, which names the judgment outright rather than
    searching for it, and by on-demand answers whose search context expired.

    Args:
        judgment_id: The judgment to assemble.

    Returns:
        A ``(filename, context)`` tuple; context is "" if the judgment is
        unknown.
    """
    entries = get_nodes_for_judgment(judgment_id)
    if not entries:
        logger.warning(f"No index entries for judgment_id={judgment_id}")
        return "", ""

    nodes = await fetch_nodes([e["mongo_doc_id"] for e in entries])
    if not nodes:
        return "", ""

    root_ids = {e["mongo_doc_id"] for e in entries if e.get("node_type") == ROOT_NODE_TYPE}
    root_node = next((n for n in nodes.values() if n[ID_FIELD] in root_ids), None)

    # Every section counts as expanded here: nothing was retrieved by score.
    expanded = {
        "judgment_id": judgment_id,
        "root_node": root_node,
        "retrieved_sections": [],
        "expanded_sections": [
            {
                "section_type": n.get("section_type") or "",
                "text": n.get("text") or "",
                "score": 0.0,
                "is_directly_retrieved": False,
                "mongo_doc_id": n[ID_FIELD],
                "heading": n.get("title") or "",
            }
            for n in nodes.values()
            if n[ID_FIELD] not in root_ids
        ],
    }

    # _filenames_for was renamed to _documents_meta_for and this call site was
    # missed, so summarisation raised NameError for every judgment.
    meta = await _documents_meta_for([judgment_id])
    filename = meta.get(judgment_id, {}).get("filename", "")
    return filename, await asyncio.to_thread(assemble_judgment_context, expanded)


async def summarize_judgment(judgment_id: str) -> tuple[str, str]:
    """Summarise one judgment.

    Args:
        judgment_id: The judgment to summarise.

    Returns:
        A ``(filename, summary)`` tuple. The summary is an LLMText whose
        ``status`` says whether it is a real summary or a busy/failed notice.
    """
    filename, context = await build_judgment_context(judgment_id)
    if not context:
        return filename, "Judgment not found."
    return filename, await generate_summary(context)


if __name__ == "__main__":
    from app.database import connect_db

    async def main() -> None:
        await connect_db()

        # An in-corpus query. The old fixture asked about bail and murder,
        # which this archive does not hold — since abstention was added that
        # query correctly returns nothing, so it can no longer stand in for
        # the happy path.
        query = "evacuee land granted and later disputed in Tando Adam"
        result = await retrieve_and_answer(query, top_k_judgments=3, top_k_sections=2, mode=MODE_ANSWER)

        print(f"Query: {result['query']}")
        print(f"Intent: {result['intent']}")
        print(f"Judgments found: {len(result['judgments'])}")
        for j in result["judgments"]:
            print(f"  {j['filename']}  score={j['similarity_score']:.4f}  "
                  f"status={j['answer_status']}  sections={j['sections_retrieved']}")

        if result["top_judgment_answer"]:
            print("\nLLM Answer:")
            print(result["top_judgment_answer"])

        judgments = result["judgments"]
        assert judgments, "no judgments returned"
        assert all(j["filename"] for j in judgments), "filename not resolved"
        assert all(j["sections_retrieved"] for j in judgments), "no section labels"
        assert all(0.0 <= j["similarity_score"] <= 1.0 for j in judgments), \
            "a relevance score fell outside 0..1"
        assert all(j["answer_status"] in (ANSWER_READY, ANSWER_ON_DEMAND, ANSWER_RATE_LIMITED, ANSWER_ERROR)
                   for j in judgments)
        top = judgments[0]
        assert top["llm_answer"] == result["top_judgment_answer"]
        assert top["answer_status"] in (ANSWER_READY, ANSWER_RATE_LIMITED), top["answer_status"]
        if top["answer_status"] == ANSWER_READY:
            assert top["llm_answer"] and not top["llm_answer"].startswith("Error"), top["llm_answer"]
        else:
            assert top["llm_answer"] is None, "a rate-limited result carried answer text"
        if getattr(settings, "ANSWER_TOP_ONLY", True):
            assert all(j["answer_status"] == ANSWER_ON_DEMAND and j["llm_answer"] is None
                       for j in judgments[1:]), "a non-top judgment was analysed with the search"

        # On demand: the second judgment is analysed when asked, then cached.
        if len(judgments) > 1:
            second = judgments[1]["judgment_id"]
            first = await answer_for_judgment(query, second)
            assert first["found"] and first["answer_status"] in (ANSWER_READY, ANSWER_RATE_LIMITED), first
            if first["answer_status"] == ANSWER_READY:
                again = await answer_for_judgment("  EVACUEE land granted and later disputed in tando adam ", second)
                assert again["cached"] and again["answer"] == first["answer"], "answer cache missed"
                print(f"\nOn-demand answer for #2 ({len(first['answer'])} chars), cached on repeat.")
        missing = await answer_for_judgment(query, "no-such-judgment")
        assert not missing["found"] and missing["answer"] is None

        # Abstention. This is the property that matters most: a query with no
        # answer in the corpus must return nothing at all — no judgments, no
        # downloads, and above all no disposition borrowed from an unrelated
        # case. Getting this wrong is how "imran khan bail case" came back
        # reporting that an appeal had been allowed.
        empty = await retrieve_and_answer("imran khan bail case", top_k_judgments=3)
        assert empty["no_results"] is True, "an out-of-corpus query returned results"
        assert empty["judgments"] == [], "an out-of-corpus query returned judgments"
        assert empty["top_judgment_answer"] is None, "an out-of-corpus query was answered"
        assert empty["message"], "no explanation given for the empty result"
        print(f"\nAbstention OK: {empty['message'][:62]}...")

        retrieve_only = await retrieve_and_answer(
            "did the Service Tribunal have jurisdiction to entertain the service appeal",
            top_k_judgments=2,
            mode=MODE_RETRIEVE_ONLY,
        )
        assert retrieve_only["top_judgment_answer"] is None, "retrieve_only generated an answer"
        assert all(j["answer_status"] == ANSWER_ON_DEMAND for j in retrieve_only["judgments"])
        await asyncio.gather(*list(_background), return_exceptions=True)
        print("\nOK: orchestrator verified (top answer + on-demand + cache + abstention + retrieve_only).")

    asyncio.run(main())
