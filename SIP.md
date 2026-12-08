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

## Local preflight

The current Mac has ARM64 hardware and LiveKit Server 1.13.11. Native Redis and a compatible LiveKit SIP bridge are prerequisites. The detected Go toolchain is 1.17.2 for amd64. If compiling, check the selected SIP release's `go.mod` and use a supported native ARM64 Go toolchain plus pkg-config, Opus, opusfile and libsoxr. Use `CALLPILOT_SIP_BIN=/absolute/path/to/sip` if your installed bridge has a different name. [LiveKit SIP native prerequisites](https://github.com/livekit/sip#running-natively)

From the repo root, run each command in a separate terminal after those binaries are available. Keep both SIP flags set to zero for this loopback preflight.

```sh
sh scripts/sip-local.sh redis
sh scripts/sip-local.sh livekit
sh scripts/sip-local.sh bridge
bash scripts/run.sh ollama
bash scripts/run.sh backend
bash scripts/run.sh worker
bash scripts/run.sh agent
bash scripts/run.sh frontend
```

Redis is a local non-persistent preflight instance. Use an existing Redis on port 6379 only if it is dedicated to this LiveKit stack and both LiveKit processes share it. The helper binds the LiveKit API and SIP listener to loopback. It does not make Vobiz reachable from this machine. Use the existing cached Ollama, Whisper, Piper, and VAD assets.

## Before your first real call

1. Ask Vobiz to confirm that the trial trunk may originate calls to your test mobile and that the trial DID is authorized as SIP caller ID on **that outbound trunk**. Outbound-only trial status and successful trunk creation do not establish authorization. Confirm which transport and media encryption settings the trunk requires. Use `VOBIZ_SIP_TRANSPORT=tls` and `VOBIZ_SIP_MEDIA_ENCRYPTION=require` if Vobiz confirms secure trunking. Defaults are `auto` and `disable`. [LiveKit Vobiz guide](https://docs.livekit.io/telephony/start/providers/vobiz/) · [Vobiz trial FAQ](https://www.vobiz.ai/faqs/)
2. Verify an approved India-based signaling and media path with Vobiz. LiveKit documents SIP signaling on port 5060 and an RTP/UDP range (the sample preflight uses 10000–10100). Confirm the bridge’s advertised address, return signaling, and both RTP directions. A laptop behind NAT or CGNAT and a loopback bridge are not a verified provider path. Keep Redis, the LiveKit control API, browser dashboard, and internal worker routes private. Use a provider-approved private or access-restricted path. [LiveKit self-hosted SIP networking](https://docs.livekit.io/transport/self-hosting/sip-server/) · [Vobiz India requirements](https://docs.livekit.io/telephony/start/providers/vobiz/)
3. After clearing both checks, start the bridge using `CALLPILOT_SIP_BRIDGE_CONFIG=/absolute/path/to/private-sip.yaml sh scripts/sip-local.sh bridge`. The approved configuration must retain the shared Redis and loopback LiveKit settings and make its health listener available on loopback port 8099. Set `CALLPILOT_SIP_ENABLED=1` and `CALLPILOT_SIP_NETWORK_VERIFIED=1`, and restart the backend. Sign in as a business admin, add a four-digit queue label, and select **SIP test · real call**. Select the voice agent, use **Check SIP readiness**, then explicitly confirm and click **Start Calling**. Readiness checks the local bridge listener and LiveKit control API. It cannot verify trial permissions or two-way RTP.
4. Answer your test mobile, listen for the greeting, speak, and verify you can both hear the reply and see the transcript afterward. Hang up on the phone or in the dashboard. The provider leg has a 25-second ring timeout and a 120-second maximum. The UI and outbox retain the terminal result.

Live SIP audio recording is disabled. The existing consent and recording controls still apply to Browser Test. SIP needs a separate telephone consent and audio capture flow before recording can be enabled. Two-way phone audio remains unverified until the manual check above passes.
