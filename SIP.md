# Manual Vobiz SIP test

Mock remains the default. SIP is a manual, one-recipient test mode for an administrator of one configured business. Each dial consumes the next queued slot. Its four-digit mock extension is a queue label. The SIP destination comes exclusively from the server allowlist. A failed or cancelled SIP attempt stays terminal. Every additional attempt requires a new queue slot and manual confirmation.

## Private environment

Fill the following in the ignored root `.env`. If you already define LiveKit variables in a service-specific environment file, use one consistent set across the backend, worker, and agent.

```dotenv
LIVEKIT_URL=ws://127.0.0.1:7880
LIVEKIT_API_KEY=
LIVEKIT_API_SECRET=
CALLPILOT_MAX_CONCURRENT_CALLS=1
CALLPILOT_SIP_ENABLED=0
CALLPILOT_SIP_NETWORK_VERIFIED=0
CALLPILOT_SIP_ORGANIZATION_ID=
VOBIZ_SIP_DOMAIN=
VOBIZ_SIP_USERNAME=
VOBIZ_SIP_PASSWORD=
VOBIZ_SIP_CALLER_ID=
VOBIZ_SIP_TEST_RECIPIENT=
VOBIZ_SIP_TRANSPORT=auto
VOBIZ_SIP_MEDIA_ENCRYPTION=disable
```

Use a private LiveKit key and a random secret of at least 32 characters. Keep the existing `DATABASE_URL` and `CALLPILOT_SERVICE_KEY`. The business UUID comes from `GET /api/auth/me` in your signed-in session. Copy the full Vobiz **outbound trunk SIP Domain**, its authentication credentials, the Vobiz-authorized E.164 caller ID, and your consenting Indian E.164 test mobile. The caller ID and recipient must differ.

## LiveKit Cloud preflight and startup

Set these in the ignored root `.env` using your LiveKit Cloud project credentials:

```dotenv
LIVEKIT_URL=wss://<project>.livekit.cloud
LIVEKIT_API_KEY=
LIVEKIT_API_SECRET=
CALLPILOT_SIP_OUTBOUND_TRUNK_ID=
CALLPILOT_SIP_ENABLED=0
CALLPILOT_SIP_NETWORK_VERIFIED=0
```

Keep the organization UUID, one concurrent call, authorized `VOBIZ_SIP_CALLER_ID`, and distinct `VOBIZ_SIP_TEST_RECIPIENT`. Cloud uses the stored outbound trunk’s Vobiz address, credentials, transport and media settings. The local Vobiz domain, username, password, transport and encryption variables are for self-hosted mode.

Run `bash scripts/run.sh sip-cloud-check` from the repo root. It authenticates to Cloud and requires the configured trunk to have a Vobiz address, the configured caller ID, and `destination_country=IN` (case-insensitive). The backend repeats this check before any manual dial. Cloud requires neither local Redis nor the local SIP bridge.

Start the local services in separate terminals, skipping any already running with the correct configuration:

```sh
bash scripts/run.sh ollama
bash scripts/run.sh backend
bash scripts/run.sh worker
bash scripts/run.sh agent
bash scripts/run.sh frontend
```

Look for `registered worker` in the agent log. Keep PostgreSQL and any n8n workflows on their existing local setup. Restart backend, worker, and agent after changing LiveKit credentials.

### Before a Cloud SIP call

1. Edit the **existing** outbound trunk and set Destination Country to India (`destination_country=IN`). If the dashboard lacks the field, use `UpdateSIPOutboundTrunk` with an update containing only `destination_country: "IN"`. Rerun the read-only preflight. [LiveKit SIP API](https://docs.livekit.io/reference/telephony/sip-api/)
2. Confirm with LiveKit Support that the project is pinned to India only for outbound SIP and WebRTC, including fallback. Destination country alone allows fallback to another region. LiveKit documents project region pinning on Scale and higher. Keep SIP disabled if India-only routing is unavailable on the current plan. [Telephony region pinning](https://docs.livekit.io/telephony/features/region-pinning/) · [Project region pinning](https://docs.livekit.io/deploy/admin/regions/region-pinning/)
3. Confirm with Vobiz that the trial trunk can call the test mobile with the configured caller ID and provider-approved India signaling and media. Confirm the local agent connects from India. After confirming these prerequisites, set both SIP flags to `1` and restart the backend. Use **Check SIP readiness** before manually starting one call. Verify both audio directions and the transcript during the separately authorized call. [Vobiz India requirements](https://docs.livekit.io/telephony/start/providers/vobiz/)

## Local preflight

The current Mac has native Redis 8.12.1 and LiveKit Server 1.13.11. The official LiveKit SIP bridge v1.27.0 was built from tag commit `c071285d0421a1fb27bd827965ea92b9a812f375` for macOS ARM64 and installed at `.callpilot/sip-local/bin/livekit-sip`. Homebrew supplied the native audio libraries. The version-pinned build used a checksum-verified ARM64 Go 1.26.8 toolchain without replacing system Go. [LiveKit SIP native prerequisites](https://github.com/livekit/sip#running-natively)

From the repo root, start and verify the dedicated loopback stack with:

```sh
sh scripts/sip-local.sh up
```

It checks Redis PING, authenticated LiveKit SIP control, and a no-call SIP OPTIONS exchange on UDP 5060. It refuses occupied ports and stops only its own processes on Ctrl+C. The preflight forces real-call flags off and uses temporary credentials if the existing LiveKit secret is too short. Redis is non-persistent. LiveKit and the bridge use the same Redis instance. The bridge HTTP health port is disabled because the upstream listener binds to every interface.

For an independently approved private provider setup, stop the loopback preflight, set consistent private credentials in `.env`, and start each service in a separate terminal:

```sh
sh scripts/sip-local.sh redis
sh scripts/sip-local.sh livekit
CALLPILOT_SIP_BRIDGE_CONFIG=/absolute/path/to/private-sip.yaml sh scripts/sip-local.sh bridge
bash scripts/run.sh ollama
bash scripts/run.sh backend
bash scripts/run.sh worker
bash scripts/run.sh agent
bash scripts/run.sh frontend
```

Use an existing Redis on port 6379 only if it is dedicated to this LiveKit stack and both LiveKit processes share it. Use the existing cached Ollama, Whisper, Piper, and VAD assets.

## Before a self-hosted SIP call

1. Ask Vobiz to confirm that the trial trunk may originate calls to your test mobile and that the trial DID is authorized as SIP caller ID on **that outbound trunk**. Outbound-only trial status and successful trunk creation do not establish authorization. Confirm which transport and media encryption settings the trunk requires. Use `VOBIZ_SIP_TRANSPORT=tls` and `VOBIZ_SIP_MEDIA_ENCRYPTION=require` if Vobiz confirms secure trunking. Defaults are `auto` and `disable`. [LiveKit Vobiz guide](https://docs.livekit.io/telephony/start/providers/vobiz/) · [Vobiz trial FAQ](https://www.vobiz.ai/faqs/)
2. Verify an approved India-based signaling and media path with Vobiz. LiveKit documents SIP signaling on port 5060 and an RTP/UDP range (the sample preflight uses 10000–10100). Confirm the bridge’s advertised address, return signaling, and both RTP directions. A laptop behind NAT or CGNAT and a loopback bridge are not a verified provider path. Keep Redis, the LiveKit control API, browser dashboard, and internal worker routes private. Use a provider-approved private or access-restricted path. [LiveKit self-hosted SIP networking](https://docs.livekit.io/transport/self-hosting/sip-server/) · [Vobiz India requirements](https://docs.livekit.io/telephony/start/providers/vobiz/)
3. After clearing both checks, start the bridge using `CALLPILOT_SIP_BRIDGE_CONFIG=/absolute/path/to/private-sip.yaml sh scripts/sip-local.sh bridge`. The approved configuration must retain the shared Redis and loopback LiveKit settings and make SIP OPTIONS reachable on loopback UDP 5060. Set `CALLPILOT_SIP_ENABLED=1` and `CALLPILOT_SIP_NETWORK_VERIFIED=1`, and restart the backend. Sign in as a business admin, add a four-digit queue label, and select **SIP test · real call**. Select the voice agent, use **Check SIP readiness**, then explicitly confirm and click **Start Calling**. Readiness checks a SIP OPTIONS response on loopback UDP 5060 and the authenticated LiveKit control API. It cannot verify trial permissions or two-way RTP.
4. Answer your test mobile, listen for the greeting, speak, and verify you can both hear the reply and see the transcript afterward. Hang up on the phone or in the dashboard. The provider leg has a 25-second ring timeout and a 120-second maximum. The UI and outbox retain the terminal result.

Live SIP audio recording is disabled. The existing consent and recording controls still apply to Browser Test. SIP needs a separate telephone consent and audio capture flow before recording can be enabled. Two-way phone audio remains unverified until the manual check above passes.
