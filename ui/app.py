from __future__ import annotations

import html
import json
import os
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx
import streamlit as st
from dotenv import load_dotenv

load_dotenv()

st.set_page_config(
    page_title="Research Agent — AI Research Workbench",
    page_icon="🔎",
    layout="wide",
    initial_sidebar_state="expanded",
)

PIPELINE_NODES: list[tuple[str, str]] = [
    ("normalize_brief", "1. Normalize Brief"),
    ("plan_research", "2. Plan Queries"),
    ("gather_evidence", "3. Tavily Search"),
    ("fetch_pages", "4. Fetch Pages"),
    ("synthesize_report", "5. Synthesize"),
    ("cite_and_verify", "6. Cite & Verify"),
    ("plan_gap_fill", "6b. Gap-fill search (if flagged)"),
    ("finalize_report", "7. Finalize"),
]

PRESET_BRIEFS: dict[str, dict[str, Any]] = {
    "Open-source AI coding agents": {
        "topic": (
            "Compare the latest developments in open-source AI coding agents, "
            "identify important releases, and summarize positioning and tradeoffs"
        ),
        "goals": [
            "Leading open-source coding agents and recent releases",
            "Architecture and model/tooling differences",
            "Adoption, licensing, and enterprise tradeoffs",
        ],
        "constraints": ["Prefer primary project docs and release notes", "English sources"],
        "audience": "strategy",
        "depth": "quick",
    },
    "HubSpot CRM competitor snapshot": {
        "topic": "Competitor snapshot: HubSpot CRM for mid-market B2B companies",
        "goals": ["Offering and pricing signals", "Market positioning", "Recent acquisitions/news"],
        "constraints": ["Focus on mid-market B2B", "English sources"],
        "audience": "strategy",
        "depth": "standard",
    },
    "AI search API vendor comparison": {
        "topic": "Compare Tavily, Exa and Brave Search APIs for AI agents on price and free tier",
        "goals": ["Pricing tiers and per-request costs", "Free tier limits", "Best-fit use cases"],
        "constraints": ["Verify figures against official vendor pricing pages"],
        "audience": "ops",
        "depth": "quick",
    },
}

st.markdown(
    """
    <style>
      .block-container { padding-top: 1.5rem; padding-bottom: 2.5rem; max-width: 1280px; }
      .ra-header {
        background: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-radius: 14px;
        padding: 14px 20px;
        margin-bottom: 14px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 16px;
        box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
      }
      .ra-title { font-size: 1.3rem; font-weight: 700; color: #0F172A; margin: 0; }
      .ra-sub { font-size: 0.86rem; color: #475569; margin: 2px 0 0; }
      .ra-pill {
        display: inline-flex; align-items: center; gap: 6px; white-space: nowrap;
        padding: 4px 10px; border-radius: 999px; font-size: 0.78rem; font-weight: 600;
        border: 1px solid #E2E8F0; background: #F8FAFC; color: #334155;
      }
      .ra-pill-green { background: #ECFDF5; border-color: #A7F3D0; color: #047857; }
      .ra-pill-amber { background: #FFFBEB; border-color: #FCD34D; color: #B45309; }
      .ra-pill-blue { background: #EFF6FF; border-color: #BFDBFE; color: #1D4ED8; }
      .ra-pill-red { background: #FEF2F2; border-color: #FECACA; color: #B91C1C; }
      .ra-stage-grid {
        display: grid; grid-template-columns: repeat(7, minmax(0, 1fr));
        gap: 8px; margin: 12px 0 18px;
      }
      .ra-stage {
        border: 1px solid #E2E8F0; border-radius: 10px; padding: 10px 8px;
        background: #FFFFFF; text-align: center; font-size: 0.78rem; font-weight: 600;
        color: #475569;
      }
      .ra-stage-done { background: #ECFDF5; border-color: #A7F3D0; color: #065F46; }
      .ra-stage-active { background: #EFF6FF; border-color: #2563EB; color: #1D4ED8; }
      .ra-stage-err { background: #FEF2F2; border-color: #FECACA; color: #B91C1C; }
      .ra-card {
        background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 12px;
        padding: 16px 18px; margin-bottom: 12px;
        box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
      }
      .ra-card-warn { background: #FFFDF7; border-color: #FCD34D; }
      .ra-summary {
        background: linear-gradient(180deg, #F8FAFF 0%, #F1F5F9 100%);
        border: 1px solid #DBEAFE; border-left: 4px solid #2563EB;
        border-radius: 10px; padding: 15px 18px; margin-bottom: 16px;
      }
      .ra-cite {
        display: inline-block; padding: 3px 9px; margin: 3px 6px 0 0;
        border-radius: 6px; background: #F8FAFC; border: 1px solid #E2E8F0;
        color: #2563EB !important; text-decoration: none; font-size: 0.78rem; font-weight: 600;
      }
      .ra-cite:hover { background: #EFF6FF; border-color: #BFDBFE; }
      .ra-event-row {
        background: #FFFFFF; border: 1px solid #E2E8F0; border-left: 4px solid #2563EB;
        border-radius: 10px; padding: 9px 13px; margin-bottom: 7px;
      }
      .ra-event-row.ok { border-left-color: #059669; }
      .ra-event-row.warn { border-left-color: #D97706; }
      .ra-event-row.err { border-left-color: #DC2626; }
      .ra-meta { font-size: 0.76rem; color: #64748B; font-family: ui-monospace, monospace; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _default_api_key() -> str:
    raw = os.getenv("API_KEYS", "")
    for item in raw.split(","):
        if item.strip():
            return item.strip()
    return ""


def _safe_url(raw: str) -> str:
    parsed = urlparse(raw)
    if parsed.scheme in {"http", "https"}:
        return raw
    return "#"


def _domain(raw: str) -> str:
    host = urlparse(raw).hostname or raw
    return host.removeprefix("www.")


def _fmt_time(ts: str | None) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.strftime("%H:%M:%S UTC")
    except ValueError:
        return ts


def _api_headers(api_key: str) -> dict[str, str]:
    return {"X-API-Key": api_key} if api_key else {}


def _check_backend(base_url: str) -> tuple[bool, bool]:
    api_ok = False
    db_ok = False
    try:
        with httpx.Client(base_url=base_url, timeout=4.0) as client:
            api_ok = client.get("/health").status_code == 200
            db_ok = client.get("/ready").status_code == 200
    except httpx.HTTPError:
        pass
    return api_ok, db_ok


def _fetch_runs(base_url: str, api_key: str) -> list[dict[str, Any]]:
    try:
        with httpx.Client(base_url=base_url, timeout=8.0) as client:
            resp = client.get("/v1/research/runs", headers=_api_headers(api_key))
            if resp.status_code == 200:
                return resp.json().get("runs") or []
    except httpx.HTTPError:
        pass
    return []


def _fetch_run_bundle(
    base_url: str, api_key: str, run_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any] | None]:
    headers = _api_headers(api_key)
    status_data = None
    events: list[dict[str, Any]] = []
    result_data = None
    try:
        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            s_resp = client.get(f"/v1/research/runs/{run_id}", headers=headers)
            if s_resp.status_code == 200:
                status_data = s_resp.json()
            e_resp = client.get(f"/v1/research/runs/{run_id}/events", headers=headers)
            if e_resp.status_code == 200:
                events = e_resp.json().get("events") or []
            if status_data and status_data.get("status") == "completed":
                r_resp = client.get(f"/v1/research/runs/{run_id}/result", headers=headers)
                if r_resp.status_code == 200:
                    result_data = r_resp.json()
    except httpx.HTTPError:
        pass
    return status_data, events, result_data


def _render_pipeline_bar(status: str, events: list[dict[str, Any]]) -> None:
    completed_nodes = {
        e["event_type"].removeprefix("node.")
        for e in events
        if e.get("event_type", "").startswith("node.") and e.get("level") != "error"
    }
    error_nodes = {
        e["event_type"].removeprefix("node.")
        for e in events
        if e.get("event_type", "").startswith("node.") and e.get("level") == "error"
    }
    cells = []
    active_assigned = False
    for node_id, label in PIPELINE_NODES:
        if node_id in error_nodes:
            cls, prefix = "ra-stage ra-stage-err", "✗ "
        elif node_id in completed_nodes or (status == "completed" and node_id != "plan_gap_fill"):
            cls, prefix = "ra-stage ra-stage-done", "✓ "
        elif status in {"running", "queued"} and not active_assigned:
            cls, prefix = "ra-stage ra-stage-active", "● "
            active_assigned = True
        else:
            cls, prefix = "ra-stage", ""
        cells.append(f'<div class="{cls}">{prefix}{html.escape(label)}</div>')
    st.markdown(f'<div class="ra-stage-grid">{"".join(cells)}</div>', unsafe_allow_html=True)


def _render_interface_view(base_url: str, api_key: str) -> None:
    st.subheader("Submit a Research Brief")
    st.caption(
        "Define the question, scope, audience, and depth. The FastAPI backend queues a "
        "checkpointed LangGraph run using Tavily search, SSRF-safe page fetching, and "
        "source-grounded claim verification."
    )

    preset_cols = st.columns(len(PRESET_BRIEFS))
    for col, (label, preset) in zip(preset_cols, PRESET_BRIEFS.items(), strict=True):
        if col.button(f"Preset: {label}", use_container_width=True):
            st.session_state["brief_topic"] = preset["topic"]
            st.session_state["brief_goals"] = "\n".join(preset["goals"])
            st.session_state["brief_constraints"] = "\n".join(preset["constraints"])
            st.session_state["brief_audience"] = preset["audience"]
            st.session_state["brief_depth"] = preset["depth"]
            st.rerun()

    default_preset = PRESET_BRIEFS["Open-source AI coding agents"]
    st.session_state.setdefault("brief_topic", default_preset["topic"])
    st.session_state.setdefault("brief_goals", "\n".join(default_preset["goals"]))
    st.session_state.setdefault("brief_constraints", "\n".join(default_preset["constraints"]))
    st.session_state.setdefault("brief_audience", default_preset["audience"])
    st.session_state.setdefault("brief_depth", default_preset["depth"])

    with st.form("research_brief_form", clear_on_submit=False):
        topic = st.text_area(
            "Research Question / Topic",
            key="brief_topic",
            height=90,
            help="Minimum 8 characters. Sent directly to POST /v1/research/runs.",
        )
        col_left, col_right = st.columns(2)
        with col_left:
            goals_raw = st.text_area(
                "Research Scope & Goals (one per line)",
                key="brief_goals",
                height=110,
            )
            audience = st.selectbox(
                "Target Audience",
                options=["strategy", "ops", "product", "general"],
                key="brief_audience",
            )
        with col_right:
            constraints_raw = st.text_area(
                "Constraints & Source Rules (one per line)",
                key="brief_constraints",
                height=110,
            )
            depth = st.select_slider(
                "Research Depth",
                options=["quick", "standard", "deep"],
                key="brief_depth",
                help="Controls query budget: quick (2), standard (4), deep (6).",
            )
        seed_urls_raw = st.text_input(
            "Optional Seed URLs (comma-separated)",
            placeholder="https://docs.example.com/pricing, https://example.com/blog/release",
        )
        submitted = st.form_submit_button(
            "Run Research Agent",
            type="primary",
            use_container_width=True,
        )

    if not submitted:
        return

    if len(topic.strip()) < 8:
        st.error("Topic must be at least 8 characters.")
        return
    if not api_key:
        st.error("Provide an X-API-Key in the sidebar before launching a run.")
        return

    payload = {
        "topic": topic.strip(),
        "goals": [line.strip() for line in goals_raw.splitlines() if line.strip()],
        "constraints": [line.strip() for line in constraints_raw.splitlines() if line.strip()],
        "audience": audience,
        "depth": depth,
        "seed_urls": [u.strip() for u in seed_urls_raw.split(",") if u.strip()],
        "metadata": {"source": "streamlit-workbench"},
    }

    try:
        with httpx.Client(base_url=base_url, timeout=15.0) as client:
            resp = client.post("/v1/research/runs", json=payload, headers=_api_headers(api_key))
            if resp.status_code != 202:
                st.error(f"Failed to start run (HTTP {resp.status_code}): {resp.text}")
                return
            run_id = resp.json()["run_id"]
    except httpx.HTTPError as exc:
        st.error(f"Could not reach FastAPI backend at {base_url}: {exc}")
        return

    st.session_state["selected_run_id"] = run_id
    with st.status(f"Running LangGraph pipeline (`{run_id[:8]}`)…", expanded=True) as box:
        seen_ids: set[int] = set()
        for _ in range(180):
            status_data, events, _ = _fetch_run_bundle(base_url, api_key, run_id)
            for ev in events:
                if ev["id"] in seen_ids:
                    continue
                seen_ids.add(ev["id"])
                st.write(f"**{_fmt_time(ev['created_at'])}** — `{ev['event_type']}`")
            cur_status = (status_data or {}).get("status")
            if cur_status == "completed":
                box.update(label="Research completed", state="complete")
                st.success("Report ready — switch to Execution Trace or Final Report.")
                st.rerun()
            if cur_status in {"failed", "cancelled"}:
                err = (status_data or {}).get("error_message") or "Run failed"
                box.update(label=f"Run failed: {err}", state="error")
                break
            time.sleep(1.5)


def _render_trace_view(
    base_url: str,
    api_key: str,
    run_id: str | None,
    status_data: dict[str, Any] | None,
    events: list[dict[str, Any]],
) -> None:
    if not run_id or not status_data:
        st.info("Submit a research brief or select a run from the sidebar to inspect its trace.")
        return

    status = status_data.get("status", "unknown")
    st.subheader(f"Execution Trace — Run `{run_id[:8]}`")
    _render_pipeline_bar(status, events)

    gather_ev = next((e for e in events if e["event_type"] == "node.gather_evidence"), None)
    fetch_ev = next((e for e in events if e["event_type"] == "node.fetch_pages"), None)
    verify_ev = next((e for e in events if e["event_type"] == "node.cite_and_verify"), None)

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Status", status.title())
    m2.metric("Events Logged", len(events))
    m3.metric("Tavily Calls", (gather_ev or {}).get("payload", {}).get("tool_calls", 0))
    m4.metric("Pages Fetched", (fetch_ev or {}).get("payload", {}).get("pages_fetched", 0))
    vp = (verify_ev or {}).get("payload", {})
    m5.metric(
        "Sections Verified",
        f"{vp.get('verified_sections', 0)} / {vp.get('total_sections', 0)}" if vp else "—",
    )

    if status == "failed":
        if st.button("Resume from PostgreSQL Checkpoint", type="primary"):
            with httpx.Client(base_url=base_url, timeout=10.0) as client:
                r = client.post(f"/v1/research/runs/{run_id}/resume", headers=_api_headers(api_key))
            if r.status_code == 202:
                st.success("Resume queued from last checkpoint.")
                st.rerun()
            else:
                st.error(f"Resume failed: {r.text}")

    st.markdown("#### Persisted Node, Tool & Verification Timeline (`research_events`)")
    if not events:
        st.warning("No trace events recorded for this run yet.")
        return

    node_events = [e for e in events if e.get("event_type", "").startswith("node.")]
    display_events = node_events if node_events else events
    for ev in display_events:
        etype = ev.get("event_type", "")
        level = ev.get("level", "info")
        payload = ev.get("payload") or {}
        row_cls = "err" if level == "error" else "ok"
        if etype == "node.cite_and_verify" and (
            payload.get("unverified_headings")
            or payload.get("verification_status") not in (None, "checked")
            or payload.get("summary_verified") is not True
        ):
            row_cls = "warn"
        elif etype == "node.plan_gap_fill":
            row_cls = "warn"

        detail_html = _format_event_details(etype, payload)
        ev_time = html.escape(_fmt_time(ev.get("created_at")))
        st.markdown(
            f"""
            <div class="ra-event-row {row_cls}">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;">
                <strong style="color:#0F172A;">{html.escape(etype)}</strong>
                <span class="ra-meta">#{ev.get("id")} · {ev_time}</span>
              </div>
              <div style="margin-top:4px;color:#334155;font-size:0.84rem;">{detail_html}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )


def _format_event_details(event_type: str, payload: dict[str, Any]) -> str:
    if event_type == "node.normalize_brief":
        depth = html.escape(str(payload.get("depth", "")))
        audience = html.escape(str(payload.get("audience", "")))
        return (
            f"Normalized brief · depth: <strong>{depth}</strong> · "
            f"audience: <strong>{audience}</strong> · "
            f"goals: <strong>{payload.get('goals_count', 0)}</strong>"
        )
    if event_type == "node.plan_research":
        queries = payload.get("queries") or []
        items = "".join(f"<li><code>{html.escape(q)}</code></li>" for q in queries)
        return (
            f"Planned <strong>{len(queries)}</strong> search queries:"
            f"<ul style='margin:4px 0 0 18px;'>{items}</ul>"
        )
    if event_type == "node.gather_evidence":
        steps = payload.get("steps") or []
        done = sum(1 for s in steps if s.get("status") == "done")
        return (
            f"Tool: <code>tavily_search</code> · Executed <strong>{done}/{len(steps)}</strong> "
            f"queries · Gathered <strong>{payload.get('evidence_count', 0)}</strong> unique URLs"
        )
    if event_type == "node.fetch_pages":
        urls = payload.get("fetched_urls") or []
        chips = "".join(
            f'<span class="ra-pill" style="margin:3px 5px 0 0;">{html.escape(_domain(u))}</span>'
            for u in urls[:8]
        )
        return (
            f"Tool: <code>fetch_url</code> (SSRF-protected) · Fetched full text from "
            f"<strong>{payload.get('pages_fetched', 0)}</strong> pages "
            f"(failed/blocked: {payload.get('failed_count', 0)})"
            f"<div style='margin-top:4px;'>{chips}</div>"
        )
    if event_type == "node.synthesize_report":
        return (
            f"Drafted <strong>{html.escape(str(payload.get('title') or ''))}</strong> — "
            f"{payload.get('sections_count', 0)} sections, "
            f"{payload.get('cited_sources_count', 0)} cited sources, "
            f"{payload.get('key_findings_count', 0)} key findings"
        )
    if event_type == "node.plan_gap_fill":
        queries = payload.get("gap_queries") or []
        listed = html.escape("; ".join(str(q) for q in queries)) or "none"
        return (
            f"Verification flagged sections · retry <strong>{payload.get('retry', 1)}</strong> · "
            f"{len(queries)} targeted searches: {listed}"
        )
    if event_type == "node.cite_and_verify":
        unv = payload.get("unverified_headings") or []
        v_status = payload.get("verification_status")
        if v_status is not None and v_status != "checked":
            badge = (
                '<span class="ra-pill ra-pill-amber">'
                f"Not checked ({html.escape(str(v_status))})</span>"
            )
        elif unv:
            flagged = html.escape(", ".join(unv))
            badge = f'<span class="ra-pill ra-pill-amber">⚠ Flagged: {flagged}</span>'
        elif payload.get("summary_verified") is True:
            badge = '<span class="ra-pill ra-pill-green">✓ All sections verified</span>'
        else:
            badge = '<span class="ra-pill ra-pill-amber">⚠ Summary needs review</span>'
        return (
            f"Verified <strong>{payload.get('verified_sections', 0)}/"
            f"{payload.get('total_sections', 0)}</strong> sections · "
            f"Executive summary verified: <strong>{payload.get('summary_verified')}</strong> · "
            f"{badge}"
        )
    if event_type == "run.completed":
        return (
            f"Persisted final report with <strong>{payload.get('cited_sources', 0)}</strong> "
            f"cited sources (from {payload.get('total_evidence', 0)} gathered URLs) in PostgreSQL."
        )
    if payload.get("error"):
        return f"<span style='color:#B91C1C;'>Error: {html.escape(str(payload['error']))}</span>"
    return f"<code>{html.escape(json.dumps(payload, ensure_ascii=True))}</code>"


def _render_report_view(run_id: str | None, result_data: dict[str, Any] | None) -> None:
    if not run_id or not result_data:
        st.info("Select a completed run from the sidebar or submit a brief to view its report.")
        return

    report = result_data.get("report") or {}
    report_md = result_data.get("report_markdown") or ""
    sections = report.get("sections") or []
    sources = report.get("sources") or []
    verification = report.get("verification_summary") or {}

    head_left, head_right = st.columns([3, 1])
    with head_left:
        st.subheader(report.get("title") or "Research Report")
    with head_right:
        dl1, dl2 = st.columns(2)
        dl1.download_button(
            "Export .md",
            data=report_md,
            file_name=f"research-report-{run_id[:8]}.md",
            mime="text/markdown",
            use_container_width=True,
        )
        dl2.download_button(
            "Export .json",
            data=json.dumps(report, indent=2),
            file_name=f"research-report-{run_id[:8]}.json",
            mime="application/json",
            use_container_width=True,
        )

    verified_cnt = sum(1 for s in sections if s.get("verified") is True)
    unverified_cnt = sum(1 for s in sections if s.get("verified") is False)
    unchecked_cnt = sum(1 for s in sections if s.get("verified") is None)
    summary_ok = report.get("executive_summary_verified")
    summary_label = {True: "Verified", False: "Needs Review"}.get(summary_ok, "Not checked")

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Sections Verified", f"{verified_cnt} / {len(sections)}")
    k2.metric("Cited Sources", len(sources))
    k3.metric("Summary Audited", summary_label)
    k4.metric("Run ID", run_id[:8])

    if unchecked_cnt > 0 or summary_ok is None:
        st.warning(
            "Verification did not run for some claims "
            f"({verification.get('status') or 'unknown status'}). "
            "Treat figures in this report as unverified."
        )
    if unverified_cnt > 0 or summary_ok is False:
        unv_names = ", ".join(verification.get("unverified_headings") or [])
        st.warning(
            "Claim verification notice: Some claims could not be fully verified against cited "
            f"sources ({unv_names or 'see flagged items below'}). Unsupported claims are marked "
            "explicitly rather than presented as established facts."
        )
    if unchecked_cnt == 0 and unverified_cnt == 0 and summary_ok is True:
        st.success("All report sections and summary claims were verified against cited sources.")

    exec_summary = html.escape(report.get("executive_summary", ""))
    st.markdown(
        f"""
        <div class="ra-summary">
          <div style="font-size:0.75rem;font-weight:700;text-transform:uppercase;
                      letter-spacing:0.05em;color:#2563EB;margin-bottom:6px;">
            Executive Summary
          </div>
          <div style="color:#0F172A;line-height:1.6;">{exec_summary}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    for idx, sec in enumerate(sections, start=1):
        is_verified = sec.get("verified") is True
        is_flagged = sec.get("verified") is False
        badge = (
            '<span class="ra-pill ra-pill-green">✓ Verified against sources</span>'
            if is_verified
            else '<span class="ra-pill ra-pill-amber">⚠ Unverified · Needs review</span>'
            if is_flagged
            else '<span class="ra-pill">Unchecked</span>'
        )
        unsupported = sec.get("unsupported_claims") or []
        warn_html = ""
        if unsupported:
            items = "".join(f"<li>{html.escape(c)}</li>" for c in unsupported)
            warn_html = (
                '<div style="background:#FFFBEB;border:1px solid #FCD34D;border-radius:8px;'
                'padding:9px 12px;margin:10px 0;color:#92400E;font-size:0.84rem;">'
                "<strong>Unsupported claims flagged by verifier:</strong>"
                f"<ul style='margin:4px 0 0 18px;'>{items}</ul></div>"
            )
        cite_links = []
        for i, c in enumerate(sec.get("citations") or [], start=1):
            href = html.escape(_safe_url(c.get("url", "")))
            dom = html.escape(_domain(c.get("url", "")))
            cite_links.append(
                f'<a class="ra-cite" href="{href}" target="_blank" '
                f'rel="noopener noreferrer">[{i}] {dom} ↗</a>'
            )
        cites_html = "".join(cite_links)
        card_cls = "ra-card ra-card-warn" if is_flagged else "ra-card"
        heading = html.escape(sec.get("heading", "Section"))
        body = html.escape(sec.get("content", ""))
        st.markdown(
            f"""
            <div class="{card_cls}">
              <div style="display:flex;justify-content:space-between;align-items:center;
                          gap:12px;margin-bottom:8px;">
                <h4 style="margin:0;color:#0F172A;">{idx}. {heading}</h4>
                {badge}
              </div>
              <p style="margin:0 0 10px;color:#334155;line-height:1.6;">{body}</p>
              {warn_html}
              <div>{cites_html}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    flagged_findings = set(report.get("flagged_key_findings") or [])
    if report.get("key_findings"):
        st.markdown("#### Key Findings")
        for finding in report["key_findings"]:
            if finding in flagged_findings:
                st.markdown(f"- :orange[**[Unverified]**] {finding}")
            else:
                st.markdown(f"- {finding}")

    c_left, c_right = st.columns(2)
    with c_left:
        if report.get("risks_or_unknowns"):
            st.markdown("#### Risks, Unknowns & Limitations")
            for item in report["risks_or_unknowns"]:
                st.markdown(f"- {item}")
    with c_right:
        if report.get("follow_up_questions"):
            st.markdown("#### Follow-up Questions")
            for q in report["follow_up_questions"]:
                st.markdown(f"- {q}")

    st.markdown("#### Cited Sources")
    for idx, src in enumerate(sources, start=1):
        url = src.get("url", "")
        title = src.get("title") or _domain(url)
        st.markdown(f"{idx}. [{title}]({_safe_url(url)}) — `{_domain(url)}`")

    with st.expander("View Raw Markdown"):
        st.code(report_md, language="markdown")


def main() -> None:
    params = st.query_params
    with st.sidebar:
        st.markdown("### 🔎 Research Agent")
        st.caption("LangGraph · Tavily · FastAPI · PostgreSQL")

        base_url = st.text_input(
            "FastAPI Backend URL",
            value=os.getenv("RESEARCH_AGENT_API_URL", "http://localhost:8000"),
        ).rstrip("/")
        api_key = st.text_input(
            "X-API-Key",
            value=_default_api_key(),
            type="password",
        ).strip()

        api_ok, db_ok = _check_backend(base_url)
        st.markdown(
            f'<span class="ra-pill {"ra-pill-green" if api_ok else "ra-pill-red"}">'
            f"{'● API Online' if api_ok else '● API Offline'}</span> "
            f'<span class="ra-pill {"ra-pill-green" if db_ok else "ra-pill-amber"}">'
            f"{'● PostgreSQL Ready' if db_ok else '● DB Unavailable'}</span>",
            unsafe_allow_html=True,
        )
        st.divider()

        st.markdown("#### Recent Runs")
        runs = _fetch_runs(base_url, api_key) if api_ok and api_key else []
        if params.get("run_id"):
            st.session_state["selected_run_id"] = str(params["run_id"])
        elif "selected_run_id" not in st.session_state and runs:
            st.session_state["selected_run_id"] = runs[0]["run_id"]

        if not runs:
            st.caption("No saved runs yet. Submit a brief to start one.")
        else:
            for r in runs[:12]:
                rid = r["run_id"]
                is_sel = rid == st.session_state.get("selected_run_id")
                status_icon = {"completed": "✓", "running": "●"}.get(r["status"], "✗")
                label = f"{status_icon} {r['topic'][:42]}{'…' if len(r['topic']) > 42 else ''}"
                if st.button(
                    label,
                    key=f"run_{rid}",
                    type="primary" if is_sel else "secondary",
                    use_container_width=True,
                ):
                    st.session_state["selected_run_id"] = rid
                    st.rerun()

    st.markdown(
        """
        <div class="ra-header">
          <div>
            <h1 class="ra-title">Research Agent</h1>
            <p class="ra-sub">
              LangGraph multi-step research · Tavily web search · SSRF-safe page fetching ·
              Source-backed claim verification · PostgreSQL checkpoints
            </p>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    selected_run_id = st.session_state.get("selected_run_id")
    status_data, events, result_data = (
        _fetch_run_bundle(base_url, api_key, selected_run_id)
        if selected_run_id and api_ok and api_key
        else (None, [], None)
    )

    view_map = {
        "interface": "1. Research Interface",
        "trace": "2. Execution Trace",
        "report": "3. Final Report",
    }
    views = list(view_map.values())
    default_view = view_map.get(str(params.get("view", "")), views[0])
    active_view = st.segmented_control(
        "Workspace View",
        options=views,
        default=default_view,
        label_visibility="collapsed",
    )

    if active_view == views[0]:
        _render_interface_view(base_url, api_key)
    elif active_view == views[1]:
        _render_trace_view(base_url, api_key, selected_run_id, status_data, events)
    else:
        _render_report_view(selected_run_id, result_data)


if __name__ == "__main__":
    main()
