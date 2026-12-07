# Local n8n workflows

Run the CallPilot backend and background worker with the same database and private integration secret store. Back up an existing database before running `.venv/bin/alembic -c backend/alembic.ini upgrade head`. Phase 5B adds nullable workflow metadata to integrations and deliveries.

Start n8n with `docker compose -f automation/compose.yaml up -d`. If n8n is already installed under Node, run `sh automation/start-node.sh` (or set `CALLPILOT_N8N_BIN` to its executable). Set `CALLPILOT_N8N_RECEIVER_ORIGIN=http://127.0.0.1:8000` in CallPilot for Node mode. The editor is at [localhost:5678](http://localhost:5678). Use a synthetic local owner account. The local operator imports workflows into n8n. CallPilot organization admins manage their own workflow settings and see their own delivery history from CallPilot. The n8n editor is shared operator infrastructure and should stay private to the operator.

1. In CallPilot, open **Integrations → Local n8n workflows**. Choose a template and create the workflow. New workflows start paused.
2. Download the workflow JSON, import it in n8n, and publish it. Each import has a unique production webhook URL and carries no signing credentials.
3. Resume the workflow in CallPilot and select **Send test**. Open the delivery details to see the mock destination, receipt, n8n execution ID, and attempt history.

- **Lead captured** and **Summary ready** write to the mock CRM.
- **Appointment booked**, **Appointment cancelled**, and **Call completed** write to mock notifications.
- **Call completed** only processes successful calls. Existing generic webhooks subscribed to `call.ended` continue receiving all terminal statuses.

The mock destinations write one receipt per delivery in PostgreSQL. n8n forwards the original request bytes to the local verifier and waits for its response. HMAC, timestamp, event, destination and idempotency checks run before any receipt is written. A lost response can trigger another n8n execution and still produces one receipt. CallPilot remains the source of truth for delivery history and retries. n8n execution payload retention is disabled in the supplied configuration.

For Docker Desktop, workflows call `http://host.docker.internal:8000` by default. To use a different local backend port or run n8n directly with Node, set `CALLPILOT_N8N_RECEIVER_ORIGIN` before downloading the template. For Node on the same host, use `http://127.0.0.1:8000`. To publish n8n on another local port, set `CALLPILOT_N8N_PORT` for Compose and `CALLPILOT_N8N_ORIGIN` for CallPilot before creating workflows. Existing workflows retain the origin used at creation. `CALLPILOT_N8N_IMAGE` can pin an official image compatible with the local Docker engine.

Keep all credentials, data, and workflow destinations local. The Compose configuration binds the editor to loopback and limits available nodes to the two required by the templates. See the [official n8n Docker setup](https://docs.n8n.io/hosting/installation/docker/) for supported Docker environments.

The [interview demo launcher](../README.md#interview-demo-and-mock-telephony) starts a separate Node-based n8n instance with the demo's existing local workflows. It prints the editor URL after verifying readiness.
