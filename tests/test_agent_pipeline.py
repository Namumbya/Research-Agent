import pytest

from research_agent.agent import nodes
from research_agent.agent.graph import build_research_graph
from research_agent.core.config import get_settings
from research_agent.evals.checks import check_report


class FakeLLM:
    """Stands in for a chat model; returns a canned object per structured-output schema."""

    def __init__(self, outputs):
        self.outputs = outputs

    def with_structured_output(self, schema):
        output = self.outputs[schema]

        class _Bound:
            async def ainvoke(self_inner, messages):
                return output

        return _Bound()


@pytest.fixture
def fake_pipeline(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("LLM_API_KEY", "test")

    async def fake_search(query, **kwargs):
        return [
            {"url": "https://a.example/pricing", "title": "A", "snippet": "snip a"},
            {"url": "https://b.example/news", "title": "B", "snippet": "snip b"},
        ]

    async def fake_fetch(url, max_chars=6000):
        return {"url": url, "title": None, "text": f"Full text of {url}: Pro plan costs $20."}

    llm = FakeLLM(
        {
            nodes.ResearchPlan: nodes.ResearchPlan(
                steps=[nodes.PlanStep(question="pricing?", query="acme pricing")]
            ),
            nodes.StructuredReport: nodes.StructuredReport(
                title="Acme",
                executive_summary="Summary",
                sections=[
                    nodes.ReportSection(
                        heading="Pricing",
                        content="Pro plan costs $20.",
                        citation_urls=["https://a.example/pricing", "https://invented.example/x"],
                    ),
                    nodes.ReportSection(
                        heading="Positioning",
                        content="Premium.",
                        citation_urls=[],
                    ),
                ],
            ),
            nodes.VerificationResult: nodes.VerificationResult(
                verdicts=[nodes.SectionVerdict(index=0, supported=True)]
            ),
        }
    )
    monkeypatch.setattr(nodes, "tavily_search", fake_search)
    monkeypatch.setattr(nodes, "fetch_url", fake_fetch)
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: llm)
    yield
    get_settings.cache_clear()


async def _run(brief):
    graph = build_research_graph()
    return await graph.ainvoke(
        {"run_id": "r1", "brief": brief, "plan": [], "evidence": [], "meta": {}}
    )


async def test_pipeline_fetches_pages_and_verifies(fake_pipeline):
    state = await _run({"topic": "Acme competitor snapshot", "depth": "quick"})

    assert state["error"] is None
    assert state["meta"]["pages_fetched"] == 2
    assert all(item.get("content") for item in state["evidence"])

    sections = {s["heading"]: s for s in state["report"]["sections"]}
    # invented URL stripped, real one kept
    assert [c["url"] for c in sections["Pricing"]["citations"]] == ["https://a.example/pricing"]
    assert sections["Pricing"]["verified"] is True
    # sources list holds only cited URLs (uncited b.example/news excluded)
    assert [s["url"] for s in state["report"]["sources"]] == ["https://a.example/pricing"]
    # no citation -> flagged; summary gets verification notice in markdown
    assert sections["Positioning"]["verified"] is False
    assert state["report"]["executive_summary_verified"] is False
    assert "Verification notice:" in state["report_markdown"]
    assert any("Positioning" in r for r in state["report"]["risks_or_unknowns"])
    assert "Unverified" in state["report_markdown"]


async def test_summary_and_key_findings_verification_flagged(fake_pipeline, monkeypatch):
    llm = FakeLLM(
        {
            nodes.ResearchPlan: nodes.ResearchPlan(
                steps=[nodes.PlanStep(question="pricing?", query="acme pricing")]
            ),
            nodes.StructuredReport: nodes.StructuredReport(
                title="Acme",
                executive_summary="Acme costs $5/mo and has 10k free calls.",
                sections=[
                    nodes.ReportSection(
                        heading="Pricing",
                        content="Pro plan costs $20.",
                        citation_urls=["https://a.example/pricing"],
                    ),
                ],
                key_findings=[
                    "Pro plan costs $20.",
                    "Free tier includes 10k free calls.",
                ],
            ),
            nodes.VerificationResult: nodes.VerificationResult(
                verdicts=[nodes.SectionVerdict(index=0, supported=True)],
                summary_supported=False,
                summary_unsupported_claims=["Acme has 10k free calls."],
                unsupported_key_findings=["Free tier includes 10k free calls."],
            ),
        }
    )
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: llm)
    state = await _run({"topic": "Acme competitor snapshot", "depth": "quick"})

    report = state["report"]
    assert report["executive_summary_verified"] is False
    assert "Acme has 10k free calls." in report["summary_unsupported_claims"]
    assert "Free tier includes 10k free calls." in report["flagged_key_findings"]
    assert "Verification notice:" in state["report_markdown"]
    assert "- [Unverified] Free tier includes 10k free calls." in state["report_markdown"]
    assert any("executive summary" in r.lower() for r in report["risks_or_unknowns"])
    assert any("key findings" in r.lower() for r in report["risks_or_unknowns"])


def _single_section_llm(verification):
    return FakeLLM(
        {
            nodes.ResearchPlan: nodes.ResearchPlan(
                steps=[nodes.PlanStep(question="pricing?", query="acme pricing")]
            ),
            nodes.StructuredReport: nodes.StructuredReport(
                title="Acme",
                executive_summary="Pro plan costs $20.",
                sections=[
                    nodes.ReportSection(
                        heading="Pricing",
                        content="Pro plan costs $20.",
                        citation_urls=["https://a.example/pricing"],
                    ),
                ],
            ),
            nodes.VerificationResult: verification,
        }
    )


async def test_missing_verdicts_are_not_a_pass(fake_pipeline, monkeypatch):
    llm = _single_section_llm(nodes.VerificationResult())
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: llm)
    state = await _run({"topic": "Acme competitor snapshot", "depth": "quick"})

    report = state["report"]
    assert report["sections"][0]["verified"] is False
    assert report["sections"][0]["unsupported_claims"] == ["No verdict returned by the verifier"]
    assert report["executive_summary_verified"] is False
    assert report["verification_summary"]["status"] == "checked"
    assert "Verification notice:" in state["report_markdown"]


async def test_failed_verification_marks_claims_not_checked(fake_pipeline, monkeypatch):
    class FailingLLM:
        def with_structured_output(self, schema):
            outer = self

            class _Bound:
                async def ainvoke(self, _messages):
                    if schema is nodes.VerificationResult:
                        raise RuntimeError("verifier unavailable")
                    return outer.ok[schema]

            return _Bound()

    failing = FailingLLM()
    failing.ok = _single_section_llm(nodes.VerificationResult()).outputs
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: failing)
    state = await _run({"topic": "Acme competitor snapshot", "depth": "quick"})

    report = state["report"]
    assert report["sections"][0]["verified"] is None
    assert report["executive_summary_verified"] is None
    assert report["verification_summary"]["status"] == "failed"
    assert report["verification_summary"]["unchecked_sections"] == 1
    assert "not checked" in state["report_markdown"]
    assert any("not checked" in r for r in report["risks_or_unknowns"])
    failures = check_report(report, {"https://a.example/pricing"}, {})
    assert "1 of 1 sections not checked" in failures
    assert "executive_summary not checked" in failures


async def test_disabled_verification_marks_claims_not_checked(fake_pipeline, monkeypatch):
    monkeypatch.setenv("VERIFY_CLAIMS", "false")
    get_settings.cache_clear()
    llm = _single_section_llm(nodes.VerificationResult())
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: llm)
    state = await _run({"topic": "Acme competitor snapshot", "depth": "quick"})

    report = state["report"]
    assert report["sections"][0]["verified"] is None
    assert report["executive_summary_verified"] is None
    assert report["verification_summary"]["status"] == "skipped"


async def test_seed_urls_are_fetched(fake_pipeline):
    state = await _run(
        {
            "topic": "Acme competitor snapshot",
            "depth": "quick",
            "seed_urls": ["https://seed.example/"],
        }
    )
    assert "https://seed.example/" in {e["url"] for e in state["evidence"]}


async def test_fetch_failure_does_not_fail_run(fake_pipeline, monkeypatch):
    async def boom(url, max_chars=6000):
        raise RuntimeError("blocked")

    monkeypatch.setattr(nodes, "fetch_url", boom)
    state = await _run({"topic": "Acme competitor snapshot", "depth": "quick"})
    assert state["error"] is None
    assert state["meta"]["pages_fetched"] == 0
    assert state["report"] is not None


def test_check_report_flags_problems():
    report = {
        "executive_summary": "x",
        "sections": [
            {
                "heading": "Pricing",
                "citations": [{"url": "https://ghost.example"}],
                "verified": False,
            }
        ],
        "sources": [{"url": "https://real.example/uncited"}],
    }
    failures = check_report(
        report,
        {"https://real.example", "https://real.example/uncited"},
        {"required_headings": ["pricing", "news"], "min_citations": 2, "max_unverified_ratio": 0.5},
    )
    joined = " ".join(failures)
    assert "news" in joined
    assert "expected >= 2" in joined
    assert "ghost.example" in joined
    assert "uncited" in joined
    assert "unverified" in joined


def test_summarize_node_update_captures_trace_fields():
    from research_agent.services.research import _summarize_node_update

    plan_payload = _summarize_node_update(
        "plan_research",
        {"plan": [{"question": "pricing?", "query": "tavily pricing"}]},
    )
    assert plan_payload["steps_count"] == 1
    assert plan_payload["queries"] == ["tavily pricing"]

    verify_payload = _summarize_node_update(
        "cite_and_verify",
        {
            "report": {
                "verification_summary": {
                    "status": "checked",
                    "unchecked_sections": 0,
                    "verified_sections": 2,
                    "total_sections": 3,
                    "unverified_headings": ["Exa API"],
                    "summary_verified": False,
                    "flagged_key_findings_count": 1,
                }
            }
        },
    )
    assert verify_payload["verified_sections"] == 2
    assert verify_payload["unverified_headings"] == ["Exa API"]
    assert verify_payload["summary_verified"] is False
    assert verify_payload["verification_status"] == "checked"
    assert verify_payload["unchecked_sections"] == 0

    failed_payload = _summarize_node_update(
        "cite_and_verify",
        {"report": {"verification_summary": {"status": "failed", "unchecked_sections": 3}}},
    )
    assert failed_payload["verification_status"] == "failed"
    assert failed_payload["unchecked_sections"] == 3

    gap_payload = _summarize_node_update(
        "plan_gap_fill",
        {"meta": {"verify_retries": 1, "gap_queries": ["acme pricing"], "tool_calls": 3}},
    )
    assert gap_payload["retry"] == 1
    assert gap_payload["gap_queries"] == ["acme pricing"]


class SequenceLLM:
    """Like FakeLLM, but each schema returns the next item of its list on every call."""

    def __init__(self, outputs):
        self.outputs = {k: list(v) if isinstance(v, list) else [v] for k, v in outputs.items()}
        self.calls = {k: 0 for k in outputs}

    def with_structured_output(self, schema):
        outer = self

        class _Bound:
            async def ainvoke(self_inner, messages):
                items = outer.outputs[schema]
                index = min(outer.calls[schema], len(items) - 1)
                outer.calls[schema] += 1
                return items[index]

        return _Bound()


def _flagged_then_supported():
    flagged = nodes.VerificationResult(
        verdicts=[
            nodes.SectionVerdict(
                index=0, supported=False, unsupported_claims=["Pro plan costs $20"]
            )
        ],
        summary_supported=False,
    )
    supported = nodes.VerificationResult(
        verdicts=[nodes.SectionVerdict(index=0, supported=True)], summary_supported=True
    )
    return SequenceLLM(
        {
            nodes.ResearchPlan: nodes.ResearchPlan(
                steps=[nodes.PlanStep(question="pricing?", query="acme pricing")]
            ),
            nodes.StructuredReport: nodes.StructuredReport(
                title="Acme",
                executive_summary="Pro plan costs $20.",
                sections=[
                    nodes.ReportSection(
                        heading="Pricing",
                        content="Pro plan costs $20.",
                        citation_urls=["https://a.example/pricing"],
                    )
                ],
            ),
            nodes.VerificationResult: [flagged, supported],
        }
    )


async def test_flagged_sections_trigger_one_gap_fill_pass(fake_pipeline, monkeypatch):
    queries = []

    async def search(query, **kwargs):
        queries.append(query)
        if len(queries) == 1:
            return [{"url": "https://a.example/pricing", "title": "A", "snippet": "a"}]
        return [{"url": "https://vendor.example/pricing", "title": "V", "snippet": "v"}]

    llm = _flagged_then_supported()
    monkeypatch.setattr(nodes, "tavily_search", search)
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: llm)
    state = await _run({"topic": "Acme", "depth": "quick"})

    assert queries == ["acme pricing", "Acme Pro plan costs $20"]
    assert state["meta"]["verify_retries"] == 1
    assert llm.calls[nodes.VerificationResult] == 2
    assert "https://vendor.example/pricing" in {e["url"] for e in state["evidence"]}
    assert state["report"]["sections"][0]["verified"] is True
    assert any(step.get("gap_fill") for step in state["plan"])


async def test_gap_fill_runs_at_most_once(fake_pipeline, monkeypatch):
    always_flagged = _flagged_then_supported()
    always_flagged.outputs[nodes.VerificationResult] = always_flagged.outputs[
        nodes.VerificationResult
    ][:1]
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: always_flagged)
    state = await _run({"topic": "Acme", "depth": "quick"})

    assert state["meta"]["verify_retries"] == 1
    assert always_flagged.calls[nodes.VerificationResult] == 2
    assert state["report"]["sections"][0]["verified"] is False


async def test_gap_fill_can_be_turned_off(fake_pipeline, monkeypatch):
    monkeypatch.setenv("MAX_VERIFY_RETRIES", "0")
    get_settings.cache_clear()
    llm = _flagged_then_supported()
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: llm)
    state = await _run({"topic": "Acme", "depth": "quick"})

    assert "verify_retries" not in state["meta"]
    assert llm.calls[nodes.VerificationResult] == 1


async def test_page_fetch_budget_covers_the_whole_run(fake_pipeline, monkeypatch):
    monkeypatch.setenv("MAX_PAGE_FETCHES", "2")
    get_settings.cache_clear()
    fetched = []

    calls = []

    async def search(query, **kwargs):
        calls.append(query)
        first = ["https://a.example/pricing"] if len(calls) == 1 else []
        urls = first + [f"https://s{len(calls)}-{i}.example/" for i in range(3)]
        return [{"url": u, "title": "x", "snippet": "y"} for u in urls]

    async def fetch(url, max_chars=6000):
        fetched.append(url)
        return {"url": url, "title": None, "text": "Pro plan costs $20."}

    llm = _flagged_then_supported()
    monkeypatch.setattr(nodes, "tavily_search", search)
    monkeypatch.setattr(nodes, "fetch_url", fetch)
    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: llm)
    state = await _run({"topic": "Acme", "depth": "quick"})

    assert state["meta"]["verify_retries"] == 1
    assert len(fetched) == 2
    assert state["meta"]["page_fetch_attempts"] == 2


async def test_failed_verification_does_not_retry(fake_pipeline, monkeypatch):
    llm = _flagged_then_supported()

    class Failing:
        def with_structured_output(self, schema):
            if schema is nodes.VerificationResult:

                class _Bound:
                    async def ainvoke(self_inner, messages):
                        raise RuntimeError("down")

                return _Bound()
            return llm.with_structured_output(schema)

    monkeypatch.setattr(nodes, "get_chat_model", lambda cheap=False: Failing())
    state = await _run({"topic": "Acme", "depth": "quick"})

    assert "verify_retries" not in state["meta"]
    assert state["report"]["verification_summary"]["status"] == "failed"
