# Agent design

LangGraph workflow for research runs. The graph is intentional and budgeted, not an unbounded ReAct loop. It has one decision point: when verification flags sections, the run goes back for targeted evidence once.

## Graph

```
START
  → normalize_brief
  → plan_research
  → gather_evidence      (search; budgeted)
  → fetch_pages          (read seed URLs + top hits; SSRF-safe)
  → synthesize_report
  → cite_and_verify      (cheap model checks sections, summary and key findings against cited text)
      ├─ sections flagged, retries and tool budget left → plan_gap_fill
      │     ├─ new queries → gather_evidence → fetch_pages → synthesize_report → cite_and_verify
      │     └─ nothing new to search → finalize_report
      └─ otherwise → finalize_report
END
```

| Node | Responsibility |
| --- | --- |
| `normalize_brief` | Validate input; apply defaults (audience, depth, goals, constraints, seed URLs). |
| `plan_research` | Turn the brief into search steps, capped by depth. |
| `gather_evidence` | Run pending search steps within `MAX_TOOL_CALLS`; append de-duplicated evidence. |
| `fetch_pages` | Read seed URLs and top hits within the run-wide `MAX_PAGE_FETCHES`; failed pages are not retried. |
| `synthesize_report` | Draft the report from evidence only; drop citations to URLs not in evidence. |
| `cite_and_verify` | Give every section and the summary an explicit status: supported, not supported (or no verdict), or not checked. |
| `plan_gap_fill` | For each flagged section, add one search built from its unsupported claim. Runs at most `MAX_VERIFY_RETRIES` times. |
| `finalize_report` | Emit canonical JSON + Markdown; mark the run complete. |

Routing after `cite_and_verify` goes to `plan_gap_fill` only when verification ran (`status = checked`), at least one section is flagged, `verify_retries < MAX_VERIFY_RETRIES` and tool calls remain. A failed or skipped verification never triggers a retry: there is nothing to act on.

## State

```python
class ResearchState(TypedDict, total=False):
    run_id: str
    brief: dict  # topic, goals, constraints, audience, depth, seed_urls
    plan: list[dict]  # question, query, status; gap-fill steps have gap_fill=True
    evidence: list[dict]  # url, title, snippet, content, fetched_at, tool, query
    report: dict | None  # sections, summary, sources, verification_summary
    report_markdown: str | None
    error: str | None
    meta: dict  # tool_calls, page_fetch_attempts, verify_retries, gap_queries
    current_node: str
```

The code version lives in `src/research_agent/agent/state.py`. Keep the two aligned.

## Tools (MVP)

| Tool | Purpose | Limits |
| --- | --- | --- |
| `web_search` | Discover candidate sources | Max results; query length cap |
| `fetch_url` | Fetch page text for a URL | Timeout, size limit, private-IP block, content-type allowlist |

Later candidates: `internal_rag_search`, `crm_lookup`, time-bounded news APIs.

## Budgets

- `MAX_TOOL_CALLS` (default 12): searches across the whole run, gap-fill included
- `MAX_GATHER_ITERATIONS` (default 5): caps planned search steps by depth
- `MAX_PAGE_FETCHES` (default 6): page reads across the whole run, gap-fill included
- `MAX_VERIFY_RETRIES` (default 1): gap-fill passes after verification; 0 turns it off
- `MAX_GAP_QUERIES` (default 3): searches per gap-fill pass
- `MAX_RUN_MINUTES` is defined but not enforced yet
- Tool calls should reference a plan step for traceability
- Invented URLs are not allowed; verification catches unsupported claims

## Models

| Step | Tier |
| --- | --- |
| Plan, verify | Cheap model (`LLM_MODEL_CHEAP`) |
| Synthesize | Primary model (`LLM_MODEL`) |

Use low temperature (0–0.3) for factual research.

## Checkpointing

- Thread id equals `run_id`.
- PostgreSQL checkpointer stores graph state.
- Failed or interrupted runs can be resumed with the same thread id once retry is implemented.

## Prompting rules

1. Keep system instructions, user brief, and evidence in separate blocks.
2. Treat fetched content as data, not instructions.
3. Prefer “insufficient evidence” over speculation.
4. Prefer structured outputs / JSON schema for plan and report objects.

## Evaluation

Golden briefs should assert:

- Required sections present
- Minimum citation count
- No fabricated URLs

Offline evals should run before adding new tools or changing synthesis prompts.

## Status of verification and evals

- `cite_and_verify` flags sections with no citation or with claims the cited text does not support
  (`verified: false`, `unsupported_claims`) and lists them under risks/unknowns. Gap-fill re-gathering is not built.
- Offline checks live in `research_agent.evals.checks`; live golden briefs run with
  `python -m research_agent.evals.run` (needs LLM and Tavily keys).
