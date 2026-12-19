from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from research_agent.agent.checkpoint import get_checkpointer
from research_agent.agent.graph import get_research_graph
from research_agent.core.config import get_settings
from research_agent.db.models import (
    ResearchEvent,
    ResearchReport,
    ResearchRun,
    ResearchSource,
    RunStatus,
)
from research_agent.db.session import AsyncSessionLocal
from research_agent.schemas.research import ResearchBriefCreate

logger = logging.getLogger(__name__)


def _brief_dict(brief: ResearchBriefCreate) -> dict[str, Any]:
    return {
        "topic": brief.topic,
        "goals": brief.goals,
        "constraints": brief.constraints,
        "audience": brief.audience,
        "depth": brief.depth.value,
        "seed_urls": [str(url) for url in brief.seed_urls],
        "metadata": brief.metadata,
    }


def _summarize_node_update(node_name: str, update: dict[str, Any]) -> dict[str, Any]:
    """Build a compact, structured execution trace payload for a LangGraph node."""
    meta = update.get("meta") if isinstance(update.get("meta"), dict) else {}
    summary: dict[str, Any] = {"node": node_name}

    if node_name == "normalize_brief":
        brief = update.get("brief") or {}
        summary.update(
            {
                "topic": brief.get("topic"),
                "depth": brief.get("depth"),
                "audience": brief.get("audience"),
                "goals_count": len(brief.get("goals") or []),
                "seed_urls_count": len(brief.get("seed_urls") or []),
            }
        )
    elif node_name == "plan_research":
        steps = update.get("plan") or []
        summary.update(
            {
                "steps_count": len(steps),
                "queries": [s.get("query") for s in steps if s.get("query")],
            }
        )
    elif node_name == "gather_evidence":
        steps = update.get("plan") or []
        evidence = update.get("evidence") or []
        summary.update(
            {
                "tool": "tavily_search",
                "tool_calls": meta.get("tool_calls", 0),
                "evidence_count": len(evidence),
                "steps": [
                    {
                        "query": s.get("query"),
                        "status": s.get("status"),
                        "error": s.get("error"),
                    }
                    for s in steps
                ],
            }
        )
    elif node_name == "fetch_pages":
        evidence = update.get("evidence") or []
        fetched_urls = [item["url"] for item in evidence if item.get("content") and item.get("url")]
        failed_fetches = [
            {"url": item.get("url"), "error": item.get("fetch_error")}
            for item in evidence
            if item.get("fetch_error")
        ]
        summary.update(
            {
                "tool": "fetch_url",
                "pages_fetched": meta.get("pages_fetched", len(fetched_urls)),
                "evidence_count": len(evidence),
                "fetched_urls": fetched_urls[:10],
                "failed_count": len(failed_fetches),
            }
        )
    elif node_name == "synthesize_report":
        report = update.get("report") or {}
        summary.update(
            {
                "title": report.get("title"),
                "sections_count": len(report.get("sections") or []),
                "cited_sources_count": len(report.get("sources") or []),
                "key_findings_count": len(report.get("key_findings") or []),
            }
        )
    elif node_name == "cite_and_verify":
        report = update.get("report") or {}
        verification = report.get("verification_summary") or {}
        summary.update(
            {
                "verification_status": verification.get("status"),
                "unchecked_sections": verification.get("unchecked_sections", 0),
                "verified_sections": verification.get("verified_sections", 0),
                "total_sections": verification.get("total_sections", 0),
                "unverified_headings": verification.get("unverified_headings", []),
                "summary_verified": verification.get("summary_verified"),
                "flagged_key_findings_count": verification.get("flagged_key_findings_count", 0),
            }
        )
    elif node_name == "plan_gap_fill":
        summary.update(
            {
                "retry": meta.get("verify_retries", 0),
                "gap_queries": meta.get("gap_queries", []),
                "tool_calls_used": meta.get("tool_calls", 0),
            }
        )
    elif node_name == "finalize_report":
        summary["error"] = update.get("error")

    if update.get("error"):
        summary["error"] = update["error"]
    return summary


async def _record_event(
    session: AsyncSession,
    run_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    *,
    level: str = "info",
) -> None:
    session.add(
        ResearchEvent(
            run_id=run_id,
            level=level,
            event_type=event_type,
            payload=payload,
        )
    )


async def create_run(
    session: AsyncSession,
    brief: ResearchBriefCreate,
    *,
    created_by: str | None = None,
) -> ResearchRun:
    settings = get_settings()
    run = ResearchRun(
        id=uuid.uuid4(),
        status=RunStatus.queued.value,
        brief=_brief_dict(brief),
        model_config_json={
            "llm_model": settings.llm_model,
            "max_tool_calls": settings.max_tool_calls,
            "max_gather_iterations": settings.max_gather_iterations,
            "max_search_results": settings.max_search_results,
            "search_provider": "tavily",
        },
        created_by=created_by,
    )
    session.add(run)
    await session.flush()
    await _record_event(
        session,
        run.id,
        "run.queued",
        {"topic": brief.topic, "depth": brief.depth.value, "audience": brief.audience},
    )
    await session.refresh(run)
    await session.commit()
    return run


async def get_run(session: AsyncSession, run_id: uuid.UUID) -> ResearchRun | None:
    result = await session.execute(
        select(ResearchRun)
        .where(ResearchRun.id == run_id)
        .options(
            selectinload(ResearchRun.report),
            selectinload(ResearchRun.sources),
        )
    )
    return result.scalar_one_or_none()


async def list_runs(session: AsyncSession, *, limit: int = 20) -> list[ResearchRun]:
    result = await session.execute(
        select(ResearchRun).order_by(ResearchRun.created_at.desc()).limit(limit)
    )
    return list(result.scalars().all())


async def get_run_events(session: AsyncSession, run_id: uuid.UUID) -> list[ResearchEvent]:
    result = await session.execute(
        select(ResearchEvent).where(ResearchEvent.run_id == run_id).order_by(ResearchEvent.id.asc())
    )
    return list(result.scalars().all())


async def _mark_run_failed(run_id: uuid.UUID, message: str) -> None:
    async with AsyncSessionLocal() as session:
        run = await get_run(session, run_id)
        if run is None:
            return
        run.status = RunStatus.failed.value
        run.error_message = message
        run.finished_at = datetime.now(UTC)
        await _record_event(session, run_id, "run.failed", {"error": message}, level="error")
        await session.commit()


async def execute_research_run(run_id: uuid.UUID, *, resume: bool = False) -> None:
    # Use short-lived DB sessions so no transaction stays idle while LangGraph runs
    # (which also avoids blocking checkpointer CREATE INDEX CONCURRENTLY on first run).
    async with AsyncSessionLocal() as session:
        run = await get_run(session, run_id)
        if run is None:
            logger.error("Run %s not found", run_id)
            return

        if resume and run.status == RunStatus.completed.value:
            logger.info("Run %s already completed; skip resume", run_id)
            return

        brief_copy = dict(run.brief or {})
        run.status = RunStatus.running.value
        if run.started_at is None:
            run.started_at = datetime.now(UTC)
        run.error_message = None
        await _record_event(
            session,
            run_id,
            "run.resumed" if resume else "run.started",
            {"resume": resume},
        )
        await session.commit()

    try:
        checkpointer = await get_checkpointer()
        graph = get_research_graph(checkpointer=checkpointer)
        config = {"configurable": {"thread_id": str(run_id)}}

        initial_state: dict[str, Any] | None
        merged_state: dict[str, Any]
        if resume:
            initial_state = None
            merged_state = {"plan": [], "evidence": [], "meta": {}}
        else:
            initial_state = {
                "run_id": str(run_id),
                "brief": brief_copy,
                "plan": [],
                "evidence": [],
                "report": None,
                "report_markdown": None,
                "error": None,
                "meta": {},
                "current_node": "start",
            }
            merged_state = dict(initial_state)

        async for chunk in graph.astream(initial_state, config=config, stream_mode="updates"):
            for node_name, update in chunk.items():
                if not isinstance(update, dict):
                    continue
                merged_state.update(update)
                plan_steps = merged_state.get("plan") or []
                meta = merged_state.get("meta") or {}
                level = "error" if update.get("error") else "info"
                async with AsyncSessionLocal() as session:
                    run = await get_run(session, run_id)
                    if run is not None:
                        run.plan = {
                            "steps": plan_steps,
                            "current_node": node_name,
                            "tool_calls": meta.get("tool_calls", 0),
                            "evidence_count": len(merged_state.get("evidence") or []),
                        }
                    await _record_event(
                        session,
                        run_id,
                        f"node.{node_name}",
                        _summarize_node_update(node_name, update),
                        level=level,
                    )
                    await session.commit()

        snapshot = await graph.aget_state(config)
        final_state = dict(snapshot.values) if snapshot and snapshot.values else merged_state

        error = final_state.get("error")
        report = final_state.get("report")
        report_markdown = final_state.get("report_markdown")
        evidence = final_state.get("evidence") or []
        plan = final_state.get("plan") or []
        meta = final_state.get("meta") or {}

        async with AsyncSessionLocal() as session:
            run = await get_run(session, run_id)
            if run is None:
                return

            run.plan = {
                "steps": plan,
                "current_node": final_state.get("current_node"),
                "tool_calls": meta.get("tool_calls", 0),
                "evidence_count": len(evidence),
            }
            if error or not report or not report_markdown:
                run.status = RunStatus.failed.value
                run.error_message = error or "Research finished without a report"
                run.finished_at = datetime.now(UTC)
                await _record_event(
                    session,
                    run_id,
                    "run.failed",
                    {"error": run.error_message},
                    level="error",
                )
                await session.commit()
                return

            await session.execute(delete(ResearchSource).where(ResearchSource.run_id == run_id))
            await session.execute(delete(ResearchReport).where(ResearchReport.run_id == run_id))

            cited_urls = {
                c.get("url")
                for section in report.get("sections") or []
                for c in section.get("citations") or []
                if c.get("url")
            }

            for item in evidence:
                url = item.get("url")
                if not url:
                    continue
                session.add(
                    ResearchSource(
                        run_id=run_id,
                        url=url,
                        title=item.get("title"),
                        snippet=item.get("snippet"),
                        raw_ref={
                            "tool": item.get("tool"),
                            "query": item.get("query"),
                            "cited": url in cited_urls,
                        },
                    )
                )

            await session.flush()
            sources_result = await session.execute(
                select(ResearchSource).where(ResearchSource.run_id == run_id)
            )
            db_sources = list(sources_result.scalars().all())
            url_to_id = {source.url: str(source.id) for source in db_sources}

            normalized_sources = []
            for source in report.get("sources") or []:
                url = source.get("url")
                if not url or url not in url_to_id:
                    continue
                normalized_sources.append(
                    {
                        "id": url_to_id[url],
                        "url": url,
                        "title": source.get("title"),
                    }
                )

            sections = []
            for section in report.get("sections") or []:
                citations = []
                for citation in section.get("citations") or []:
                    url = citation.get("url")
                    if url and url in url_to_id:
                        citations.append({"source_id": url_to_id[url], "url": url})
                sections.append(
                    {
                        "heading": section.get("heading"),
                        "content": section.get("content"),
                        "citations": citations,
                        "verified": section.get("verified"),
                        "unsupported_claims": section.get("unsupported_claims") or [],
                    }
                )

            report["sources"] = normalized_sources
            report["sections"] = sections

            session.add(
                ResearchReport(
                    run_id=run_id,
                    report_json=report,
                    report_markdown=report_markdown,
                )
            )
            run.status = RunStatus.completed.value
            run.finished_at = datetime.now(UTC)
            run.error_message = None
            await _record_event(
                session,
                run_id,
                "run.completed",
                {
                    "cited_sources": len(normalized_sources),
                    "total_evidence": len(db_sources),
                    "verification_summary": report.get("verification_summary") or {},
                },
            )
            await session.commit()
    except Exception as exc:
        logger.exception("Research run %s failed", run_id)
        await _mark_run_failed(run_id, str(exc))
