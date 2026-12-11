# Avora Browser Agent: plan and agent architecture

Status: proposed, 10 Dec 2026. Not built. Needs review before any code.

## Goal

Every employee gets an agent that does their repetitive web work in their own Chrome, started from Avora.
They start it from a task ("Run with agent") or from a chat panel.
The agent works in the employee's browser with their existing logins, asks before anything irreversible, and reports back on the Avora task with evidence.
Flows that work once are saved as **routines**, so the whole team can run them.

## Why it matters

- A large share of the day goes on clicking through portals that have no API: courier dashboards (iThink, Delhivery, Shadowfax), label downloads, AWB re-booking, report pulls from ad and analytics dashboards, data entry, QA on staging sites.
- These flows repeat with the same steps, which is where browser agents are reliable.
- Avora already knows the task, the person and the deadline. Today it records the work; with the agent it can do the work and attach proof.
- Routines turn one person's know-how into something anyone can run, which also shortens onboarding.

## How it helps

| Who | What changes |
|---|---|
| Employees | Repetitive portal work (labels, AWBs, reports, data entry) runs from one button or one chat message while they do other work. They approve the risky steps and get a report with proof. |
| Managers | Tasks close with evidence attached. They see which routines save hours and which fail, instead of guessing where time goes. |
| New joiners | Run "Ship today's orders" on day one instead of learning five courier portals; the agent already knows the team's conventions from team memory. |
| Team leads | One person's working flow becomes a routine anyone can run; know-how stops living in one head. |
| The company | Measured hours saved per team and cost per run, so automation spending follows evidence. Avora moves from recording work to doing it. |

## Decisions (and why)

| Decision | Choice | Why |
|---|---|---|
| Where the agent loop runs | Our own loop in a new Avora service, on the Anthropic Messages API | Approvals, logging and run state must live in Avora's database. Anthropic's docs recommend a self-written loop when you need human approval and custom logging. Managed Agents would keep run history (employee browser content) with the vendor and is beta. The Claude Agent SDK (Claude Code's harness) is compared against our own loop in the phase 0 spike. |
| Model access | Direct Anthropic SDK for the agent; OpenRouter stays for EOD | The loop needs tool use, prompt caching, context editing and compaction, which the native API supports directly. **Conflict to resolve:** `llm_service.py` routes everything through OpenRouter today. This adds one provider and one dependency (`anthropic`), only in the agent service. |
| Default model | `claude-opus-5-5`, effort `medium`, tuned per routine | Best reliability for multi-step browser work; effort is the cost lever, measured per routine before lowering it. |
| Extension | A **separate** "Avora Agent" extension, not the meetings extension | Browser control needs `debugger` and broad host access. Adding that to the meetings extension would put a scary permission prompt and a large blast radius on everyone who only books founder meetings. A separate extension can be force-installed only for the pilot group. |
| Base code | Written for Avora; `open-claude-in-chrome` (MIT) used only as a reference for tool design | The fork is unofficial and removes the domain blocklist on purpose; it must not ship to employee machines. |
| Name | **Routines** | `Playbook` already means "checklist template that stamps out tasks" in Avora (`models/playbook.py`). |
| APIs before browser | Use an API when one exists (Shopify, Slack, Gmail, Sheets), behind Avora's own `IntegrationProvider` | Faster, cheaper and more reliable. The browser is for portals with no API. Pilot integrations built directly; Composio considered once the list passes about five (see Integrations). |
| Cost principle | Optimise cost per successful run; saved routines replay without the model | The cheapest model call is the one not made (see Cost control). |

## Agent capability map

The eight capabilities a production agent needs, and where each lives in this plan.

| Capability | How Avora provides it | Section |
|---|---|---|
| Persistent memory | Org, team, personal and routine memory files; owner-approved agent proposals; run history | Context engine (Layer 2) |
| Context management | Four context layers, on-demand tools, skills-style routines, caching, scratchpad, sub-runs, compaction | Context engine |
| Planning and execution | `update_plan` checklist, routines as known plans, saved-routine replay | The agent loop, Tools |
| Tool orchestration | Browser tools, Avora tools, API integrations, all through one policy engine | Tools, Integrations |
| State management | `agent_runs` with saved messages and explicit states; pause, resume, `needs_review` for ambiguous outcomes | The agent loop, Data model |
| Observability | Step trail with screenshots, usage per call, traces, metrics and alerts | Observability |
| Human in the loop | Approvals bound to exact actions, `ask_employee`, Stop button, kill switches | Policy engine and approvals |
| Modularity | Routines, `IntegrationProvider`, one loop for every routine and chat; the harness is swappable after the spike | Decisions, Integrations |

## What exists today (verified in code)

| Piece | Where | Reused for |
|---|---|---|
| MV3 extension, Workspace force-install, sign-in bridge from the Avora web origin | `ext/` (`manifest.ts`, `content/page-token.js`, `ROLLOUT.md`) | Same build, sign-in and rollout path for the agent extension |
| Tasks, comments, collaborators, statuses (`todo`, `in_progress`, `blocked`, `done`) | `models/task.py`, `task_comment.py`, `services` | The task a run belongs to; the agent's report and status changes |
| Task tools already exposed to agents (whoami, get_task, update_task, complete_task, add_comment) | `app/mcp/server.py` | The same service calls become the agent's Avora tools |
| Append-only, hash-chained audit log | `models/audit.py` | Every run start, approval, irreversible action and kill-switch use |
| Idempotency keys | `models/idempotency_key.py` | Run creation and approval decisions |
| Device enrolment and HMAC-signed requests | `agent/` (Go activity agent), `routes/devices.py` | Pattern for the extension's per-device credential |
| Separate worker processes with their own least-privilege DB role | `be/worker/` | The agent service runs the same way |
| LLM spend card for admins | `routes/llm_credit.py` | Extended with agent spend per employee and routine |
| Employee profile, reporting tree, holidays, approved leave, projects | `models/employee.py` (`job_title`, `department`, `manager_id`, `buddy_id`, `timezone`), `reporting_tree_ids`, `holidays`, `leaves`, `work_entities` | The context engine's Layer 1 (who the employee is) |
| Schema-per-workspace tenancy, migrations via `scripts.tenancy migrate` | `be/` | New tables go into every workspace schema |
| S3 for screenshots | `be/worker/README.md` | Step screenshots, private prefix, short retention |

## Architecture

```
 Avora web (Next.js)                       Employee's Chrome
 - Chat panel                              - Avora Agent extension (MV3)
 - "Run with agent" on a task                - own tab group, "agent active" bar, Stop
 - Approvals inbox, run detail               - executes browser tools, enforces allowlist
        |  HTTPS (user session)                     |  WebSocket (device token, signed)
        v                                           v
 Avora API (FastAPI)  ---- Postgres ----  Agent service (new, like be/worker)
 - routines, runs, approvals CRUD          - Browser gateway: holds extension sockets
 - authz, tenancy, audit                   - Run loop: Claude <-> policy <-> tools
        \__________________________________/
                 agent_* tables, audit_log, S3 screenshots
```

- **API** owns everything a person does: creating runs, approving, cancelling, editing routines. It never talks to Claude.
- **Agent service** owns execution: the loop, the policy checks, and the WebSocket connections to extensions. It starts as one process so a run and its employee's socket meet in memory; when it needs to scale, runs are routed to the instance holding the employee's socket (sticky by employee), with Redis pub/sub between instances.
- **Extension** is a thin executor. It holds no model key and makes no decisions beyond refusing what the policy forbids (see Safety).
- **Integrations** (Shopify, Sheets, Slack, later more) are called from the agent service through `IntegrationProvider`, using the employee's own connection.
- Hand-off between API and agent service is the `agent_runs` table (status `queued`), the same polling pattern as the OCR worker, with `SELECT ... FOR UPDATE SKIP LOCKED` so one run is claimed once.

## The agent loop

One run = one task attempt, for one employee, in one browser.

```
claim run (queued -> running)
if the routine has a saved script: replay it in the extension (no model calls)
  all steps pass -> done; a step fails -> continue below from that step
load: system prompt (fixed) + routine (if any) + task + allowlist + saved messages
loop:
  check stop conditions: kill switch, cancel, steps, time, budget, browser connected
  call Claude (streaming) with tools and saved messages
  if no tool calls: finish (report) -> done
  for each tool call:
    validate input against schema
    policy = classify(tool, input, page state)        # deterministic, no LLM
    if policy == deny:      return error result to Claude ("not allowed: ...")
    if policy == approve:   save pending approval, run -> waiting_approval, notify; stop here
    if policy == auto:      send to extension, await result (timeout), save step
  append all tool results in one message, save messages, continue
```

- **Stop conditions** are checked before every model call: org kill switch, per-employee switch, cancel from the employee, `max_steps` (default 60), wall clock (default 20 min), run budget (tokens and USD), and browser disconnected (run waits up to 5 min, then pauses).
- **Resuming** reloads the saved messages and continues the same loop, after an approval, an employee answer, or the browser reconnecting. Nothing is held in memory between pauses.
- **Ambiguous outcomes.** If the service dies after sending an irreversible action but before saving its result, the run becomes `needs_review`. It is never retried blindly; the employee checks the site and confirms.
- **Parallel tool calls** are allowed for read tools only; write tools run one at a time, in order.

## Tools

A small, fixed set. The model cannot add tools, and the policy engine decides each call.

| Group | Tools | Notes |
|---|---|---|
| Read the page | `read_page` (accessibility tree with element refs), `find`, `get_text`, `screenshot` | `read_page` first: cheaper and steadier than screenshots. Screenshots are downscaled. |
| Act on the page | `click(ref)`, `type(ref, text)`, `fill_form(fields)`, `select(ref, option)`, `scroll`, `wait`, `press_key` | Refs come from the last `read_page`, so the model clicks elements, not guessed coordinates. |
| Navigate | `navigate(url)`, `open_tab`, `close_tab`, `back` | Only to the run's allowlist; enforced in the extension and checked server-side. |
| Files | `download(ref)` | Only when the routine allows it; files go to Downloads, and the agent cannot read local files. No upload tool in phase 1. |
| Avora | `get_task`, `search_tasks`, `get_employee`, `get_team`, `add_task_comment`, `set_task_status`, `complete_task(evidence)` | Same service calls as `app/mcp/server.py`, with the employee's own scope. See Context engine, Layer 4. |
| Integrations | `get_shopify_order`, `append_sheet_row`, `send_slack_message`, ... (only those the routine declares) | Avora tools backed by `IntegrationProvider`, with the employee's own connection. |
| Routines and memory | `list_routines`, `load_routine`, `get_run_history`, `propose_memory(text)` | Routines load on demand like skills; memory edits are proposals. |
| Control | `update_plan(steps)`, `scratchpad_write(key, value)`, `start_subrun(goal, domains)`, `ask_employee(question)`, `request_approval(summary)`, `finish(report, evidence)` | `ask_employee` pauses the run (`waiting_input`). |

Deliberately absent: running JavaScript in the page, reading cookies or storage, reading local files, typing into password fields, anything on payment pages.

## Context engine: how the agent knows the employee and the work

The agent should start every run already knowing who it works for, what they do, who they work with and what is on their plate, the way Claude Code starts a session already knowing the project.
It borrows Claude Code's context patterns: layered memory files, a plan the user can see, loading skills and data only when needed, sub-agents with their own context, and compaction.
It does not dump the whole database into the prompt.

### The rule that governs all of it

**The agent acts as the employee and never sees more than the employee could.**
Every Avora read goes through the same services and the same `CurrentUser` scope as the employee's own session, so the reporting-tree rules (`CLAUDE.md` 5.3) apply unchanged.
On top of that, a fixed allowlist decides which fields the context builder may use at all (below).

### Layer 1: who the employee is (always loaded)

Built server-side at run start from Avora records, about 1,500 tokens.

| Included | Source |
|---|---|
| Name, designation (`job_title`), department, location, timezone, role | `employees` |
| Manager, buddy, direct reports (names and designations only) | `manager_id`, `buddy_id`, reporting tree |
| Tenure (from `hire_date`) and probation status as "in probation: yes/no" | `employees` |
| Working calendar: today's holidays, the employee's own approved leave dates (dates only) | `holidays`, `leaves` |
| Org flags that change what they do: `payroll_manager`, `founders_office`, `assigns_org_wide` | `employees` |
| Teams and projects they belong to | `work_entities`, task projects |

**Never included, even if the employee could open it:** compensation, payroll, payslips, reimbursements, documents, assessments, probation decisions, leave reasons, date of birth, gender, biometric id, and all monitoring data (activity, browsing, screenshots, OCR).
Monitoring data can be attached to one run only if the employee explicitly picks it (for example "use my browsing from yesterday to fill my timesheet").

### Layer 2: memory files (always loaded, like CLAUDE.md)

Short, human-written notes in layers, loaded most-general first, so the agent knows how this company and this team work.

| File | Written by | Example content |
|---|---|---|
| Org memory | Admins | Company name and brands, which tools are used for what, house rules ("never email customers from personal Gmail") |
| Team memory | Team lead | "Shipping: Mumbai pickup is Alt Opti, labels go to the #ops channel, iThink for COD" |
| Personal memory | The employee | "Send labels as one ZIP", "I handle Elvora, not 3DPrints" |
| Routine notes | Routine owner | Site quirks for one routine, loaded only with that routine |

- Each file has a size cap (org 2k, team 2k, personal 1k tokens) so memory stays sharp and cheap.
- The agent can **propose** a memory edit at the end of a run ("remember that Delhivery needs pickup set before AWB"). The file's owner accepts or rejects it. Nothing the agent reads on a web page can write to memory directly, which blocks injected instructions from persisting.

### Layer 3: the current work (loaded per run)

- The task being run: title, description, expected output, due date, priority, comments, attachments, parent and dependent tasks.
- A compact list of the employee's open tasks (title, due, priority, status), so the agent can say "this blocks your 3 pm task".
- The routine, if one is chosen, with its allowed domains and confirm steps.
- For chat runs, a summary of the earlier conversation in the same thread.

### Layer 4: everything else, fetched only when needed

Like Claude Code reading a file only when it needs it, the agent pulls more context through tools instead of having it preloaded:

| Tool | Returns |
|---|---|
| `search_tasks(query, status, assignee)` | Matching tasks the employee can see |
| `get_employee(name)` | Designation, team, manager of a colleague (Layer 1 fields only) |
| `get_team(name)` | Members and their designations |
| `list_routines(query)` | Routine names and one-line descriptions |
| `load_routine(id)` | The full routine (steps, domains, notes) |
| `get_run_history(routine or task)` | Short summaries of earlier runs and how they ended |

**Routines work like Claude Code skills:** only their names and descriptions sit in context, and the full steps load when the agent picks one.
If the tool list grows large, tools are deferred and found through tool search, so the model sees only what it needs.

### Planning the user can see

The agent keeps a short checklist (`update_plan`), shown live in Avora and in the extension bar, like Claude Code's todo list.
The employee sees what it is about to do, can stop it early, and the plan becomes part of the run record.

### Sub-agents for wide work

When a job means reading many pages ("check the status of these 40 AWBs"), the main run starts **sub-runs**.
Each sub-run has its own short context and a narrower allowlist, does its slice, and returns only a summary.
The main run's context stays small and its reasoning stays clear.
Sub-runs can use a cheaper model and count against the same budget.

### Keeping long runs inside the context window

| Mechanism | What it does | Claude Code equivalent |
|---|---|---|
| Fixed prefix with prompt caching | Tools, system prompt and memory files are identical across turns and cached | Cached system prompt and CLAUDE.md |
| Clear old page states (for room only) | When a long run nears the window, old `read_page` and screenshot results are cleared in one large batch with the API's context editing; rare, because each clear costs a fresh cache write | Old tool results cleared |
| Scratchpad | The agent writes key facts it must not lose (collected AWBs, totals, decisions) to a run scratchpad that survives clearing and compaction | Todo list and memory |
| Compaction | Near the threshold, earlier turns are summarised server-side and the run continues | Auto-compact |
| Mid-run system notes | State changes are injected as system messages: "approval granted", "employee edited the task", "4 minutes of budget left" | System reminders |
| Excerpts, not dumps | `read_page` returns the accessibility tree around the target, not the full page; long text is truncated with a pointer to fetch more | Reading file excerpts |

### Context budget per run (starting point, tuned in the spike)

| Part | Tokens |
|---|---|
| Tools and system prompt | 4,000 |
| Memory files (org, team, personal) | up to 5,000 |
| Layer 1 profile | 1,500 |
| Layer 3 task, open tasks, routine | up to 4,000 |
| Working conversation | the rest, compacted at 150,000 |

## Recommendations

The agent should not only wait to be asked.
Avora already has the data to suggest useful next steps, and suggestions are where the time savings start.

| Recommendation | Signal | Where it shows |
|---|---|---|
| "Run with agent" on a task | Task title and project match a published routine | Task page, morning card |
| "Turn this into a routine" | The same task title recurs by hand (the same measurement that justified Playbooks: 74 hand-typed onboarding tasks) or the same chat request repeats | Routine owner and team lead |
| Morning card | Today's open tasks, which ones a routine can do, what is due or blocked | Avora home, once a day |
| Next step on a blocked or overdue task | `blocked_reason`, due date, dependencies | Task page, chat |
| Routine health | Success rate drops or cost per run rises | Routine owner |

- **How they are made:** deterministic rules produce candidates from tasks, routines and run history; the model only ranks them and writes the one-line reason. Permissions and budgets are never decided by the model (`CLAUDE.md` AI boundaries).
- **What they never use:** monitoring data, unless the org enables it and the employee opts in.
- **Measured:** accept rate per recommendation type; types nobody accepts are switched off.

### Option to compare in the spike: the Claude Agent SDK

The Claude Agent SDK is Claude Code's own harness as a library, with compaction, sub-agents, skills, hooks (for approvals) and session resume built in.
Using it would give "exactly like Claude Code" behaviour with less code.
The trade-offs: it is built around file and shell tools (we would switch them all off and add our own), it runs as a separate process per session, and it is less proven for many concurrent employees behind one service.
Phase 0 builds the same three flows on both it and our own loop, and the plan picks on measured reliability, cost and operational fit.

## Policy engine and approvals

Deterministic code decides whether a tool call runs. The model never decides its own permissions.

| Class | Examples | Default |
|---|---|---|
| Read | `read_page`, `screenshot`, `find`, `get_task` | Auto |
| Reversible write inside the allowlist | Typing into a search box, opening a filter, `navigate` to an allowed URL | Auto |
| Irreversible | Submit, send, place order, delete, confirm, publish, book, cancel shipment; integration writes (send message, post, refund, delete) | **Approval** |
| Forbidden | Any domain outside the allowlist, password fields, payment pages, file upload, JavaScript | **Deny** |

- **Irreversible is detected three ways:** steps the routine marks as confirm steps; the target element's label and role (submit buttons, "Place order", "Delete", "Send", "Confirm", "Pay"); and page signals the extension reports (form submits, payment iframes, password inputs).
- **An approval binds to one exact action:** the tool, its input, the page URL and a hash of the screenshot shown to the employee. If the page changes before approval, the approval is void and the agent re-reads the page.
- **Where approvals appear:** the extension's agent bar (fastest, since the employee is in Chrome), the Avora approvals inbox, and a notification. An approval expires after 30 minutes; the run then pauses.
- **Routines can pre-approve** specific irreversible steps (for example "Download labels") once the routine owner and an admin have signed off. Payments and deletions can never be pre-approved.
- Every approval, denial and expiry goes to `audit_log`.

## Data model

New tables in every workspace schema. Rows that record what happened are append-only.

| Table | Main fields | Notes |
|---|---|---|
| `agent_routines` | name, description, owner, allowed domains, steps (text), confirm steps, pre-approved steps, notes, status (`draft`, `published`, `paused`), version | Versioned: a run pins the version it used. |
| `agent_runs` | employee, task (optional), routine + version (optional), prompt, status, messages (encrypted), step count, tokens, cost, started/ended, failure reason, idempotency key | One per attempt. |
| `agent_steps` | run, number, tool, input (secrets redacted), policy class, result summary, screenshot key, page URL, created at | Append-only trail of the run. |
| `agent_approvals` | run, step, action hash, screenshot key, requested at, expires at, decision, decided by | One per pause for approval. |
| `agent_devices` | employee, extension install id, token hash, last seen, revoked at | Per-device credential, like the activity agent. |
| `agent_memories` | scope (`org`, `team`, `person`, `routine`), scope id, content, version, updated by | The memory files. Owner-edited; agent edits arrive as proposals. |
| `agent_memory_proposals` | memory, run, proposed text, status, decided by | Agent-suggested memory edits awaiting the owner. |
| `agent_threads` | employee, title, summary, last run | Chat threads; a new run in a thread starts from its summary. |
| `agent_recommendations` | employee, type, subject (task or routine), reason, status (`shown`, `accepted`, `dismissed`) | Feeds the accept-rate metric. |
| `agent_preferences` | employee, key, value | Small, employee-editable settings (output formats, default channels). |
| `agent_routine_scripts` | routine version, steps (element, action, value key), recorded from run, success count, status | Replay without model calls; updated only through owner-approved fixes. |
| `agent_connections` | employee, integration, provider, encrypted token or provider connection id, scopes, connected at, revoked at | One per employee per integration. |
| `agent_usage` | run, model, input, cache read, cache write, output tokens, cost | Per model call; feeds cost per successful run. |
| `agent_settings` | org kill switch, per-employee enable, monthly budgets, default model and effort | Admin-only. |

Run states: `queued`, `running`, `waiting_approval`, `waiting_input`, `waiting_browser`, `succeeded`, `failed`, `cancelled`, `needs_review`, `expired`.

## Safety and security

- **Separate extension, minimal surface.** It only acts inside its own tab group, shows a persistent "Avora agent is working" bar with a Stop button, and refuses forbidden actions even if the server asks.
- **Allowlist enforced twice:** the extension blocks navigation outside the run's domains, and the agent service rejects such calls before sending them.
- **Prompt injection.** Page text, emails and documents are data. The fixed tool set, the allowlist, approvals bound to exact actions, no JavaScript tool, and reviewed (not automatic) routine notes together limit what an injected instruction can do.
- **Credentials never pass through the agent.** It cannot type into password fields. If a site needs a login, the run pauses and asks the employee to log in themselves.
- **The extension and its machine are hostile by assumption**, like the Go agent (`CLAUDE.md` 5.1, 5.4). Per-device tokens are enrolled through the signed-in Avora web app and are revocable and rotatable. Every extension message is HMAC-signed with a monotonic per-device sequence (replays and out-of-order messages rejected), validated with strict Pydantic models, rate-limited per device, and stamped with server time. Page signals the extension reports (form submit, payment iframe, password field) are claims: they can only make the policy stricter, never looser.
- **Least privilege:** the agent service gets its own DB role (agent tables, read on tasks and routines, the task service calls it uses) and only the Anthropic key, not the full backend env.
- **Kill switches:** org-wide and per employee, checked before every model call. Revoking a device ends its socket immediately.

## Privacy

- The agent is separate from activity monitoring. Run data is not fed into activity, attribution or EOD unless the employee attaches a run to their EOD.
- Only the employee, and people whose scope includes them through the existing reporting-tree helper (`reporting_tree_ids`, `CLAUDE.md` 5.3), can open a run's steps and screenshots, and only for runs tied to a task. Admins see counts and cost, not content. Every view of another person's run is written to `audit_log`.
- Screenshots live in a private S3 prefix and are deleted after 30 days; the evidence screenshot attached to a completed task is kept with the task.
- The agent never records outside a run, and only in its own tab group.

## Observability

- **Run trail:** every step (tool, redacted input, policy class, result summary, screenshot, URL) in `agent_steps`, shown on the run detail page.
- **Usage per model call** in `agent_usage`: input, cache read, cache write, output tokens and cost, tied to the run, routine and employee.
- **Traces:** each run carries one trace id through the API, agent service and extension messages, in Avora's structured logs (no page content, tokens or personal data in logs).
- **Dashboards (admin):** runs per day, success rate per routine, cost per successful run, cache-read share, replay share, approval wait time, `needs_review` and denial counts.
- **Alerts:** a routine's success rate drops, cost per run jumps, cache reads collapse (a cache breaker shipped), many `needs_review` runs, or the extension fleet disconnects.
- **Debugging a failed run:** the saved messages plus the step screenshots replay exactly what the model saw and did, so a routine owner can fix it without reproducing it live.

## Cost control

The goal is the lowest **cost per successful run**, not the lowest cost per model call.
Levers are applied in this order: the free ones first, then the ones that trade quality for cost, each measured before it is kept.

### 1. Don't call the model for work that already works (the biggest lever)

- **Saved routines replay without a model.** After a routine succeeds a few times, its exact steps (element, action, value) are saved as a replay script. Later runs replay the script in the extension with no model calls.
- **Self-healing.** When a replay step fails (a site changed its layout), the agent service starts a normal model run from that step only, fixes it, and proposes the updated step to the routine owner. Nothing changes until the owner approves.
- **APIs before the browser.** Where an integration exists (see Integrations), one API call replaces many click-and-read turns.
- A mature routine therefore costs close to nothing; the model only pays for new routines, broken steps and one-off chat requests.

### 2. Prompt caching (the largest API lever)

- Every turn resends the whole conversation, so a 30-step run sends its first turn 30 times. Caching re-bills the repeated part at the cache-read rate ($0.20 per million tokens on Opus 5.5, against $4 for fresh input).
- **Order:** tools, system prompt and org/team memory first, with an explicit cache breakpoint after them, so every employee's run shares one cached prefix. Run-specific context comes after.
- **1-hour cache duration** for runs that pause for approvals or employee answers (the default expires after 5 minutes).
- **Never break the cache mid-run:** no timestamps or ids in the prefix, no effort or model change inside a run, tools fixed for the run, messages append-only. State changes go in as mid-run system messages.
- **Verified from usage:** each run logs `cache_read_input_tokens`, `cache_creation_input_tokens`, `input_tokens` and `output_tokens`; on a warm run cache reads must dominate.

### 3. Less content per turn

- `read_page` returns only interactive elements around the target, not the whole page.
- Screenshots only when needed, downscaled to 1280x720 or smaller (about 1,200 tokens each).
- Long text is truncated with a "fetch more" option.

### 4. Fewer turns per task

- Compound tools: `fill_form(fields)` fills a whole form in one call instead of one call per field.
- Routines give the steps up front, so the agent does not explore.
- Plan once at the start (`update_plan`), not before every action.

### 5. Context clearing and compaction are for room, not savings

Clearing old page states or compacting rewrites the cached conversation and costs a fresh cache write, so it is not a saving.
It is used only when a long run needs room: rarely, in large batches (`clear_at_least`), with compaction as the last resort.
The run scratchpad keeps the facts that must survive either.

### 6. Trade-offs, measured per routine before they are kept

- **Effort first:** sweep `low` and `medium` per routine; simple click-through routines may hold their success rate at `low`.
- **Task budgets:** each run gets a token budget the model sees and paces itself against, set from the 99th percentile of measured runs.
- **Cheaper models where the work is simple:** read-heavy sub-runs on Claude Haiku 5.5 ($0.10 / $0.50 per million tokens), simple routines on Claude Sonnet 5.5 ($2 / $10) if their success rate holds; Opus 5.5 ($4 / $20) stays the default for new and hard work.
- **Batch API (50% off) for anything nobody waits on:** overnight morning cards, recommendation ranking, routine health reports.
- **Hard caps:** per run, per employee per month, per routine and an org-wide monthly cap; a run stops cleanly when one is hit.

### Rough cost per 30-step run on Opus 5.5 (estimate, replaced by spike measurements)

| Setup | Approx. per run |
|---|---|
| No caching, full pages | $2.50 to $3.00 |
| Caching and trimmed page content | $0.50 to $0.70 |
| Plus lower effort and Haiku sub-runs | lower again, measured in the spike |
| Saved routine replaying | about $0 |

### How cost is measured

- Every model call logs its usage meters against the run, routine and employee.
- The admin LLM card (`routes/llm_credit.py`) gains agent spend by employee and routine, cost per successful run, cache-read share and replay share.
- A test set of 20 to 30 recorded flows on fixture copies of real sites runs before any lever is kept; a lever that saves money but lowers success rate is reverted.

## Integrations (API tools)

The browser is for sites with no API.
Where an API exists, the agent uses it: faster, cheaper and more reliable.

### Where integrations sit

- The agent only ever sees **Avora tools** (`append_sheet_row`, `send_slack_message`, `get_shopify_order`, ...). Avora implements each one, either directly or through a provider, behind one interface (`IntegrationProvider`) in the agent service.
- Swapping a provider, or building one integration in-house, does not touch routines or prompts.
- Integration calls go through the **same policy engine** as browser actions: reads run automatically; send, post, delete, refund and similar wait for the employee's approval. A provider's own permission settings never replace Avora's.
- Each employee connects their own accounts, so the agent acts as them and never with more access than they have.
- Only the integrations a routine declares are loaded into its run, so tool definitions do not bloat the prompt.

### Provider choice: Composio or direct

| | Composio | Direct (built in Avora) |
|---|---|---|
| Speed to add an integration | Fast: hundreds of ready toolkits, per-user OAuth handled | One build per integration |
| Who holds employee tokens | Composio by default; keeping custody yourselves reportedly needs a higher tier (about $599/month) | Avora, encrypted at rest |
| Data kept by the provider | Action logs, and payloads unless zero data retention is on; that setting does not cover Composio's own OAuth apps outside Enterprise | None |
| Cost | Per tool call; pricing changed in Aug 2026 with old terms for existing customers until 31 Dec 2026 | Engineering time only |
| Lock-in | Low, behind `IntegrationProvider` | None |

**Recommendation:** for the pilot, build the 2 or 3 integrations it needs directly (likely Shopify and Google Sheets; Slack for posting results).
Adopt Composio when the list grows past about five, on a plan that lets Avora keep custody of tokens, with Avora's own Google and Slack OAuth apps registered, and after asking Composio directly about their May 2026 credential-security changes.

### Integration rules

- Avora's own OAuth apps for Google and Slack, scoped to the minimum each routine needs.
- Tokens encrypted at rest; never logged; revocable by the employee from Avora.
- An employee's connected accounts are visible only to them; admins see which integrations are connected, not their data.
- Every integration call is a run step in `agent_steps`, with inputs redacted the same way as browser steps.

## User experience

- **Task page:** "Run with agent" (with routine picker when one matches), live progress, the final report as a task comment, evidence attached.
- **Chat, in two places:** a chat panel in Avora and the same chat in the extension's Chrome side panel, so employees can ask while they work in the browser. Threads persist; a chat can turn into a task and a routine.
- **Morning card and suggestions:** today's tasks, which ones a routine can do, and next steps on blocked work (see Recommendations).
- **Connections:** each employee connects and revokes their own integrations (Shopify, Sheets, Slack).
- **Approvals:** in the extension bar and an Avora inbox, each showing the screenshot, the exact action, and Approve or Decline.
- **Routine library:** browse, run, see success rate and cost; owners edit, test and publish.
- **Run detail:** step list with screenshots, for the employee and for whoever maintains the routine.
- **Admin:** enable per employee, budgets, kill switch, spend.

## Rollout

| Phase | Scope | Exit criteria |
|---|---|---|
| 0. Spike (1 to 2 weeks) | One engineer, a dev extension, three real ops flows built on both our own loop and the Claude Agent SDK, with the context engine's Layers 1 to 3 | Measured success rate, steps and cost per flow on each; harness chosen |
| 1. Foundation | Agent service, extension (WebSocket, tools, allowlist, agent bar), tables, policy engine, approvals in the extension, audit, kill switch | A run can start from a task, pause for approval, resume, and finish with evidence |
| 2. Pilot | 3 to 5 ops employees, 5 routines (label download, AWB re-booking, daily order report, two more from the pilot), Avora task button, run detail, budgets, prompt caching with usage logging, 2 to 3 direct integrations (Shopify, Google Sheets, Slack), saved-routine replay with self-healing | 80% routine success, measured hours saved per week, cache reads dominating input, at least half of routine runs replayed without the model |
| 3. Expand | Chat panel with threads, memory files with proposals, recommendations (morning card, run-with-agent, turn-into-routine), routine library and editor, approvals inbox, sub-runs, manager reports, more teams | Positive hours-saved per team after cost; recommendation accept rate above 30% |
| 4. Company-wide | The Avora Agent extension force-installed for every employee by Workspace policy; every team gets its memory file and starter routines; budgets per team | Most teams show positive hours saved after cost |
| 5. Later | Recording a flow to draft a routine, file upload with per-routine rules, scheduled routines (only when the browser is open) | Driven by pilot demand |

Distribution follows `ext/ROLLOUT.md`: an Unlisted or Private Web Store item, force-installed by Workspace policy for the enabled group (the pilot first, every employee in phase 4), with its id added to `CORS_ORIGINS`.

## Tests

- Policy engine: each class for representative tool calls; forbidden domains, password fields and payment pages always denied; pre-approval rules.
- Cost: usage logged for every model call; cache-read share checked on a warm run; replay runs make no model calls; a failed replay step starts a model run from that step only; budgets stop runs cleanly.
- Integrations: write calls (send, post, delete) require approval; tokens never appear in logs or responses; an employee cannot use another employee's connection; revoking a connection blocks the next call.
- Approvals: bound to the action hash; a page change voids it; expiry pauses the run; decisions are idempotent.
- Loop: stop conditions (kill switch, cancel, steps, time, budget, disconnect); resume after each pause type; crash after an irreversible action ends in `needs_review`.
- Context builder: forbidden fields (compensation, payroll, documents, assessments, monitoring data) never reach the prompt; a colleague lookup returns only Layer 1 fields; the agent's Avora reads match exactly what the employee could read.
- Memory: page content cannot write memory; proposals need the owner; size caps enforced.
- Tenancy and authz (required for every endpoint, `CLAUDE.md` 9): an employee cannot see or start runs for another employee; out-of-scope callers get 404; people above in the reporting tree see only task-linked runs, and each view is audited.
- Extension ingest: bad HMAC, replayed or out-of-order sequence, revoked device and rate limit all rejected.
- Extension: allowlist enforcement, refusal of forbidden actions, Stop button ends the run.
- A local fixture site (static pages in the test run) covering login walls, confirm dialogs, payment iframes and injected "ignore your instructions" text.

## Metrics

- Cost per successful run per routine, cache-read share, and share of runs replayed without the model.
- Hours saved per employee and team (routine baseline minutes multiplied by successful runs).
- Success rate, steps and cost per run, per routine.
- Approval response time and expiry rate.
- `needs_review` and policy-denial counts (safety signal).

## Risks

| Risk | Mitigation |
|---|---|
| Prompt injection from a page or email | Fixed tools, allowlist enforced twice, approvals bound to exact actions, no JavaScript, reviewed routine notes |
| An agent does something irreversible by mistake | Irreversible actions always need approval unless explicitly pre-approved; payments and deletes never are |
| Employees feel watched | Separate from monitoring, employee-owned run data, opt-in per task, clear agent bar |
| Cost grows faster than value | Budgets at three levels, cost per successful run tracked, routines with poor ROI paused |
| Sites change layout | Ref-based actions adapt to small changes; repeated failures flag the routine to its owner |
| Third-party terms forbid automation on some sites | Routine domains are reviewed before publishing |
| An integration provider holding employee tokens is breached | Pilot integrations built directly; any provider used with Avora-held tokens or Avora's own OAuth apps, minimal scopes, one-click revoke |
| Replay scripts drift silently | Every replay step checks for its expected element and page; a mismatch hands that step to the model and flags the owner |

## Open questions

- Approve adding the direct Anthropic SDK for the agent alongside OpenRouter (or keep everything on OpenRouter and lose context editing and compaction).
- Which team pilots first (ops and shipping is the guess).
- Monthly budget for the pilot.
- Who owns routine review: each team lead, or one admin.
- Who writes the first org and team memory files for the pilot.
- Integrations: build the pilot's 2 or 3 directly, and when to adopt Composio (or another provider) as the list grows.
- Org-wide monthly cap on agent spend for the pilot.
- Whether monitoring data may ever be offered to the agent (opt-in per run), or stays out entirely.
