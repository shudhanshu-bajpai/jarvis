# Jarvis — Email Intelligence & Differentiator Features

_Last updated: 15 Dec 2026_

## Execution Strategy: Reactive-First (Zero Idle Token Cost)

Proactive background LLM processing (running models on every incoming email, newsletters, periodic scans, and auto-popups) consumes a large number of tokens and adds complexity early on.

For now, Jarvis follows a **reactive-first architecture**:
- **Background = 0 LLM tokens:** Continuously sync Gmail (`INBOX` + `SENT`) into Postgres, strip noise, and run fast deterministic rules/full-text search locally.
- **LLM runs only on demand:** Tokens are spent **only** when you explicitly open a thread, click **Summarize / Draft Reply**, or ask Jarvis a question.

---

## Core MVP (Reactive Baseline)
Before adding advanced capabilities, Jarvis delivers the core on-demand, approval-gated email loop:
- Sync `INBOX` and `SENT` Gmail messages into Postgres (zero LLM cost).
- When you open a thread or ask Jarvis, summarize the thread, extract key facts, and generate a grounded reply draft.
- Show an actionable popup/panel with a quick summary, draft preview, and **Approve & Send** button.
- Send automatically only after explicit approval, with full audit logging.

---

## Build Now — Reactive / On-Demand Features (Low Token Cost)

Commercial email agents (Claude, Gmail Gemini, Superhuman, Dots, etc.) mostly stop at generic **summarize → draft → send** in isolation. These reactive features deliver next-level value with **zero background token burn**.

### 1. Zero-Tab-Switch Approval Popup (On-Demand Pre-Flight)
Triggered only when you ask Jarvis to handle or reply to a thread, checking surrounding context so you never have to switch tabs:
- **Calendar conflict & buffer check:** *"They asked for Tue 3 PM. You're free, with a 30-min buffer after your standup."*
- **Sender mini-dossier:** *"Last spoke 3 weeks ago about the frontend role. You still owe them your portfolio link."*
- **One-click intent chips:** Show 3–4 clickable chips right in the popup (e.g. `[Accept & propose Thu 4 PM]`, `[Ask for JD & comp]`, `[Politely decline]`, `[Shorter & more casual]`) that regenerate the draft on demand before you approve.
- **Keyboard-first triage:** Navigate review cards without touching the mouse (`A` Approve & Send, `E` Edit, `S` Snooze, `D` Dismiss).

### 2. On-Demand Inbox Q&A & Command Bar
Instead of polling 24/7, let Jarvis answer targeted requests on demand by querying local Postgres/Calendar and making 1 focused LLM call:
- *"What emails from the last 3 days still need my reply?"*
- *"Did the recruiter from Company X reply yet?"*
- *"Prep me for my 4 PM meeting using related emails and Drive docs."*

### 3. Per-Relationship Voice Cloning (Not "AI Voice")
Most AI replies sound noticeably synthetic. Jarvis adapts to how *you* actually write—at zero background LLM cost:
- Index your own `SENT` emails locally in Postgres grouped by recipient, domain, and relationship type.
- When you trigger a draft, inject the last 3–5 sent emails to that contact as few-shot examples to match your greeting style, sign-off, length, and formality automatically.

### 4. Skeptical Chief of Staff (On-Demand Incoming & Pre-Send Guard)
Run targeted safety checks when you inspect or approve an email:
- **Incoming checks:** Flag lookalike sender domains, unexpected payment/bank detail changes, sneaky deadlines/clauses in offers or contracts, and hidden prompt-injection attempts inside HTML emails.
- **Evidence spans:** Attach source evidence spans to every extracted date, amount, or claim so you never approve a hallucinated detail.
- **Pre-send blast-radius & attachment guard:** Right when you click Review/Approve, flag accidental Reply-Alls to large groups, missing files when the draft says *"attached"*, and unintended commitments.

### 5. Bundled "Reply + Action" Atomic Approvals
When *you* trigger a reply to a thread that needs more than text, let a single payload-hashed approval card execute multi-step actions atomically:
- **One-click bundle:** *"Send reply with 3 time slots + place tentative Google Calendar holds + attach latest resume from Drive + set a 4-day no-reply reminder."*
- **Cross-thread grouping:** Pull related threads (e.g. a recruiter email, a calendar invite, and a doc share on the same topic) into one decision card when you open any of them.

### 6. Privacy Vault & Local-First Guardrails
An advantage you get by owning Jarvis's backend:
- **Never-LLM rules:** Emails from banks, healthcare providers, OTPs, or sensitive domains are handled strictly by local deterministic rules and never leave for a cloud LLM API.
- **PII scrubbing** before model calls, immutable approval/send audit trails, and an instant external-write kill switch.

---

## Defer for Later — Proactive / Autonomous Features (High Token Cost)

Hold off on these background-driven features until the reactive loop is solid and you're ready to budget for continuous token usage, caching, and background workers:

### 7. Always-On Classification, Auto-Popups & Quiet-Hours Digests
- Automatically classify and prioritize every incoming email in the background.
- Trigger real-time SSE popups for urgent VIPs while batching normal mail into scheduled morning/afternoon digests.

### 8. Commitment & Ghosting Radar (Background Loop Tracking)
- **Waiting-on-them:** Automatically detect when someone hasn't replied in N business days and surface a ready-to-approve follow-up (auto-cancels if they reply).
- **Waiting-on-you:** Detect promises made in your `SENT` emails (*"I'll send the doc by Friday 5 PM"*) and nudge you before deadlines slip.

### 9. Proactive "Life Admin" Automation
- **Auto-Prep Dossiers:** Automatically surface a briefing card 30 minutes before any meeting or interview stitched from email history and Google Drive docs.
- **Subscription & Renewal Radar:** Continuously scan receipts to detect trial expirations, price hikes, and upcoming auto-renewals.
- **Bill & Travel Timeline:** Automatically extract due dates, flight/train PNRs, and schedule changes into a timeline.

### 10. Graduated Autonomy Ladder (Earned Autopilot)
- Track your edit rate per category, sender, and action pattern.
- Promote narrow, high-trust rules (e.g. 10/10 unedited approvals for "confirm receipt") to **Delayed Auto-Send** (60-second undo countdown), while keeping high-stakes categories strictly approval-gated.

### 11. Hands-Free Voice Briefing & Approval ("Iron Man" Mode)
- A 60-second morning audio digest covering only the 3–5 threads that actually matter.
- Voice-driven triage while commuting or walking.

### 12. Shadow Mode & Daily Replay (Trust & Eval Loop)
- Run proactive classification/drafting silently before enabling live sends, showing *"What Jarvis would have done today"* so you can grade drafts and grow your personal evaluation set.

---

## Token-Efficiency Guidelines (Keep Reactive Costs Tiny)
- **Clean before prompting:** Strip HTML boilerplate, email signatures, tracking pixels, and repeated quoted reply chains before sending text to the LLM (often cuts token usage by 50–70%).
- **Cache per thread state:** Store generated summaries and extracted facts in Postgres keyed by `latest_message_id` so reopening an unchanged thread costs 0 tokens.
- **Model tiering:** Use a fast, low-cost model for quick Q&A or short rewrites, and reserve a stronger model only for final reply drafts you plan to send.

---

## Recommended Build Order (Reactive-First)

Once the core **On-Demand Summary + Draft + Approve Popup** works end-to-end, prioritize these in order for the biggest jump in daily usefulness with minimal token spend:

1. **One-click intent chips + missing-info prompts** in the approval popup — makes reviewing and refining drafts 5x faster.
2. **Per-relationship voice matching** from locally indexed `SENT` emails — makes drafts sound like you with zero background token cost.
3. **On-demand Inbox Q&A + Pre-send blast-radius guard** — lets you query your inbox conversationally and send replies with confidence.
4. **Bundled Reply + Calendar/Drive approvals** (once Calendar/Drive integrations land in Phase 4).
