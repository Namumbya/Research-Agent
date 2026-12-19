from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from research_agent.agent.llm import get_chat_model
from research_agent.agent.state import ResearchState
from research_agent.agent.tools.fetch import fetch_url
from research_agent.agent.tools.tavily import tavily_search
from research_agent.core.config import get_settings

logger = logging.getLogger(__name__)


class PlanStep(BaseModel):
    question: str
    query: str


class ResearchPlan(BaseModel):
    steps: list[PlanStep] = Field(min_length=1, max_length=8)


class ReportSection(BaseModel):
    heading: str
    content: str
    citation_urls: list[str] = Field(default_factory=list)


class StructuredReport(BaseModel):
    title: str
    executive_summary: str
    sections: list[ReportSection] = Field(default_factory=list)
    key_findings: list[str] = Field(default_factory=list)
    risks_or_unknowns: list[str] = Field(default_factory=list)
    follow_up_questions: list[str] = Field(default_factory=list)


class SectionVerdict(BaseModel):
    index: int
    supported: bool
    unsupported_claims: list[str] = Field(default_factory=list)


class VerificationResult(BaseModel):
    verdicts: list[SectionVerdict] = Field(default_factory=list)
    summary_supported: bool | None = None
    summary_unsupported_claims: list[str] = Field(default_factory=list)
    unsupported_key_findings: list[str] = Field(default_factory=list)


DEPTH_QUERY_LIMIT = {
    "quick": 2,
    "standard": 4,
    "deep": 6,
}


def _budget_for_depth(depth: str) -> int:
    settings = get_settings()
    return min(DEPTH_QUERY_LIMIT.get(depth, 4), settings.max_gather_iterations)


async def normalize_brief(state: ResearchState) -> dict[str, Any]:
    brief = dict(state.get("brief") or {})
    brief.setdefault("audience", "general")
    brief.setdefault("depth", "standard")
    brief.setdefault("goals", [])
    brief.setdefault("constraints", [])
    brief.setdefault("seed_urls", [])
    return {
        "brief": brief,
        "evidence": list(state.get("evidence") or []),
        "plan": list(state.get("plan") or []),
        "meta": {"tool_calls": 0, "evidence_count": 0},
        "current_node": "normalize_brief",
        "error": None,
    }


async def plan_research(state: ResearchState) -> dict[str, Any]:
    brief = state["brief"]
    depth = brief.get("depth", "standard")
    max_steps = _budget_for_depth(depth)

    llm = get_chat_model(cheap=True).with_structured_output(ResearchPlan)
    prompt = (
        f"Topic: {brief['topic']}\n"
        f"Goals: {brief.get('goals')}\n"
        f"Constraints: {brief.get('constraints')}\n"
        f"Audience: {brief.get('audience')}\n"
        f"Produce at most {max_steps} concrete web search steps."
    )
    plan: ResearchPlan = await llm.ainvoke(
        [
            SystemMessage(
                content=(
                    "You plan business research. Return focused search queries only. "
                    "Do not invent sources."
                )
            ),
            HumanMessage(content=prompt),
        ]
    )
    steps = [
        {"question": step.question, "query": step.query, "status": "pending"}
        for step in plan.steps[:max_steps]
    ]
    return {"plan": steps, "current_node": "plan_research"}


async def gather_evidence(state: ResearchState) -> dict[str, Any]:
    settings = get_settings()
    plan = list(state.get("plan") or [])
    evidence = list(state.get("evidence") or [])
    meta = dict(state.get("meta") or {})
    tool_calls = int(meta.get("tool_calls") or 0)
    seen_urls = {item.get("url") for item in evidence if item.get("url")}

    for step in plan:
        if step.get("status") == "done":
            continue
        if tool_calls >= settings.max_tool_calls:
            break

        query = step.get("query") or step.get("question")
        if not query:
            step["status"] = "done"
            continue

        try:
            results = await tavily_search(query)
            tool_calls += 1
            for item in results:
                url = item["url"]
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                evidence.append(
                    {
                        "url": url,
                        "title": item.get("title"),
                        "snippet": item.get("snippet"),
                        "tool": "tavily",
                        "query": query,
                    }
                )
            step["status"] = "done"
        except Exception as exc:
            logger.exception("Tavily search failed for query=%s", query)
            step["status"] = "failed"
            step["error"] = str(exc)
            tool_calls += 1

    meta["tool_calls"] = tool_calls
    meta["evidence_count"] = len(evidence)
    return {
        "plan": plan,
        "evidence": evidence,
        "meta": meta,
        "current_node": "gather_evidence",
    }


def _evidence_text(item: dict[str, Any], limit: int) -> str:
    return (item.get("content") or item.get("snippet") or "")[:limit]


async def fetch_pages(state: ResearchState) -> dict[str, Any]:
    """Read the full text of seed URLs and the top search hits (budgeted, SSRF-safe)."""
    settings = get_settings()
    brief = state["brief"]
    evidence = [dict(item) for item in state.get("evidence") or []]
    meta = dict(state.get("meta") or {})

    known = {item.get("url") for item in evidence}
    for url in brief.get("seed_urls") or []:
        if url not in known:
            evidence.insert(0, {"url": url, "title": None, "snippet": None, "tool": "seed"})
            known.add(url)

    # MAX_PAGE_FETCHES is a budget for the whole run, not per pass: a gap-fill
    # pass only gets what the first pass left. Failed pages are not retried.
    attempted = int(meta.get("page_fetch_attempts") or 0)
    remaining = max(0, settings.max_page_fetches - attempted)
    targets = [
        item for item in evidence if not item.get("content") and not item.get("fetch_error")
    ][:remaining]
    meta["page_fetch_attempts"] = attempted + len(targets)

    async def _read(item: dict[str, Any]) -> None:
        try:
            page = await fetch_url(item["url"], max_chars=settings.page_fetch_chars)
        except Exception as exc:
            logger.warning("Fetch failed for %s: %s", item["url"], exc)
            item["fetch_error"] = str(exc)[:200]
            return
        item["content"] = page["text"]
        item["fetched_at"] = datetime.now(UTC).isoformat()
        if page.get("title") and not item.get("title"):
            item["title"] = page["title"]

    await asyncio.gather(*(_read(item) for item in targets))

    meta["pages_fetched"] = sum(1 for item in evidence if item.get("content"))
    meta["evidence_count"] = len(evidence)
    return {"evidence": evidence, "meta": meta, "current_node": "fetch_pages"}


def _report_to_markdown(report: dict[str, Any]) -> str:
    sections = report.get("sections") or []
    unverified_headings = [
        s.get("heading", "Section") for s in sections if s.get("verified") is False
    ]
    summary_unverified = report.get("executive_summary_verified") is False
    unchecked = any(s.get("verified") is None for s in sections) or (
        report.get("executive_summary_verified") is None
    )
    lines = [
        f"# {report.get('title', 'Research Report')}",
        "",
        "## Executive summary",
    ]
    if unchecked and not (summary_unverified or unverified_headings):
        lines.append(
            "> Verification notice: Some claims in this report were not checked against "
            "the cited sources. Treat its figures as unverified."
        )
    elif summary_unverified or unverified_headings:
        detail = (
            f" Flagged sections: {', '.join(unverified_headings)}." if unverified_headings else ""
        )
        lines.append(
            "> Verification notice: Not all claims in this report were fully supported "
            f"by the cited sources.{detail} Review Risks / unknowns before acting on "
            "unverified figures."
        )
    lines.extend([report.get("executive_summary", ""), ""])

    for section in sections:
        lines.append(f"## {section.get('heading', 'Section')}")
        if section.get("verified") is False:
            lines.append("> Unverified: not fully supported by the cited sources.")
        elif section.get("verified") is None:
            lines.append("> Not checked against the cited sources.")
        lines.append(section.get("content", ""))
        citations = section.get("citations") or []
        if citations:
            lines.append("")
            urls = [c.get("url", "") for c in citations if c.get("url")]
            lines.append("Sources: " + ", ".join(urls))
        lines.append("")

    if report.get("key_findings"):
        flagged_findings = set(report.get("flagged_key_findings") or [])
        lines.append("## Key findings")
        for item in report["key_findings"]:
            prefix = "[Unverified] " if item in flagged_findings else ""
            lines.append(f"- {prefix}{item}")
        lines.append("")

    if report.get("risks_or_unknowns"):
        lines.append("## Risks / unknowns")
        lines.extend(f"- {item}" for item in report["risks_or_unknowns"])
        lines.append("")

    if report.get("follow_up_questions"):
        lines.append("## Follow-up questions")
        lines.extend(f"- {item}" for item in report["follow_up_questions"])
        lines.append("")

    if report.get("sources"):
        lines.append("## Sources")
        for source in report["sources"]:
            title = source.get("title") or source.get("url")
            lines.append(f"- [{title}]({source.get('url')})")

    return "\n".join(lines).strip() + "\n"


async def synthesize_report(state: ResearchState) -> dict[str, Any]:
    brief = state["brief"]
    evidence = state.get("evidence") or []
    if not evidence:
        return {
            "error": "No evidence gathered; cannot synthesize a sourced report",
            "current_node": "synthesize_report",
        }

    evidence_block = json.dumps(
        [
            {
                "url": item.get("url"),
                "title": item.get("title"),
                "text": _evidence_text(item, 2500),
            }
            for item in evidence
        ],
        ensure_ascii=True,
        indent=2,
    )

    llm = get_chat_model().with_structured_output(StructuredReport)
    structured: StructuredReport = await llm.ainvoke(
        [
            SystemMessage(
                content=(
                    "You write business research reports. Use only the provided evidence. "
                    "Every major claim should map to evidence URLs. "
                    "If evidence is weak, say so in risks_or_unknowns. "
                    "citation_urls must be copied from the evidence list — never invent URLs."
                )
            ),
            HumanMessage(
                content=(
                    f"Brief:\n{json.dumps(brief, ensure_ascii=True)}\n\nEvidence:\n{evidence_block}"
                )
            ),
        ]
    )

    allowed_urls = {item["url"] for item in evidence if item.get("url")}
    sources = [
        {
            "id": str(index),
            "url": item["url"],
            "title": item.get("title"),
        }
        for index, item in enumerate(evidence, start=1)
        if item.get("url")
    ]
    url_to_source = {source["url"]: source for source in sources}

    sections = []
    cited_urls_ordered: list[str] = []
    seen_cited: set[str] = set()
    for section in structured.sections:
        citations = []
        for url in section.citation_urls:
            if url in allowed_urls and url in url_to_source:
                citations.append(
                    {
                        "source_id": url_to_source[url]["id"],
                        "url": url,
                    }
                )
                if url not in seen_cited:
                    seen_cited.add(url)
                    cited_urls_ordered.append(url)
        sections.append(
            {
                "heading": section.heading,
                "content": section.content,
                "citations": citations,
            }
        )

    cited_sources = [
        {
            "id": url_to_source[url]["id"],
            "url": url,
            "title": url_to_source[url].get("title"),
        }
        for url in cited_urls_ordered
    ]

    report = {
        "title": structured.title,
        "executive_summary": structured.executive_summary,
        "sections": sections,
        "key_findings": structured.key_findings,
        "risks_or_unknowns": structured.risks_or_unknowns,
        "follow_up_questions": structured.follow_up_questions,
        "sources": cited_sources,
    }
    return {
        "report": report,
        "report_markdown": _report_to_markdown(report),
        "current_node": "synthesize_report",
        "error": None,
    }


def _gap_query(topic: str, section: dict[str, Any]) -> str:
    claims = [
        c
        for c in section.get("unsupported_claims") or []
        if c not in {"No supporting citation", "No verdict returned by the verifier"}
    ]
    focus = claims[0] if claims else str(section.get("heading") or "")
    return f"{topic} {focus}".strip()[:200]


def route_after_verify(state: ResearchState) -> str:
    """Go back for more evidence once if checked sections failed and budget remains."""
    settings = get_settings()
    if state.get("error"):
        return "finalize_report"
    meta = state.get("meta") or {}
    report = state.get("report") or {}
    summary = report.get("verification_summary") or {}
    if summary.get("status") != VERIFICATION_CHECKED or not summary.get("unverified_headings"):
        return "finalize_report"
    if int(meta.get("verify_retries") or 0) >= settings.max_verify_retries:
        return "finalize_report"
    if int(meta.get("tool_calls") or 0) >= settings.max_tool_calls:
        return "finalize_report"
    return "plan_gap_fill"


def route_after_gap_plan(state: ResearchState) -> str:
    """Skip another pass when there was nothing new to search for."""
    return "gather_evidence" if (state.get("meta") or {}).get("gap_queries") else "finalize_report"


async def plan_gap_fill(state: ResearchState) -> dict[str, Any]:
    """Add one targeted search per unverified section, within the remaining budget."""
    settings = get_settings()
    brief = state.get("brief") or {}
    report = state.get("report") or {}
    plan = [dict(step) for step in state.get("plan") or []]
    meta = dict(state.get("meta") or {})

    remaining = max(0, settings.max_tool_calls - int(meta.get("tool_calls") or 0))
    known = {step.get("query") for step in plan}
    new_steps = []
    for section in report.get("sections") or []:
        if section.get("verified") is not False:
            continue
        query = _gap_query(str(brief.get("topic") or ""), section)
        if not query or query in known:
            continue
        known.add(query)
        new_steps.append(
            {
                "question": f"Find a primary source for: {section.get('heading')}",
                "query": query,
                "status": "pending",
                "gap_fill": True,
            }
        )
    new_steps = new_steps[: min(settings.max_gap_queries, remaining)]

    meta["verify_retries"] = int(meta.get("verify_retries") or 0) + 1
    meta["gap_queries"] = [step["query"] for step in new_steps]
    return {"plan": plan + new_steps, "meta": meta, "current_node": "plan_gap_fill"}


VERIFICATION_CHECKED = "checked"
VERIFICATION_FAILED = "failed"
VERIFICATION_SKIPPED = "skipped"
VERIFICATION_NOTHING_TO_CHECK = "nothing_to_check"

VERIFY_SYSTEM_PROMPT = (
    "You audit research claims. For each section, decide whether its claims are supported "
    "by its provided cited source text only, and list any unsupported claims. "
    "Also audit executive_summary (set summary_supported and summary_unsupported_claims) "
    "and key_findings (list any unsupported findings verbatim in unsupported_key_findings) "
    "against cited_sources only. Be strict; ignore outside knowledge."
)


async def cite_and_verify(state: ResearchState) -> dict[str, Any]:
    """Check report sections, summary, and key findings against cited source text."""
    settings = get_settings()
    report = state.get("report")
    if state.get("error") or not report:
        return {"current_node": "cite_and_verify"}

    report = json.loads(json.dumps(report))
    meta = dict(state.get("meta") or {})
    evidence_by_url = {item["url"]: item for item in state.get("evidence") or [] if item.get("url")}
    sections = report.get("sections") or []

    section_payload = []
    all_cited_by_url: dict[str, dict[str, str]] = {}
    for index, section in enumerate(sections):
        cited = [
            {"url": c["url"], "text": _evidence_text(evidence_by_url[c["url"]], 2500)}
            for c in section.get("citations") or []
            if c.get("url") in evidence_by_url
        ]
        if not cited:
            section["verified"] = False
            section["unsupported_claims"] = ["No supporting citation"]
            continue
        for src in cited:
            all_cited_by_url.setdefault(src["url"], src)
        section_payload.append({"index": index, "claims": section.get("content"), "sources": cited})

    audit_payload = {
        "sections": section_payload,
        "executive_summary": report.get("executive_summary", ""),
        "key_findings": report.get("key_findings") or [],
        "cited_sources": list(all_cited_by_url.values()),
    }

    meta["verified"] = False
    # Every status is explicit: True (supported), False (not supported or no
    # verdict returned) or None (not checked because verification did not run).
    status = VERIFICATION_SKIPPED
    summary_supported: bool | None = None
    summary_unsupported_claims: list[str] = []
    flagged_key_findings: list[str] = []

    if not section_payload:
        status = VERIFICATION_NOTHING_TO_CHECK
    elif settings.verify_claims:
        try:
            llm = get_chat_model(cheap=True).with_structured_output(VerificationResult)
            result: VerificationResult = await llm.ainvoke(
                [
                    SystemMessage(content=VERIFY_SYSTEM_PROMPT),
                    HumanMessage(content=json.dumps(audit_payload, ensure_ascii=True)),
                ]
            )
            verdicts = {v.index: v for v in result.verdicts}
            for item in section_payload:
                section = sections[item["index"]]
                verdict = verdicts.get(item["index"])
                if verdict is None:
                    # A missing verdict is not a pass.
                    section["verified"] = False
                    section["unsupported_claims"] = ["No verdict returned by the verifier"]
                    continue
                section["verified"] = verdict.supported
                if not verdict.supported:
                    section["unsupported_claims"] = verdict.unsupported_claims
            summary_supported = result.summary_supported
            summary_unsupported_claims = list(result.summary_unsupported_claims)
            flagged_key_findings = list(result.unsupported_key_findings)
            status = VERIFICATION_CHECKED
            meta["verified"] = True
        except Exception:
            logger.exception("Claim verification failed; report left unverified")
            status = VERIFICATION_FAILED

    if status != VERIFICATION_CHECKED and section_payload:
        for item in section_payload:
            sections[item["index"]]["verified"] = None
        report.setdefault("risks_or_unknowns", []).append(
            f"Claims were not checked against sources (verification {status})."
        )

    unverified = [s for s in sections if s.get("verified") is False]
    unchecked = [s for s in sections if s.get("verified") is None]
    for section in unverified:
        claims = "; ".join(section.get("unsupported_claims") or []) or "claims not supported"
        report.setdefault("risks_or_unknowns", []).append(
            f"Unverified: {section.get('heading')} ({claims})"
        )

    if status == VERIFICATION_CHECKED and summary_supported is None:
        summary_supported = False
        summary_unsupported_claims = ["No verdict returned for the executive summary"]
    if summary_unsupported_claims:
        report.setdefault("risks_or_unknowns", []).append(
            f"Unverified executive summary claims: {'; '.join(summary_unsupported_claims)}"
        )
    if flagged_key_findings:
        report.setdefault("risks_or_unknowns", []).append(
            f"Unverified key findings: {'; '.join(flagged_key_findings)}"
        )

    report["executive_summary_verified"] = summary_supported
    report["summary_unsupported_claims"] = summary_unsupported_claims
    report["flagged_key_findings"] = flagged_key_findings
    report["verification_summary"] = {
        "status": status,
        "verified_sections": sum(1 for s in sections if s.get("verified") is True),
        "total_sections": len(sections),
        "unverified_headings": [s.get("heading", "Section") for s in unverified],
        "unchecked_sections": len(unchecked),
        "summary_verified": summary_supported,
        "flagged_key_findings_count": len(flagged_key_findings),
    }

    meta["verification_status"] = status
    meta["unverified_sections"] = len(unverified)
    return {
        "report": report,
        "report_markdown": _report_to_markdown(report),
        "meta": meta,
        "current_node": "cite_and_verify",
    }


async def finalize_report(state: ResearchState) -> dict[str, Any]:
    if state.get("error"):
        return {"current_node": "finalize_report"}
    if not state.get("report") or not state.get("report_markdown"):
        return {
            "error": "Report missing at finalize",
            "current_node": "finalize_report",
        }
    return {"current_node": "finalize_report"}
