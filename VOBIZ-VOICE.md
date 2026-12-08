# Direct Vobiz Voice API test

This is an alternative to the LiveKit SIP trunk. Vobiz makes the carrier call and connects only to the dedicated gateway. The gateway converts phone μ-law to PCM and joins a **dedicated loopback-only LiveKit node** for the existing CallPilot Cloud-inference agent. The main backend, browser LiveKit project, worker, PostgreSQL and n8n retain their existing configuration. Direct Voice needs neither a SIP bridge nor Redis.

## Before enabling

1. Confirm with Vobiz that your trial Voice API account can originate to the configured personal test mobile with the existing caller ID. A successful number listing confirms API access and number inventory.
2. Have Vobiz confirm the India route and permitted processing path. The dedicated RTC node prevents LiveKit Cloud region fallback. Deepgram uses the India endpoint. Confirm whether Groq processing of transcribed text is acceptable for this test. [Deepgram regional endpoints](https://developers.deepgram.com/trust-security/your-data) · [Groq data location](https://console.groq.com/docs/your-data)
3. Use one existing, approved India HTTPS reverse proxy with a dedicated DNS hostname and TLS certificate. It must forward WebSocket upgrades and route only `/vobiz/` to the gateway. If the proxy is on a separate India host, use a private tunnel to reach the gateway's loopback port on the CallPilot machine, and confirm both ends and the media path are approved for India. Keep the main API, private RTC TCP/UDP ports, and PostgreSQL outside the public proxy. Disable gateway access logs and URL logging on this virtual host because callback and media paths contain short-lived, call-specific credentials. If Vobiz provides stable webhook and media source ranges, restrict the virtual host to those ranges.

For example, on the same India host with an existing Caddy instance and an approved domain, use a virtual host equivalent to:

```caddyfile
voice.example.com {
    handle /vobiz/* {
        reverse_proxy 127.0.0.1:8910
    }
    handle {
        respond 404
    }
}
```

For a separate reverse proxy, the upstream above is its private tunnel's local forwarding address. Preserve the original path on both HTTP and WebSocket requests.

## Configuration and the single test

Set these in the private root `.env`:

```dotenv
CALLPILOT_VOBIZ_VOICE_ENABLED=0
CALLPILOT_VOBIZ_VOICE_NETWORK_VERIFIED=0
CALLPILOT_VOBIZ_VOICE_ORGANIZATION_ID=<existing business UUID>
VOBIZ_AUTH_ID=<existing Voice API account ID>
VOBIZ_AUTH_TOKEN=<existing Voice API token>
VOBIZ_VOICE_PUBLIC_URL=https://voice.example.com
VOBIZ_VOICE_CALLBACK_SECRET=<independent random secret>
VOBIZ_VOICE_LIVEKIT_URL=ws://127.0.0.1:17901
VOBIZ_VOICE_LIVEKIT_API_KEY=<new private key identifier>
VOBIZ_VOICE_LIVEKIT_API_SECRET=<independent random secret>
CALLPILOT_MAX_CONCURRENT_CALLS=1
CALLPILOT_INFERENCE_MODE=cloud
CALLPILOT_SIP_ENABLED=0
CALLPILOT_SIP_NETWORK_VERIFIED=0
```

Generate each secret independently with `openssl rand -hex 32`. Keep the existing `VOBIZ_SIP_CALLER_ID`, `VOBIZ_SIP_TEST_RECIPIENT`, local `DATABASE_URL`, `CALLPILOT_SERVICE_KEY`, and Deepgram/Groq credentials. The main browser agent keeps its existing `LIVEKIT_*` values. The RTC node, gateway, and dedicated agent can run for connectivity checks with both Voice flags set to `0`. An ngrok tunnel can verify HTTPS and WebSocket connectivity to the gateway during this stage. Limit forwarding to `/vobiz/` and disable traffic inspection. Tunnel connectivity does not establish the approved India routing or the provider's trial dialing authorization. Set both Voice flags to `1` only after those requirements are satisfied. The SIP flags stay off.

Run these in separate terminals on the CallPilot machine:

```sh
bash scripts/run.sh vobiz-rtc
bash scripts/run.sh vobiz-gateway
bash scripts/run.sh vobiz-agent
```

The voice worker should log `registered worker` against the dedicated loopback node. Reload the main backend and worker to pick up the configuration, and build or reload the frontend so it offers **Vobiz Voice API · real call**. The gateway uses Python 3.12's μ-law codec and the installed CallPilot requirements. Take care to preserve the existing frontend origin and bind address on restart.

At the dashboard, stop any existing campaign, add one four-digit queue label, select **Vobiz Voice API · real call**, choose the agent, and use **Check Voice API readiness**. Readiness checks the private gateway, database, and RTC, with the route and authorization checks handled above. Confirm the checkbox and click **Start Calling** once. The server takes the destination exclusively from `VOBIZ_SIP_TEST_RECIPIENT`.

After the greeting, the dedicated agent handles up to three caller-and-agent exchanges. It closes the room after the third reply. The controller places one REST request, with a 25-second ring limit and a 45-second carrier cap. XML also limits streaming to 45 seconds, with zero reconnects and no recording. A lost response remains uncertain during the cleanup window. Inspect the Vobiz call log before any new test if the result is ambiguous. The signed answer, ring and hangup URLs are scoped to the call and action. The media URL has its own signature and only one matching carrier stream may claim it. [Vobiz outbound API](https://www.vobiz.ai/docs/call/make-call) · [Vobiz Stream reference](https://www.vobiz.ai/docs/xml/stream)
