# CallPilot AI

CallPilot AI connects a browser microphone to Alex, the English-speaking AI assistant for Vertexx Studio. CallPilot includes persistent history, analytics, opt-in local recording, configurable agents, scoped knowledge, and post-call lead extraction.

## Inference mode

Cloud is the preferred mode for a CPU-only deployment. Set the deployment selector `CALLPILOT_INFERENCE_MODE` in the private root `.env`, shared by the backend, worker, and agent. Choose `cloud` to require cloud credentials, `local` to use Whisper, Ollama, and Piper, or `auto` to prefer Cloud when credentials are configured. With neither key, `auto` uses Local. With only one key, Cloud reports the missing key. Settings shows the selected provider models and whether their configuration is present. Cloud mode uses each agent's selected Aura voice. Local mode uses the agent's installed Piper voice, or the configured Piper default when its selected voice is an Aura model.

```dotenv
CALLPILOT_INFERENCE_MODE=cloud
DEEPGRAM_API_KEY=
GROQ_API_KEY=
DEEPGRAM_STT_URL=https://api.in.deepgram.com/v1/listen
DEEPGRAM_TTS_URL=https://api.in.deepgram.com/v1/speak
DEEPGRAM_STT_MODEL=nova-3
DEEPGRAM_STT_LANGUAGE=en-US
DEEPGRAM_TTS_MODEL=aura-2-andromeda-en
GROQ_BASE_URL=https://api.groq.com/openai/v1
GROQ_MODEL=openai/gpt-oss-20b
CALLPILOT_SIP_ENABLED=0
CALLPILOT_SIP_NETWORK_VERIFIED=0
```

Keep the existing LiveKit project credentials, PostgreSQL URL, service key, and frontend origin. Set `CALLPILOT_API_URL` on the voice agent when the backend is reached on an address other than `http://127.0.0.1:8000`. Groq GPT-OSS 20B supports application-side function tools. CallPilot sends serial tool calls and executes them through its existing tenant-scoped backend. Active turns send audio to Deepgram and conversational text and relevant context to Groq. Deepgram’s India endpoint does not determine Groq processing geography or certify SIP routing. Keep SIP disabled until routing and authorization are confirmed for the full path. [Deepgram regional endpoints](https://developers.deepgram.com/trust-security/your-data) · [Groq tool support](https://console.groq.com/docs/tool-use/overview)

Start the existing PostgreSQL instance and optional n8n. For Cloud mode, install the lightweight requirements and run each service in a separate terminal:

```sh
.venv/bin/python -m pip install -r backend/requirements.txt -r voice-agent/requirements-cloud.txt
bash scripts/run.sh backend
bash scripts/run.sh worker
bash scripts/run.sh agent
bash scripts/run.sh frontend
```

For Local mode, install `voice-agent/requirements.txt`, set `CALLPILOT_INFERENCE_MODE=local`, and also run `bash scripts/run.sh ollama` with the cached models described below. Restart the backend, worker, and voice agent after changing the deployment selector. For a fresh Cloud container, the voice agent can be built with `docker build -f voice-agent/Dockerfile -t callpilot-agent .`. The image runs as a non-root user and includes Silero VAD. It needs CPU, outbound network to LiveKit Cloud, Deepgram and Groq, and access to the private CallPilot API. Run the backend, summary worker, PostgreSQL, frontend, and optional n8n separately. Inject credentials at runtime. The model files, private environment, and application data are excluded from the build context.

Use Browser Test with synthetic speech to verify the active providers before using business data. The existing isolated `scripts/voice_benchmark.py` measures the interval from caller speech end to first returned audio. For a Cloud inference benchmark, use synthetic test credentials and storage with **loopback LiveKit** and set `CALLPILOT_INFERENCE_MODE=cloud` on the benchmark worker and agent. The harness uses a local Piper voice only to generate synthetic caller audio.

## Install on Apple Silicon

Use Python 3.12, Node.js 24 LTS, pnpm 9, PostgreSQL 15 or newer, Ollama, and a local LiveKit server.

```bash
brew install python@3.12 node@24 postgresql@15 ollama livekit
export PATH="$(brew --prefix node@24)/bin:$PATH"
python3.12 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt -r voice-agent/requirements.txt
pnpm --dir frontend install --frozen-lockfile
cp frontend/.env.example frontend/.env.local
cp .env.example .env
chmod 600 .env
```

Use an existing PostgreSQL instance or create a dedicated loopback development cluster. Run initialization and database creation once. On subsequent runs, use the `pg_ctl ... start` command only.

```bash
pgbin="$(brew --prefix postgresql@15)/bin"
mkdir -p .callpilot
"$pgbin/initdb" -D .callpilot/pg -A trust --no-locale -E UTF8
"$pgbin/pg_ctl" -D .callpilot/pg -l .callpilot/postgres.log \
  -o "-h 127.0.0.1 -p 55432 -k $PWD/.callpilot" -w start
"$pgbin/createdb" -h 127.0.0.1 -p 55432 callpilot
```

The example uses PostgreSQL trust authentication for a single-user, loopback-only workstation. Use password authentication and a restricted database role on shared machines. Set `DATABASE_URL=postgresql+asyncpg://YOUR_MAC_USERNAME@127.0.0.1:55432/callpilot` in `.env`, using the macOS username shown by `id -un`, or use your own PostgreSQL DSN.

Generate `CALLPILOT_SERVICE_KEY` with `openssl rand -hex 32`. It authenticates the voice agent to the backend. The backend and agent load the root environment file. Process values take precedence, followed by service-specific values.

For local LiveKit, set these [documented development settings](https://docs.livekit.io/transport/self-hosting/local/) in `.env`.

```env
LIVEKIT_URL=ws://127.0.0.1:7880
LIVEKIT_API_KEY=devkey
LIVEKIT_API_SECRET=secret
FRONTEND_ORIGIN=http://localhost:3000
RECORDING_RETENTION_DAYS=30
```

Apply the schema and seed Alex. For an existing Phase 2 checkout, leave PostgreSQL and its data directory in place. Update the Python dependencies, apply the two additive Phase 3 migrations, then restart the backend, voice agent, and post-call worker.

```bash
.venv/bin/python -m pip install -r backend/requirements.txt -r voice-agent/requirements.txt
.venv/bin/alembic -c backend/alembic.ini upgrade head
```

The migration backfills granted consent where a recording row exists. Older disabled calls retain an undecided value because the earlier UI did not persist whether the caller declined. Existing recordings remain in place.

On a new database, the same migration command initializes all tables.

## Start the services

Run these in separate terminals from the project root.

```bash
livekit-server --dev
bash scripts/run.sh ollama
bash scripts/run.sh backend
bash scripts/run.sh worker
bash scripts/run.sh agent
bash scripts/run.sh frontend
```

On first setup, run `bash scripts/models.sh` after Ollama starts and before starting the agent. Allow around 2.3 GB for local models. Pass `OLLAMA_MODEL`, `WHISPER_MODEL`, or `PIPER_VOICE` to the model download script if you change them. The Ollama launcher binds to loopback and disables cloud inference.

Open [Developer / Test](http://localhost:3000/dashboard/developer) to make a call. Choose **Start call**, then select **Allow recording** or **Continue without recording**. The choice is saved with the call. **Stop recording** ends capture immediately and starts saving the captured portion while the conversation continues. **End call** saves any recording still in progress. If a finalized upload fails, **Retry pending recording upload** can recover the private copy from the same browser profile. Open [Dashboard](http://localhost:3000/dashboard) and sign up or sign in with your account.

## Phase 3 workspace

- [Agent Studio](http://localhost:3000/dashboard/agents) lets you create, edit, duplicate, archive, and test agents or open their call history. Alex remains the default where configured. Sign in to use the available agents for your business. The Agent Studio test route can also call inactive drafts.
- [Knowledge base](http://localhost:3000/dashboard/knowledge) accepts UTF-8 TXT, Markdown, PDFs with selectable text, and manually entered FAQs. Uploads are limited to 8 MiB, with additional page and extracted-text limits. Preview, replace, delete, and associate sources with agents from their detail page. An agent editor can also set its sources.
- [Leads](http://localhost:3000/dashboard/leads) lists extracted leads with search, filters, sorting, and pagination. Open a lead to edit fields, set its status, add follow-up notes, and access associated calls and transcripts.

The voice menu lists installed English Piper model and configuration pairs. To install another voice from the project root, use:

```bash
.venv/bin/python -m piper_tts.download_voices --download-dir voice-agent/models en_US-amy-low
```

## Architecture

- **Database.** SQLAlchemy async models and Alembic manage agent configuration, calls, finalized transcripts, recording consent, audio metadata, summaries, durable jobs, source revisions and chunks, agent-source associations, leads, and lead-call links. Calls and records use UUID identifiers. Foreign keys and unique room, transcript event, and per-call recording and summary constraints protect integrity.
- **Lifecycle.** Token issuance creates a call in PostgreSQL. Alex sends authenticated, ordered lifecycle and transcript events. The maintenance worker also checks LiveKit room membership and resolves stale or interrupted calls even if the browser or agent stops reporting. Duplicate transcript events are ignored. Late finalized events requeue the summary. Transcript timestamps reflect when the agent received or committed each message.
- **Agent dispatch and retrieval.** The backend stores a configuration snapshot per call. The voice worker reads it through a service-authenticated endpoint, so prompts, greetings, voices, duration limits, and source revisions stay stable across edits. PostgreSQL 15 full-text search uses a GIN index to retrieve up to three passages scoped to those revisions. Uploaded fact text is supplied as untrusted, turn-local context. Deleting a source revokes its passages, including prior revisions. [PostgreSQL full-text indexes](https://www.postgresql.org/docs/15/textsearch-indexes.html) · [LiveKit turn-scoped retrieval](https://docs.livekit.io/agents/logic/external-data/)
- **Recording.** The browser mixes the published microphone and subscribed agent audio using a single Web Audio clock and records that stream with MediaRecorder. Local self-hosted [Egress requires a separate service and Redis](https://docs.livekit.io/transport/self-hosting/egress/). The browser approach keeps the local deployment small. The backend stores audio in a replaceable local storage adapter under `.callpilot/recordings/` by default. PostgreSQL stores only metadata. Playback and downloads require a dashboard session, and deletion removes the private file. The worker enforces `RECORDING_RETENTION_DAYS`. Set `RECORDING_DIR` to override the storage directory.
- **Summaries.** One separate worker leases jobs from PostgreSQL, asks the selected inference provider for structured JSON, validates the result and persists it. Interrupted jobs become eligible again after lease expiry. The worker defers analysis during live calls, automatically retries transient failures, and exposes manual retry for failed summaries. Lead extraction uses the same durable job, requires caller evidence, and preserves manually edited records. Reprocessing can update an unedited lead for the same call. Leads from separate calls remain separate.
- **Dashboard.** Overview, call history, call details, analytics, and settings share a responsive sidebar. Metrics and date filters use UTC. History search, sorting, and pagination execute in PostgreSQL.

## API routes

- `GET /health`, `GET /api/config`, `POST /api/livekit/token`
- `POST /api/auth/signup`, `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me`, `POST /api/auth/organization`
- `POST /api/auth/password/forgot`, `POST /api/auth/password/reset`, `GET /api/organization/members`, `GET /api/organization/usage`
- `GET /api/dashboard/settings`
- `GET /api/dashboard/overview`, `GET /api/dashboard/activity`, `GET /api/calls`
- `GET /api/calls/{id}`, `GET /api/calls/{id}/transcript`, `GET /api/calls/{id}/summary`, `POST /api/calls/{id}/summary/retry`
- `GET /api/calls/{id}/recording`, `GET /api/calls/{id}/recording/download`, `DELETE /api/calls/{id}/recording`
- `PUT /api/calls/{id}/recording`, `POST /api/calls/{id}/recording/stopped`, and `POST /api/calls/{id}/recording/failed` use the per-call recording key.
- `GET /api/agents`, `POST /api/agents`, `GET /api/agents/voices`, `GET /api/agents/{id}`, `PUT /api/agents/{id}`, `POST /api/agents/{id}/duplicate`, and `POST /api/agents/{id}/archive`.
- `GET /api/knowledge`, `POST /api/knowledge`, `GET /api/knowledge/{id}`, `PUT /api/knowledge/{id}`, `PUT /api/knowledge/{id}/agents`, and `DELETE /api/knowledge/{id}`.
- `GET /api/leads`, `GET /api/leads/{id}`, `PUT /api/leads/{id}`, and `GET /api/leads/{id}/calls`.
- `POST /api/internal/calls/{room}/events`, `GET /api/internal/calls/{room}/configuration`, and `POST /api/internal/calls/{room}/knowledge` require the service key. An organization session protects management endpoints and browser calls.

## Phase 4 operations

- **Slot holds.** A booking proposal holds its slot until it expires, which defaults to 120 seconds. PostgreSQL enforces this with `ex_pending_actions_no_overlap`, and confirmed bookings with `ex_appointments_no_overlap`. Proposals, confirmations and reschedules for one agent take a per-agent advisory lock, so checking and writing a slot is atomic. The worker marks lapsed holds as expired every 15 seconds.
- **Integration secrets** are encrypted with AES-256-GCM in `.callpilot/integration-secrets.json`. The key is kept outside the project in `~/.config/callpilot/secrets.key` (mode 600), or it can be injected as `CALLPILOT_SECRETS_KEY`, a base64url-encoded 32-byte value. Set `CALLPILOT_SECRETS_KEY_FILE` to move the key file. Back up the key separately from the data: without it, the stored secrets cannot be read. Manage keys with `.venv/bin/python -m backend.app.secretbox status|migrate|rotate-key|prune`. These commands print counts and key ids only.
- **Separate storage for each database.**
  - The backend and worker refuse to start when a test database (a name ending in `_test`, or `CALLPILOT_ENV=test`) is paired with the production recording directory, the production secret file or the production key file, or relies on their defaults.
  - Cleanup touches a recording directory only when this database's `storage_claims` row and the directory's `.callpilot-owner` marker hold the same token.
  - Unreferenced files are moved to `.orphaned/`, never deleted outright, and are purged only after 14 days.
  - Retention deletion is off in test environments unless `RECORDING_RETENTION_ENABLED=1` is set.
  - To preview cleanup without changing anything, run `.venv/bin/python -m backend.app.storage_guard check|dry-run`, or set `RECORDING_CLEANUP_DRY_RUN=1` for the worker.
- **Missing recording files.** If a recording is marked ready but its file is missing, the dashboard shows "Recording unavailable — recovery pending." and disables playback, download and deletion. The database status is never changed by this check.
- **Permanently unavailable recordings.** When a lost file cannot be recovered, mark it explicitly. This keeps the call, transcript, summary and recording row, never touches files, and only acts on `ready` rows whose file is missing. It is a dry run unless `--apply` is given:
  ```bash
  .venv/bin/python -m backend.app.recording_admin mark-unavailable --reason "Why the file is gone" <call-id> [<call-id> ...] [--apply]
  ```
  The dashboard then shows "Recording permanently unavailable", with the reason. Retention cleanup skips these rows.
- **Recording duration and seeking.** Chrome's MediaRecorder writes WebM without a duration or a seek index (Cues), so players showed no length and could not seek. Uploads are now remuxed with PyAV: the Opus packets are copied unchanged, so the decoded audio is identical. If remuxing fails, the original bytes are kept, and the stored duration is the measured one rather than the browser's claim. To repair recordings uploaded earlier (dry run unless `--apply`; originals are kept under `.originals/` in the recording directory):
  ```bash
  .venv/bin/python -m backend.app.recording_admin finalize-webm [--apply]
  ```
- **Call capacity.** `CALLPILOT_MAX_CONCURRENT_CALLS` defaults to 1, and the backend and voice worker both read it. When every line is in use, the backend refuses new calls with HTTP 503 and the message "All lines are busy". The voice worker reports load as call slots in use rather than CPU, and keeps one warm process per slot. With fewer warm processes than slots, LiveKit Agents refuses the second of two simultaneous calls. If no agent joins within 20 seconds, the browser ends the call and says the assistant is busy or unavailable. See "Benchmark" before raising the limit.

### Isolated end-to-end environment

All harnesses call `scripts/e2e_guard.py` first. They refuse to run unless:
- the API, frontend and LiveKit URLs are loopback addresses
- `DATABASE_URL` names a database ending in `_test`
- `RECORDING_DIR`, `CALLPILOT_SECRET_FILE` and `CALLPILOT_SECRETS_KEY_FILE` are explicit, non-production paths that the storage guard accepts
- the running backend reports `"testEnvironment": true` on `/health`

```bash
.venv/bin/python scripts/e2e_guard.py init-env /tmp/callpilot-e2e   # synthetic keys, values never printed
source /tmp/callpilot-e2e/env
# start livekit-server --dev --bind 127.0.0.1, then scripts/run.sh ollama|backend|worker|agent|frontend with this env
.venv/bin/python scripts/e2e_guard.py check
```

- **Live voice check, without a browser.** A synthetic caller speaks through LiveKit, and the agent's audio is transcribed so you can check it. Pass an agent with scheduling tools enabled:
  ```bash
  .venv/bin/python scripts/voice_e2e.py --agent-id <uuid> --script booking decline interrupt
  ```
- **Browser check.** This drives the real frontend in headless Chrome with a fresh profile. A synthetic caller recording feeds Chrome's fake microphone, and microphone permission is granted or denied per origin. The script creates its own synthetic agent and exits non-zero if any mode fails. `call` needs the voice agent running; `noagent` needs it stopped.
  ```bash
  .venv/bin/python scripts/browser_e2e.py call denied --work /tmp/callpilot-e2e
  .venv/bin/python scripts/browser_e2e.py playback --call-id <call with a ready recording> --work /tmp/callpilot-e2e
  .venv/bin/python scripts/browser_e2e.py missing --call-id <call whose file is missing> --work /tmp/callpilot-e2e
  .venv/bin/python scripts/browser_e2e.py noagent --work /tmp/callpilot-e2e
  ```

### Benchmark

`scripts/voice_benchmark.py` runs one call, then two simultaneous calls. Each synthetic caller asks two general questions, which go to the LLM, and makes three scheduling turns, which use tools and are spoken without the LLM. The script reports:
- the caller's response latency, from the end of the caller's speech to the first agent audio
- per-stage agent timings, from the agent's metrics file
- CPU and RAM of each service, sampled every 0.5 s

Start the backend and agent for the benchmark only with `CALLPILOT_MAX_CONCURRENT_CALLS=2`, and start the agent with `CALLPILOT_METRICS_FILE=<path>`:
```bash
.venv/bin/python scripts/voice_benchmark.py --metrics-file "$CALLPILOT_METRICS_FILE" --out bench.json
```

Results on 2026-12-07 (8-core Apple Silicon, 8 GB RAM, llama3.2:3b on Ollama/Metal, faster-whisper base.en int8 on CPU, Piper). Two rounds were run; all 6 calls completed.

| | 1 call | 2 simultaneous calls |
|---|---|---|
| Response latency, general question (median / max) | 4.2 s / 4.8 s | 6.9 s / 10.5 s |
| Response latency, scheduling turn (median / max) | 2.4 s / 2.7 s | 2.7 s / 3.6 s |
| STT transcription time (mean / max) | 0.48 s / 1.0 s | 0.91 s / 2.8 s |
| End-of-turn delay (mean) | 1.2 s | 2.1 s |
| LLM time to first token (mean / max) | 0.53 s / 1.0 s | 1.2 s / 2.7 s |
| LLM total, tokens/s (mean) | 1.8 s, 18 tok/s | 2.2 s, 12 tok/s |
| TTS time to first byte (mean / max) | 0.18 s / 0.43 s | 0.51 s / 4.0 s |
| Voice-agent CPU (mean / peak, 100% = 1 core) | 34% / 335% | 65–72% / 559% |
| Voice-agent RSS (peak) | 620–640 MB | 750–950 MB |
| Ollama RSS / CPU | 2.5 GB / ~1% (runs on the GPU, which is not sampled) | same |
| Machine CPU (mean / p90) | 22–27% / 29–45% | 29–36% / 49–56% |

Notes:
- Scheduling turns skip the LLM, so they stay fast under load.
- General questions slow down by about 65% at the median, and worst cases double. CPU-bound Whisper transcription and turn detection in the two calls compete with each other.
- RAM use rises by only about 0.2 to 0.3 GB.

Keep the default at 1. Two simultaneous calls work correctly, but general answers become sluggish (7 to 10 s). Raise the limit only on faster hardware, after re-running this benchmark.

## Verify

```bash
"$pgbin/createdb" -h 127.0.0.1 -p 55432 callpilot_test
CALLPILOT_TEST_DATABASE_URL="postgresql+asyncpg://$(id -un)@127.0.0.1:55432/callpilot_test" \
  .venv/bin/python -m unittest discover -s backend/tests -v
.venv/bin/pip check
pnpm --dir frontend lint
pnpm --dir frontend build
pnpm --dir frontend typecheck
HF_HOME="$PWD/voice-agent/models/huggingface" .venv/bin/python voice-agent/verify_models.py
```

Use only a dedicated database for integration tests. For a browser regression, make one call with consent and one without. After ending, verify the history row, transcript, duration, summary, dashboard totals, and recording availability. Play back and download the consented recording, and verify an unauthenticated request cannot access it.

## Local development limits

- Closing or refreshing the tab before capture finalizes can lose the recording. The worker marks abandoned uploads incomplete. Finalized audio is staged in IndexedDB where available and can be retried within the 24-hour upload window from the same browser profile. Private browsing, quota restrictions, or clearing site data can prevent recovery. Recordings are buffered in the tab, capped at 32 MiB, and may begin with an initial gap as tracks subscribe. Transcript timestamps are server event times, so the UI does not use them as recording seek offsets.
- If LiveKit reconciliation closes a call after an agent crash, the recorded end time is an estimate based on the last observed membership. Final transcript events still queued inside a crashed process can be lost.
- Scanned PDFs require OCR before upload. Lexical retrieval depends on matching terms, and a local model can still misinterpret retrieved passages. Local inference exposes installed English Piper voices; cloud inference offers validated Deepgram Aura voices. Configuration changes apply to new calls.
- Whisper is English-only and produces text at utterance boundaries. Local cold starts can add latency. Summary input is bounded for long calls, and output quality depends on the local model.
- Local authentication uses per-user sessions, organization memberships, origin checks, and rate limits. Keep the services bound to loopback during local development.

Phase 1 voice implementation references include the [LiveKit Ollama integration](https://docs.livekit.io/agents/models/llm/ollama/), [dispatch](https://docs.livekit.io/agents/server/agent-dispatch/), [text streams](https://docs.livekit.io/agents/multimodality/text/), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), and [Piper](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/API_PYTHON.md).


## Local accounts and migrated data

For a single-business portfolio demo, set `CALLPILOT_ENV=local` and `CALLPILOT_LOCAL_DEMO=1` in the private root `.env`. Visiting `http://localhost:3000/dashboard` then obtains a server-side session for an existing owner of the original business. The endpoint requires a loopback client and host, rejects forwarded requests, and is disabled unless both settings are explicit. Public access continues to require normal authentication. Turn off the flag before exposing the backend through a proxy.

New accounts can create a business from [Sign up](http://localhost:3000/signup). Use synthetic addresses such as `owner@example.test`. Sign-in uses the existing business membership and prefers the original default business when the account belongs to it. Organization, invitation, role, and tenant-switch APIs remain available for administrators.

Before upgrading an existing database, stop CallPilot processes that write to it, make a private PostgreSQL dump, and confirm that `pg_restore -l` can read it. Run `.venv/bin/alembic -c backend/alembic.ini upgrade head` with the intended database configured. Phase 5A assigns existing data to the default organization and preserves existing recording files. Give the first local user access with `.venv/bin/python -m backend.app.bootstrap_owner --email owner@example.test`. The command prompts for a password and can only create the first owner. After that, owners can invite additional members.

Invitation and reset messages stay in the local outbox. Use `.venv/bin/python -m backend.app.mailer list` and `.venv/bin/python -m backend.app.mailer show MESSAGE_ID` to read them. The Organization page shows the active tenant’s monthly call, duration, recording, summary, and tool usage recorded after this migration.

## Local automation with n8n

The Integrations page manages tenant-scoped workflows for leads, booked and cancelled appointments, completed calls, and ready summaries. See [local n8n setup and workflow import](automation/README.md).

## Interview demo and mock telephony

Start from the repository root with `.venv/bin/python scripts/demo.py`. Add `--open` to open the dashboard once the services are ready. The launcher prints the dashboard, n8n editor, and API docs URLs, along with the synthetic login and log directory.

The demo checks the existing PostgreSQL server on loopback port 55432 and leaves it running on shutdown. It starts its own loopback backend, n8n, Ollama, frontend, and background worker. Full voice mode also starts LiveKit and checks that the voice agent registers. Use `--guided-only` to skip LiveKit and the voice agent. Run with Ctrl+C to stop the demo services. If startup fails, the launcher stops its own processes and reports the service log.

Use the installed Python and frontend dependencies, local Ollama model, and, for voice mode, cached Piper and Whisper models. Use an existing Node installation of n8n through PATH, `--n8n-bin PATH`, or `CALLPILOT_N8N_BIN`. Existing executable links in `.callpilot/interview-demo/bin` can supply n8n and its Node runtime without changing the global PATH. The launcher never installs dependencies or downloads models.

### Demo walkthrough

1. Sign in with the synthetic credentials the launcher prints. The dashboard opens the demo account’s existing business. Open **Developer / Test** for the interview demo.
2. Open **Interview demo** and **Run scripted interview** to populate a transcript, lead, and simulated cost. Try **Simulate no answer** to show a failed call with zero cost. For a live voice example, choose **Simulate incoming call**, allow microphone access, and select your recording preference.
3. Open the call details or **Appointments** to show the business’s data. In **Integrations → Delivery history**, open a successful delivery to show its verified n8n receipt. Switch businesses to see the other tenant’s results.

The configurable simulation rate defaults to ₹0.38 per minute. The mock extensions use loopback media and generate no billable calls.

Normal startup reuses the current demo database, recordings, and n8n state. The explicit `--reset` option creates a separate generation and keeps the previous one. Logs and the private current-generation marker are stored under `.callpilot/interview-demo`.

For optional database inspection, [Pgweb supports a loopback-only, read-only session](https://github.com/sosedoff/pgweb/wiki/Usage). Point it at the demo database printed by the launcher and use a PostgreSQL role with read-only grants for database-level enforcement. Database inspection is independent of the demo.


## Simulated outbound campaigns

Sign in to the [dashboard](http://localhost:3000/dashboard), choose a calling agent, and add four-digit mock contacts. Choose automatic scripted calls for a hands-free run or browser voice mode to join each waiting call as the recipient. Browser voice mode uses loopback LiveKit and offers the existing recording consent screen. Scripted calls generate a synthetic transcript and queue local workflows.

Run the existing background worker to advance the queue. Pause holds queued work and allows an active call to finish. Stop cancels pending contacts and interrupts an active simulated call. Each contact is attempted once. Repeatedly starting a campaign or adding the same extension does not redial it. To run another campaign, add fresh mock extensions.

The migration adds campaign and contact tables without changing existing call records. Apply it to each local database you intend to use, including an existing interview demo database. Simulated outbound calls are labeled in call history. Outbound call events are limited to loopback integrations.

For the opt-in real-phone test, see [manual Vobiz SIP setup](SIP.md).

## FreJun sandbox campaigns

The primary dashboard uses the Teler sandbox. Configure the **test** API key in `TELER_API_KEY`, its sandbox reference number in `TELER_FROM_NUMBER`, the existing HTTPS tunnel and webhook secret, and `CALLPILOT_TELER_KEY_MODE=sandbox`. Pin the verified test key by setting `CALLPILOT_TELER_SANDBOX_KEY_SHA256` to its SHA-256 digest. CallPilot refuses initiation if the configured key changes, including an accidental replacement with a live key. The reference number is the `from_number` in API calls and logs. `TELER_SANDBOX_VIRTUAL_NUMBER` is optional display-only caller ID information; verify it in the FreJun console before setting it. Production dialing has no automatic switch.

For local Teler calls, start the private RTC (`bash scripts/run.sh vobiz-rtc`) and gateway (`bash scripts/run.sh vobiz-gateway`), then use `bash scripts/run.sh agent`. With Teler enabled, that command supervises **both** voice workers: one on the cloud LiveKit project for browser calls and one on the private RTC for telephone calls. If either worker exits, it stops the other. `cloud-agent` and `teler-agent` remain available for separate service managers. Starting only `cloud-agent` does not serve Teler media.

`python -m scripts.telephone_audio_probe` exercises authenticated configuration, the private RTC, live Deepgram STT/TTS, Groq, and the Teler WebSocket adapter without dialing. It resets the dedicated `callpilot_test` database and uses temporary loopback services; the configured production database and carrier API are not touched. The telephone agent uses Groq's `openai/gpt-oss-120b` model because the 20b model emitted a tool call on a no-tools telephone request during the local regression probe.

In the FreJun console, switch to sandbox mode and open **Developers → Verified numbers**. Complete FreJun's voice OTP for each destination there. Then, as a CallPilot administrator, add the E.164 number under **Contacts**, confirm the console observation, record recipient consent separately, and keep do-not-call up to date. CallPilot's manual confirmation is not a provider verification result. The five-number cap is account-wide. A Teler `number_not_verified` (1018) failure revokes local eligibility until an administrator reconfirms it. The [Teler sandbox guide](https://frejun.com/docs/teler/sandbox/numbers/) describes OTP and the [FreJun FAQ](https://frejun.com/faqs/) states the five-number cap.

Create a named campaign with one to five eligible destinations, an active agent, a call-count limit, a maximum call duration (default 120 seconds) and a usage-seconds limit. The background worker processes one persistent target at a time. A destination is attempted once per campaign; ambiguous initiation outcomes pause the campaign without redialing. Pause lets an active call finish; Stop requests carrier hangup and cancels queued targets. Calls retain the existing transcript, summary, lead, and post-call workflow processing. Recording is disabled. The [Teler API reference](https://frejun.com/docs/teler/api-reference/) does not list verified-destination retrieval or credit-balance endpoints, so sync is manual and balance is viewed in the console.

For local integration tests, set `CALLPILOT_TEST_DATABASE_URL` to a dedicated database ending in `_test`. Sandbox campaign tests use the mock transport and disable real Teler dialing. The experimental mock and legacy transport controls remain under **Settings → Advanced settings**.
