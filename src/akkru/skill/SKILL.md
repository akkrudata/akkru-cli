---
name: akkrudata
description: Retrieves company data from regulatory filings through the AkkruData MCP server, CLI or REST API - financial statements and footnotes as filed, named line items with their segment, product and region breakdowns, computed metrics with their formulas, insider trades (Form 4), initial holdings (Form 3), 13F institutional holdings, 13D/G major holders and 8-K corporate events, with links back to the source filings. Covers SEC filers plus Korea, Japan, Europe and China A-shares. Use when the user asks about a public company's reported revenue, earnings, balance sheet, cash flow, segments, footnote disclosures, financial ratios, point-in-time backtests, insider buying or selling, fund holdings, major shareholders or company events, or mentions AkkruData.
metadata:
  version: "0.1.0"
---

# AkkruData

AkkruData turns regulatory filings into data an agent can query and cite: statements as filed, footnotes, facts with their unit, period and dimensions, computed metrics with their formulas, and ownership and event records. Facts carry a locator that opens their place in the original filing.

## Set up

1. **Account.** The user needs an AkkruData account; a free plan is available at https://www.akkrudata.ai/signup. Do not create one for them.
2. **Pick the way in.** Use the AkkruData MCP tools when they are connected; if you can run shell commands, use the CLI; otherwise call the REST API.
3. **MCP server:** `https://api.akkrudata.ai/mcp`. Sign-in is OAuth: the client opens a browser, the user signs in to AkkruData and clicks Authorize.
   - Claude Code: `claude mcp add --transport http akkrudata https://api.akkrudata.ai/mcp`, then run `/mcp` and pick `akkrudata` to sign in.
   - Clients configured with JSON: `{"mcpServers": {"akkrudata": {"url": "https://api.akkrudata.ai/mcp"}}}`
   - Chat apps: add `https://api.akkrudata.ai/mcp` as a custom connector in the app's settings.
4. **CLI:** install with `pipx install akkru` (or `uv tool install akkru`, `pip install akkru`), then run `akkru setup`; it signs in with the browser, so ask the user to click Authorize on the page it opens. Run `akkru help agent` before the first call. If the user gives you an API key, save it with `akkru auth login --with-key <key>`; do not write it into code or project files, and do not repeat it back.
5. **REST API:** base URL `https://api.akkrudata.ai/api/v1`, header `X-API-Key: <key>`. The user creates keys at https://www.akkrudata.ai/dashboard/api-keys. Read the key from an environment variable; never print it or write it into shared files. `GET /billing/balance` checks the key; it is free.
6. **Keep this skill:** `npx skills add https://www.akkrudata.ai`, `akkru setup` (Claude Code and Codex), or save this file as `akkrudata/SKILL.md` in the client's skills folder (for Claude Code, `~/.claude/skills/akkrudata/SKILL.md`).
7. **Check the connection** with `akkru_account` and `{"action": "balance"}` (CLI: `akkru account balance`). It is free and returns the credits left.

## Pick the tool

The server has eleven tools. Each takes `action` plus that action's parameters; its description lists the actions and their credits; its input schema lists every parameter with the actions that take it. Clients may prefix the names with the server name, for example `mcp__akkrudata__akkru_facts`.

In the CLI each tool is a command: drop `akkru_` and write underscores as hyphens (`akkru_insider_transactions` is `akkru insider-transactions`), then the action; the parameters are the same, in `--json`.

| The user wants | Tool and action |
|---|---|
| A company by name, ticker or registrant id | `akkru_companies` `search`; `lookup` for its identity and the filings on file |
| A whole statement or footnote | `akkru_statements` `list`, then `get` with a `statement_type` (US main statements) or a `role_label` |
| Figures by name ("revenue", "net income") | `akkru_facts` `get` with `line_items` |
| The same figures across years or companies | `akkru_facts` `get` with `filings`, one row per filing |
| A segment, product or region slice of a total | `akkru_facts` `breakdown` |
| Ratios for one filing (SEC filings) | `akkru_metrics` `get`, with `category` or `metric_names`; names come from `catalog` |
| Ratios over time | `akkru_metrics` `history` |
| Companies that meet metric conditions | `akkru_metrics` `search` |
| Insider trades (Form 4) | `akkru_insider_transactions`: `insiders` gives an `insider_cik`; `list` for filings, `stats` for totals over a window, then `get` for the counted trades; `search` across companies |
| Initial holdings (Form 3) | `akkru_initial_holdings`, with the same actions |
| A fund's 13F portfolio | `akkru_institutional_holdings` `managers` gives the CIK; `history` for its quarters, `portfolio` for one quarter |
| Who holds a stock (13F) | `akkru_institutional_holdings` `holders` |
| Who owns more than 5% of a company (13D/G) | `akkru_major_holders` `holders` |
| A filer's 13D/G filings | `akkru_major_holders` `filers` gives the CIK; `stakes` for its filings |
| 8-K events | `akkru_events` `list` or `search`, then `get`; Item codes from `types` |
| A filing's MD&A or risk sections (SEC filings) | `akkru_filings` `sections` |
| The filer's Excel workbook | `akkru_filings` `excel`, when the user asks for the file |

Plans: metrics and events need the Starter plan or higher; screening across companies (the `search` action of `akkru_metrics`, `akkru_insider_transactions`, `akkru_initial_holdings`, `akkru_institutional_holdings` and `akkru_events`) and companies outside the US need Pro or higher.

With the REST API, see the complete API reference in Markdown: https://www.akkrudata.ai/FINANCIAL_API_DOCUMENTATION.md

## Response detail

Every action takes `detail` (`--detail` in the CLI), and all three levels cost the same; a call without detail levels ignores it.

- `"minimal"` returns the values with only what defines them, such as concept, period, unit and dimensions, plus their ids.
- `"light"` leaves out the bulkiest fields, such as breakdown lists.
- `"full"` (default) returns everything: sources, calculation details, prior values and breakdown lists.

Try `"light"` or `"minimal"` on any call for shorter replies that use less context and fewer tokens.

## Rules for correct answers

- **Read `_warnings` in every response** and pass on the caveats that affect the answer: history cut by the plan, rows withheld, companies filtered out, totals that have slices.
- **Totals and slices.** A line-item name matches consolidated totals. A product, segment or region figure comes from `akkru_facts` `breakdown` or from the full statement.
- **Know what a number is before comparing it.** Every fact carries its unit and scale, its period (a quarter or year-to-date, a duration or a point in time) and its dimensions.
- **One name, several matches.** Results come ranked; read them all and choose the concept that fits. `_resolution_level` (L0 to L3) says how the name was matched.
- **Cite the source.** A fact's link is the response's `source_url_prefix` followed by the fact's `source_locator`, joined as-is. Give the filing (form, fiscal year) and the link; say so when a locator is missing.
- **Point in time.** `as_of_date` (YYYY-MM-DD) excludes filings submitted after that date. Amendments are merged into the filing they amend: metrics marked `amended` use the amended figures, and facts marked `restated: true` keep the earlier value in `prior`.
- **Insider direction** is the trade's `acquired_disposed_code` (A acquired, D disposed). Across a stock split, compare the `split_adjusted` values.
- **13F:** treat a quarter a manager did not file as missing data.
- **Tickers by market:** `AAPL` (US), `000100` (Korea), `1332` (Japan), `VIRI_F` (Europe), `600519_CN` (China A-share). Computed metrics and `statement_type` cover SEC filings; `role_label` works in every market.

## Errors and credits

- Responses report `credits_used`. Some calls are charged even when nothing matches; check what a company has on file with `akkru_companies` `lookup` first, and reuse list results within a task.
- A failed call returns `{"error": {...}}` (the CLI prints `{"ok": false, "error": {...}}`) with `source`, `code` and `message`, and often a `hint` with the next step. Calls refused with `source` `"tool"` or `"cli"` are not charged; fix the call as the hint says.
- `CREDITS_INSUFFICIENT` (402): the balance is too low; point the user to https://www.akkrudata.ai/pricing.
- `PLAN_TIER_*` (403): the plan does not include the request; `required_tier` names the plan that does. Tell the user and stop.
- `RATE_LIMIT_EXCEEDED` (429): wait a moment, then call again.

## Example: one product figure with its source

User: "What were Apple's net sales of Wearables, Home and Accessories in fiscal 2025? Show the source."

1. `akkru_facts` with `{"action": "get", "ticker": "AAPL", "fiscal_year": 2025, "line_items": ["revenue"], "detail": "minimal"}` returns the consolidated total; `_warnings` names the results that have slices.
2. `akkru_facts` with `{"action": "breakdown", "ticker": "AAPL", "fiscal_year": 2025, "fact_id": "<the total's fact_id>"}` returns the slices by axis; take the Wearables, Home and Accessories fact.
3. Answer with the value, its unit and period, and the link built from `source_url_prefix` and that fact's `source_locator`.

CLI: `akkru facts get --json '{"ticker": "AAPL", "fiscal_year": 2025, "line_items": ["revenue"], "detail": "minimal"}'`, then `akkru facts breakdown --json '{"ticker": "AAPL", "fiscal_year": 2025, "fact_id": "<the total's fact_id>"}'`.

## Example: insider selling over a window

User: "Which NVIDIA officers sold shares since January 1, 2026, and for how much?"

1. `akkru_insider_transactions` with `{"action": "stats", "ticker": "NVDA", "start_date": "2026-01-01", "relationship": ["is_officer"], "method": "ps"}` returns the totals (`value_sold`, `shares_sold`, the trade counts) and the `transaction_ids` counted.
2. `akkru_insider_transactions` with `{"action": "get", "transaction_ids": [<up to 100 ids>]}` returns those trades with the insiders' names and titles; page through `transaction_ids` with `ids_page` when there are more.
3. Answer with each officer's sales and the total, the window used, and any caveat from `_warnings`, such as rows withheld by the consistency checks.

CLI: `akkru insider-transactions stats --json '{"ticker": "NVDA", "start_date": "2026-01-01", "relationship": ["is_officer"], "method": "ps"}'`, then `akkru insider-transactions get --json '{"transaction_ids": [<up to 100 ids>]}'`.

## More

- Docs: https://www.akkrudata.ai/documents
- Overview for agents: https://www.akkrudata.ai/llms.txt
- Plans and credits: https://www.akkrudata.ai/pricing
