# Sample runs

Two real reports from live runs (19 October 2026), saved as the agent wrote them: `.json` is
the report object and `.md` is the rendered report.

| Brief | Sections flagged unverified |
|-------|-----------------------------|
| [Search API vendor comparison](vendor_comparison_search_apis.md) | 2 of 3 |
| [CRM competitor snapshot](competitor_snapshot_crm.md) | 0 of 3 |

## What the search API run shows

**The citation check worked.** The Exa and Brave sections were cited to comparison pages and a
LinkedIn post, not to the vendors' pricing pages. `cite_and_verify` marked both
sections unverified and listed their claims under risks / unknowns.

**Two gaps it exposed:**

- The executive summary and key findings repeat the Exa and Brave figures with no warning. Only
  the sections are checked.
- The sources list holds every page gathered, not only the cited ones. It includes an
  unrelated article about X's API pricing.

Prices in these reports are from the pages fetched on the run date and may be out of date.
