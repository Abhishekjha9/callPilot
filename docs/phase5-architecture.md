# CallPilot AI — Phase 5 architecture (plan only)

Status: draft for review. Nothing in this document has been implemented, provisioned or purchased.
Every price below is a planning estimate, not a quote. Verify current pricing with each vendor before
committing to any number.

## 1. Where Phase 4 leaves us

| Area | Today (Phase 4) | Phase 5 must handle |
|---|---|---|
| Runtime | One Mac: FastAPI, worker, LiveKit dev server, Ollama (llama3.2 3B), faster-whisper base.en, Piper | Always-on hosted service with no developer laptop in the path |
| Calls | Browser (WebRTC) only. `CALLPILOT_MAX_CONCURRENT_CALLS=1` | Phone calls (PSTN/SIP) plus the browser. Tens to hundreds of simultaneous calls |
| Tenancy | Single organisation, shared `DASHBOARD_KEY` | Many customer organisations, user accounts, roles |
| Storage | Local PostgreSQL. Recordings on local disk | Managed database with point-in-time recovery. Object storage for recordings |
| Secrets | AES-256-GCM file with a key file in `~/.config/callpilot` | Cloud KMS and a secrets manager. No long-lived keys on disks |
| Backups | None. Four recordings were lost on 2026-12-07 and could not be restored | Automated, tested backups before any customer data arrives |
| Billing | None | Metered usage and subscription plans |

**Measured capacity of the Phase 4 stack** (8-core Apple Silicon laptop, 8 GB RAM; see the README "Benchmark" section):
- One call answers a general question in about 4 s, and a scheduling question (no LLM) in about 2.4 s, measured from the end of the caller's speech.
- With two simultaneous calls, general questions slow to about 7 s at the median and 10.5 s at worst, mainly because CPU speech-to-text and the LLM queue behind each other. Scheduling turns stay at about 2.7 s.
- The laptop is a development machine, not a server. The production speech path must run on server hardware or hosted APIs.

## 2. Target architecture

```
           Phone (PSTN)                     Browser (WebRTC)
               │                                  │
     SIP trunk provider ──SIP──► LiveKit (SIP + media) ◄── HTTPS/WSS ── Next.js dashboard and call studio
                                       │ agent dispatch                         │
                                       ▼                                        ▼
                            Voice-agent workers  ───── internal API ─────►  API service (FastAPI)
                            (VAD, turn handling,       (short-lived           │   │   │
                             tool calls)                service tokens)       │   │   └─► Job queue / worker
                               │      │      │                                │   └─────► Object storage (recordings, KMS)
                              STT    LLM    TTS   (hosted APIs or GPU pool)   └─────────► Managed PostgreSQL (RLS, PITR)
                                                                                         Billing (Stripe), IdP (OIDC)
```

The separation that exists today stays: API, worker, voice agent and frontend are independent processes.
Phase 5 moves each one onto managed infrastructure and puts the speech providers behind the existing
`voice-agent/providers/` interface, so local models remain available for development.

## 3. Hosting

**Recommendation: one cloud provider and one region close to the first customers, using containers.**
Run AWS, GCP or Azure in an Indian region (for example AWS `ap-south-1`) if the first customers are in India. Choose otherwise if they are elsewhere.

| Component | Choice | Notes |
|---|---|---|
| API + worker | Containers on a managed runtime (ECS Fargate, Cloud Run or similar) | Stateless. At least 2 tasks. Autoscale on CPU and request rate |
| Frontend | Next.js on the same container platform, or on a managed Next.js host | Static assets on a CDN |
| Database | Managed PostgreSQL 15 or later (RDS, Cloud SQL) | Multi-AZ, point-in-time recovery, TLS only, private subnet |
| Recordings | Object storage (S3/GCS) | Server-side KMS encryption, versioning, lifecycle-based retention |
| Media | **LiveKit Cloud** at first; self-hosted LiveKit later if cost requires | Self-hosting needs public UDP ports, TURN, and SIP service operations |
| Voice agents | Container fleet with CPU nodes. Add GPU nodes only if speech/LLM is self-hosted | Each agent process serves a few calls. Scale on `call_load` |
| Speech and LLM | **Hosted APIs first** (streaming STT, LLM, streaming TTS) behind `providers/` | Fastest way to sub-second latency. Revisit self-hosting at volume (section 9) |
| Queue | The existing database-backed worker. Move to SQS or Pub/Sub if throughput needs it | Webhooks, summaries, retention jobs |
| Observability | Managed logs, metrics and tracing (OpenTelemetry) | Per-turn latency already exists via the agent's metrics events |

Environments are `dev`, `staging` and `prod`, each in its own cloud account or project with separate databases, buckets, keys and LiveKit projects. The storage guard's
"test database never touches production storage" rule becomes an account boundary.

CI/CD builds images on clean CI runners, signs them, and deploys through a protected pipeline.
**No deploy, migration or production credential is ever used from a developer laptop**, given the malware incident on
the development Mac. Database migrations run as a pipeline step after a fresh backup.

## 4. SIP / PSTN

- **Inbound calls.** Customer phone number → SIP trunk provider → LiveKit SIP inbound trunk → a dispatch rule creates one room per call → the agent is dispatched with
  metadata (tenant id, agent id, the called number).
  - The API maps each phone number to a tenant and an agent through a new `phone_numbers` table.
- **Outbound calls** (later): LiveKit `CreateSIPParticipant` through an outbound trunk.
  - Outbound is off by default per tenant, with destination country allowlists, rate limits and spend caps, to prevent toll fraud.
- **Trunk providers to evaluate:**
  - Twilio Elastic SIP Trunking, Telnyx, Plivo or Vonage for US, EU and other international numbers.
  - For Indian numbers, a licensed local provider such as Exotel or Knowlarity. Indian regulations limit how virtual numbers can be bridged to VoIP, so confirm the legal call-routing model before committing.
- **Audio.** PSTN audio is 8 kHz narrowband. Benchmark STT accuracy on telephone audio. The current `base.en` model was only tested on browser audio.
- **Call control:**
  - DTMF input.
  - Warm or cold transfer to a human by SIP REFER, or by adding a second SIP participant.
  - Voicemail detection for outbound calls.
  - A spoken notice when a call is recorded.
- **Consent.** The browser has a consent prompt. A phone call needs a spoken announcement and a way to decline. Some regions require two-party consent. Store consent per call, as today.
- **Emergency calls.** The service is not a phone carrier. State in the terms that emergency numbers are not supported, and block outbound calls to them.

## 5. Multi-tenancy

- **Data model.**
  - Add an `organizations` table, and a `tenant_id` column on agents, calls, transcripts, summaries, recordings, knowledge, integrations, leads, appointments, pending actions and storage claims.
  - The migration backfills a single default organisation for existing data.
- **Isolation.**
  - Use PostgreSQL Row-Level Security on every tenant table, keyed by `current_setting('app.tenant_id')`. The API sets this setting per transaction from the authenticated session.
  - The application also filters by tenant, so one missed filter cannot leak data.
  - Add a test that runs every API route under one tenant and asserts that no other tenant's rows are visible.
- **Storage.**
  - Store recordings under `tenant/<tenant_id>/recordings/<id>.webm` with KMS encryption.
  - Optionally give each tenant its own data key, so a tenant can be crypto-shredded on offboarding.
- **Capacity.**
  - Generalise `admit()` to check a per-tenant limit and a global limit.
  - Tenant plans set the number of simultaneous calls and the number of phone numbers.
  - Agent dispatch carries the tenant id. Workers stay shared.
- **Configuration.** Agent snapshots stay per call, as today, so later edits never change past call records.
- **Noisy neighbours.** Rate-limit per tenant: API calls, knowledge uploads and outbound calls.

## 6. Authentication and authorisation

- **Users.** Replace the shared `DASHBOARD_KEY` with user accounts through a managed OIDC identity provider, for example Auth0, Clerk, WorkOS or Cognito.
  - Sessions use httpOnly, Secure, SameSite cookies.
  - Offer MFA, and require it for admins.
  - Enterprise customers can use SSO (SAML or OIDC) and SCIM later.
- **Roles.** Per organisation: `owner`, `admin`, `editor` (agents, knowledge, scheduling), `viewer` (calls and analytics). Recording download needs `admin`, or an explicit permission.
- **Service authentication.**
  - Replace `CALLPILOT_SERVICE_KEY` with short-lived signed tokens per agent job, scoped to one call or room. Alternatively, use workload identity (IAM roles) between services.
  - LiveKit participant tokens stay short-lived and room-scoped.
  - The recording upload capability per call already exists.
- **Audit log.** Append-only: sign-ins, role changes, agent edits, recording plays, downloads and deletions, integration changes and exports.

## 7. Security

- **Secrets.** Cloud KMS plus a secrets manager. Keep the existing envelope pattern of `secretbox.py`, but take the data key from KMS instead of a key file. Rotate keys on a schedule.
- **Transport.** TLS everywhere, HSTS, private networking between the services and the database, and no public database endpoint.
- **Application.**
  - WAF and per-IP and per-tenant rate limits.
  - Keep CSP and CSRF origin checks, as today.
  - Dependency and container scanning in CI, plus an SBOM.
  - Validate tool calls on the server and keep the tool allowlist (already done). Knowledge text and callers' words can contain prompt injection, so the LLM must never be able to bypass the API's validation.
- **Personal data.**
  - Transcripts, recordings and leads are personal data. Encrypt them at rest, set retention per tenant (default 30 days for recordings, as today), and support access and deletion requests.
  - Laws to plan for: GDPR, US state privacy laws, and India's DPDP Act.
  - Sign a data processing agreement (DPA) with every sub-processor: speech, LLM, telephony and storage.
  - Decide per region whether audio or text may leave the region.
- **Operations.** Least-privilege IAM, a break-glass procedure, an incident response runbook, and a third-party penetration test before general availability.
- **Developer machines.** Developers never hold production credentials. Production access goes through SSO and short-lived roles, which follows from the 2026-12-07 malware incident.

## 8. Backups and recovery

| Data | Mechanism | Target |
|---|---|---|
| PostgreSQL | Managed point-in-time recovery (7 to 35 days) plus a nightly logical dump to a separate backup account (immutable, object-lock) | RPO ≤ 5 min, RTO ≤ 4 h |
| Recordings | Bucket versioning, cross-region replication, and object lock for the retention window | RPO ≈ 0 (replicated on write) |
| KMS keys | Provider-managed with deletion protection. Imported key material kept in escrow | Keys can never be lost |
| Config / IaC | Infrastructure as code in git, and the container registry | Rebuild an environment from scratch |

- **Restore drills.** Restore the database and a sample of recordings into staging every quarter, and verify checksums and that playback works. A backup that has never been restored doesn't count.
- **Deletions.**
  - Retention and cleanup jobs run only in the environment that owns the bucket, the cloud-account version of today's storage claim.
  - Deletes are soft first, using versioning or a deletion marker plus a grace period.
- **Before any customer data:** backups must be enabled and one restore drill must have passed.

## 9. Billing

- **Metering.** The API records billable events in an append-only `usage_events` table:
  - call minutes, split by browser and phone, inbound and outbound
  - phone numbers held per day
  - recording storage in GB-months
  - LLM tokens and STT/TTS seconds, for internal cost tracking
- **Billing provider.** Stripe Billing with subscription plans plus metered overage.
  - A job reports usage to Stripe idempotently, with event ids, and reconciles daily.
  - Stripe Tax, invoices and dunning are handled by Stripe.
  - Payment details never touch CallPilot servers (Stripe Checkout or Elements).
- **Plans** (illustrative): Starter with 1 number, 2 simultaneous calls and N included minutes; Growth; Enterprise with custom terms, SSO and a DPA.
- **Limits.** Hard caps per tenant on simultaneous calls, monthly minutes (soft warning, then a hard stop) and outbound spend.

## 10. Estimated costs (planning only — verify before committing)

**Assumptions:**
- Prices are mid-2026 list prices as remembered, in USD, without volume discounts or taxes. They have not been checked against current price pages.
- An average call lasts 3 minutes. The caller speaks about 40% of the time and the agent about 40%.
- About 6 LLM turns per minute, each with about 1,500 prompt tokens (mostly cached) and 60 completion tokens.

**Variable cost per call minute** (hosted APIs):

| Item | Estimate per minute | Notes |
|---|---|---|
| PSTN inbound (SIP trunk) | $0.004 – $0.010 | US/EU numbers. India and toll-free numbers cost more |
| LiveKit Cloud media + agent session | $0.005 – $0.015 | Depends on plan. Self-hosting turns this into server cost |
| Streaming STT | $0.004 – $0.010 | Charged for the whole call duration |
| LLM (small/fast model API) | $0.002 – $0.010 | Prompt caching makes a large difference |
| Streaming TTS | $0.010 – $0.040 | Charged only for the agent's speech. Premium voices cost more |
| Recording storage + egress | < $0.001 | About 0.5 MB per minute of Opus |
| **Total** | **≈ $0.03 – $0.09** | Browser calls skip the PSTN line |

**Fixed monthly costs** (production plus a smaller staging environment):

| Item | Pilot | Growth |
|---|---|---|
| Managed PostgreSQL (multi-AZ) | $100 – $250 | $300 – $800 |
| Containers: API, worker, frontend, agents | $100 – $300 | $400 – $1,500 |
| Object storage, backups, cross-region replication | $10 – $50 | $50 – $300 |
| Logs, metrics, tracing | $0 – $100 | $200 – $600 |
| Identity provider | $0 – $100 | $200 – $1,000 |
| Phone numbers ($1 – $5 each) | $5 – $50 | $100 – $500 |
| WAF, KMS, secrets manager, DNS | $20 – $60 | $50 – $200 |
| **Fixed total** | **≈ $250 – $900 / month** | **≈ $1,300 – $5,000 / month** |

**Scenarios** (variable plus fixed):

| Scenario | Minutes per month | Estimated monthly cost |
|---|---|---|
| Pilot: 1 to 3 customers | 5,000 | $400 – $1,400 |
| Growth: about 25 customers | 100,000 | $4,300 – $14,000 |
| Scale | 1,000,000 | $30,000 – $95,000 with hosted APIs. Self-hosted speech and LLM on GPUs may cut the variable part by 30 to 60%, to be benchmarked |

**Self-hosting break-even.**
- One cloud GPU (an L4/A10-class card at roughly $0.70 – $1.50 per hour on demand, or about $500 – $1,100 per month) running streaming STT, a small LLM on vLLM and a fast TTS could serve on the order of 10 to 30 simultaneous calls. This must be measured with `scripts/voice_benchmark.py` on the real hardware.
- Self-hosting pays off only above roughly 150,000 to 300,000 minutes per month, and it adds operational work (GPU autoscaling, model updates).
- Start with hosted APIs. Keep the providers interchangeable.

## 11. Delivery plan (proposed sub-phases)

1. **5A Foundations:** infrastructure as code, three environments, CI/CD, managed PostgreSQL with point-in-time recovery, object storage for recordings, KMS and secrets manager, backups, and a first restore drill.
2. **5B Identity and tenancy:** organisations, row-level security (RLS), OIDC users and roles, the audit log, and tenant-aware `admit()`.
3. **5C Hosted voice:** LiveKit Cloud, hosted STT/LLM/TTS providers behind `providers/`, latency SLOs (p90 response under 1.5 s), and load tests at 10 to 50 simultaneous calls.
4. **5D Telephony:** SIP trunk, phone numbers, a telephone-audio STT benchmark, spoken recording notice, transfer to a human, and outbound guardrails.
5. **5E Billing and launch readiness:** metering, Stripe, plans and quotas, penetration test, DPAs, status page, and on-call.

## 12. Decisions needed from the owner

1. Launch region and first customers' countries. This drives the trunk provider, data residency and Indian telecom rules.
2. Hosted speech and LLM APIs, or self-hosting from day one. The recommendation is hosted APIs first. Note that it changes the model, which needs approval.
3. LiveKit Cloud or self-hosted LiveKit.
4. Identity provider and whether enterprise SSO is needed at launch.
5. Pricing model: per minute, per seat, or a platform fee plus minutes.
6. Retention defaults for recordings and transcripts per plan.
