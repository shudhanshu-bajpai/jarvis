# Jarvis — Agent Orchestration Plan

> **Governing Strategy:** This plan unifies the **Reactive-First (Zero Idle Token Cost)** strategy from `email-features.md`, the security and durability invariants from `JARVIS_Technical_Blueprint_and_Roadmap.docx`, and the FastAPI + PostgreSQL codebase in `server/app/`.

---

## 1. Core Architectural Principles

1. **Deterministic code owns control flow; LLMs own bounded judgment and text.**
   The orchestrator is a typed Python state machine persisted in PostgreSQL—not an unconstrained autonomous agent loop.
2. **Reactive-first (0 background LLM tokens in Phase 1).**
   Background workers only run Gmail sync (`INBOX` + `SENT`), MIME/HTML cleanup, and deterministic rules/FTS indexing. LLMs run **only** on explicit user triggers (opening a thread, clicking *Summarize / Draft / Intent Chip*, or asking Jarvis in chat) and results are cached by `(thread_id, latest_message_id)`.
3. **Hard wall between *Reasoning* and *External Writes*.**
   The agent orchestrator can only call **read tools** and **proposal tools** (e.g., `propose_reply`, `propose_calendar_hold`). It **never** holds write credentials or access to `gmail.send`. A separate **Privileged Action Executor** executes writes strictly from server-verified, payload-hashed `approvals`.
4. **PostgreSQL is the single source of truth.**
   Every run, step checkpoint, draft revision, approval, and send attempt is stored transactionally in Postgres. Redis (optional later) is strictly for ephemeral SSE pub/sub or short-lived cache—never the sole copy of state.
5. **Defer LangGraph until multi-domain branching proves it necessary.**
   Build a lightweight, inspectable state-machine runner in Python over Postgres for Phase 1–2. Only evaluate LangGraph in Phase 2+ against a concrete crash-resume and approval-interrupt benchmark—and never maintain two competing execution state stores.

---

## 2. System & Orchestration Topology

```mermaid
flowchart TD
    UI["Next.js Dashboard (SSE + REST)"] --> API["FastAPI Gateway (Auth, RBAC, Rate/Token Limits)"]
    API -->|"Sync/Cache Read"| PG[("PostgreSQL (Source of Truth)")]
    API -->|"Enqueue Run + Outbox"| PG
    API -.->|"SSE Stream (Last-Event-ID)"| UI

    subgraph BackgroundSync["Background Ingestion (0 LLM Tokens)"]
        Hook["Pub/Sub Webhook + Scheduler"] --> SyncW["Sync Worker (INBOX + SENT, MIME Clean, Rules)"]
        SyncW --> PG
    end

    subgraph OrchestrationPlane["Agent Orchestration Plane (Read + Propose Only)"]
        OrchW["Agent Worker (Leased Runs)"] --> Policy["Policy & Privacy Vault (Never-LLM Rules, PII Scrubber)"]
        Policy --> Router["Intent & Fast-Path Router"]
        Router --> Ctx["Context Packet Builder (Token Budgets, Cache-Friendly)"]
        Ctx --> Runner["Bounded Plan Runner (Max 8 Steps, Max 2 Replans)"]
        Runner --> Registry["Typed Tool Registry (Read & Propose Only)"]
        Runner --> LLM["LLM Gateway (Model Tiering, Structured Output)"]
        Runner -->|"Checkpoint Every Step"| PG
    end

    subgraph ExecutionPlane["Privileged Action Plane (Isolated Credentials)"]
        ExecW["Action Executor"] -->|"Verify Approval Hash + Kill Switch"| PG
        ExecW -->|"Send / Create Event / Move File"| GAPI["Google APIs (Gmail / Calendar / Drive)"]
        ExecW -->|"Persist RFC Message-ID & Audit"| PG
    end
```

---

## 3. Three Decoupled State Machines

- **`agent_runs`:** `queued` → `running` → `waiting_approval` / `completed` / `partial` / `failed` / `cancelled`
- **`approvals`:** `pending` → `approved` / `rejected` / `expired` / `revoked`
- **`action_executions`:** `queued` → `claimed` → `executing` → `succeeded` / `failed` / `unknown`

### Crash & Duplicate Recovery Rules
- **Step Checkpointing:** Every tool and LLM call checkpoints to `agent_run_steps` in short transactions (never holding DB transactions open across network/LLM calls).
- **Leases & Heartbeats:** Workers claim runs/tasks using PostgreSQL `FOR UPDATE SKIP LOCKED` with time-bounded leases and periodic heartbeats; expired leases are swept and resumed from the last committed step.
- **Uncertain External Sends:** `action_executor` persists an RFC `Message-ID` before calling `gmail.send`. On timeout/ambiguous failure, it marks the execution `unknown` (never blind-retrying) and reconciles against Gmail `SENT`.
- **SSE Replay:** Every run event writes a monotonic `seq_id` to `run_events`; clients reconnect with `Last-Event-ID`.

---

## 4. Module Layout (`server/app/`)

```text
server/app/
├── api/v1/
│   ├── orchestration.py    # Thread analyze/draft, intent chips, Inbox Q&A, approvals, SSE stream
│   ├── gmail.py
│   └── webhooks.py
├── orchestration/
│   ├── contracts.py        # Pydantic contracts (AgentInput, AgentOutput, EvidenceSpan, ProposedAction)
│   ├── mime_cleaner.py     # MIME decoding, HTML/signature/quoted-reply stripping
│   ├── policy.py           # Privacy Vault (Never-LLM), PII scrubber, pre-send guard, kill switch
│   ├── store.py            # PostgreSQL DDL & repositories for runs, steps, cache, drafts, approvals
│   ├── context_builder.py  # Token-budgeted, KV-cache-friendly context packets + SENT voice samples
│   ├── registry.py         # Typed Tool Registry (read_only / propose_write only)
│   ├── llm_gateway.py      # Gemini REST adapter with model tiering, structured outputs & telemetry
│   ├── router.py           # Cache hit / Privacy short-circuit / Single-agent / Multi-step router
│   ├── runner.py           # Bounded durable step loop (max 8 steps, max 2 replans, parallel reads)
│   └── agents/
│       ├── email_agent.py  # Thread analysis, evidence verification, grounded draft & intent chips
│       └── qa_agent.py     # On-demand Inbox Q&A with citations
├── execution/
│   ├── approval_service.py # Canonical SHA-256 payload hashing, stale-thread invalidation
│   └── action_executor.py  # Restricted Gmail send executor with RFC Message-ID & unknown reconciliation
└── workers/
    ├── queue.py            # Postgres SKIP LOCKED leased queue + sweeper
    └── main.py             # Worker loop for sync, agent, and executor queues
```
