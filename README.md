# Cubiczan VoiceDesk

**Governed Operations & Finance Voice AI Agent** built on **Twilio ConversationRelay** for the [Twilio Voice AI Hackathon](https://twilio.devpost.com/) (Track 1: *The Voice AI Agent*).

Cubiczan VoiceDesk is a real-time phone hotline for regulated operations—Corporate Finance, Supply Chain, and Critical Minerals field teams. Callers can dial in (or receive an outbound call) to:

1. **Report & Dispatch Field / Supply-Chain Incidents** — automatic severity triage (`CRITICAL` -> 1h SLA, `HIGH` -> 4h SLA, `MEDIUM` -> 12h SLA, `LOW` -> 24h SLA) and structured dispatch ticket creation.
2. **Run Deterministic AP / Invoice Approval & Compliance Checks** — enforces sanctions screening (`FIN-SANCTIONS-001`), vendor allowlist checks (`FIN-ALLOWLIST-003`), and a $25,000 dual-approval gate (`FIN-DUAL-004`) without ever hallucinating an approval.
3. **Schedule Operations Reviews or Warm-Transfer to a Human Specialist** — emits official ConversationRelay `end` frames with structured `handoffData` consumed by `<Connect action="/twiml/action">`.

Every action is sealed into a **tamper-evident SHA-256 hash-chained SQLite audit ledger** verifiable in one click or via `GET /api/audit/verify`.

---

## Architecture

```text
Caller (PSTN / Mobile)
   │
   ▼
Twilio Programmable Voice ── POST /twiml/inbound ──▶ FastAPI Server
   │                                                    │
   │  <Response><Connect action="/twiml/action">        │
   │    <ConversationRelay url="wss://.../ws/..." />    │
   │  </Connect></Response>                             │
   ▼                                                    ▼
Twilio ConversationRelay ◀═══ WebSocket JSON ═══▶ ConversationRelaySession
  (STT + TTS + Barge-In)   setup / prompt /         │  • Token streaming (text)
                           interrupt / dtmf /       │  • Barge-in cancellation
                           text / end               │  • Pluggable LLM (mock/OpenAI/
                                                    │    Anthropic/Gemini/Bedrock)
                                                    ▼
                                          Deterministic Governance Gate
                                          (APPROVED | REQUIRES_DUAL_SIGNOFF | BLOCKED_POLICY)
                                                    │
                                                    ▼
                                          SQLite + SHA-256 Hash-Chained Audit Ledger
                                                    │
                                                    ▼
                                          Live Ops & Judge Dashboard (SSE + WS Simulator)
```

---

## Live Deployment (AWS)

Cubiczan VoiceDesk is deployed on Cubiczan LLC's AWS EC2 server `cubiczan-ops-vps` (account `268874114756`, `us-east-1`) as a Docker Compose stack: the FastAPI app container plus **Caddy 2**, which terminates TLS with an automatic Let's Encrypt certificate and proxies WebSocket (`wss://`) upgrades.

| Purpose | URL |
| --- | --- |
| Live Ops & Judge Dashboard | https://3-223-247-106.sslip.io/ |
| Twilio Voice webhook (**A call comes in**, `HTTP POST`) | `https://3-223-247-106.sslip.io/twiml/inbound` |
| ConversationRelay WebSocket | `wss://3-223-247-106.sslip.io/ws/conversation-relay` |
| `<Connect action>` callback | `https://3-223-247-106.sslip.io/twiml/action` |
| Health | https://3-223-247-106.sslip.io/api/health |
| Audit chain verification | https://3-223-247-106.sslip.io/api/audit/verify |

The deployment runs `LLM_PROVIDER=mock` (deterministic, zero-cost, always available) and `TWILIO_VALIDATE_SIGNATURE=false` so the TwiML endpoint and judge dashboard work immediately.

### Enabling Twilio signature validation

On the server, edit `/opt/voicedesk/deploy/voicedesk.env` (mode 600, not committed):

```env
TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_AUTH_TOKEN=<your Twilio Auth Token>
TWILIO_VALIDATE_SIGNATURE=true
```

Then restart the app: `cd /opt/voicedesk && sudo docker compose up -d voicedesk`. With validation on, requests to `/twiml/inbound` without a valid `X-Twilio-Signature` header are rejected with `403`. Keep `PUBLIC_BASE_URL=https://3-223-247-106.sslip.io` so the TwiML always advertises the `wss://` URL.

### Operating the deployment

```bash
cd /opt/voicedesk
sudo docker compose ps                  # status
sudo docker compose logs -f voicedesk   # app logs
sudo docker compose restart             # restart app + Caddy

# Update to the latest main:
git pull && sudo docker compose up -d --build
```

The SQLite database (calls, tickets, audit ledger) lives in the Docker volume `voicedesk_voicedesk-data`; Caddy's certificates live in `voicedesk_caddy-data` and renew automatically. The Caddy config is `deploy/Caddyfile`.

---

## Quickstart (Zero-Cost Local Mode)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

# Run the server (defaults to LLM_PROVIDER=mock at $0 cost)
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Open **`http://localhost:8000`** to access the **Live Ops & Judge Dashboard**, where you can:
- Connect the built-in **Judge ConversationRelay Simulator** directly to `/ws/conversation-relay`
- Run 1-click demo scenarios (Critical Mine Fault, $18K Auto-Approve, $42K Dual-Signoff, Sanctioned Vendor Block, Barge-In Interrupt, DTMF `0` Escalation)
- Inspect live transcripts, dispatch tickets, TwiML XML, and verify the SHA-256 audit hash chain.

### Run Tests

```bash
pytest -v
```

---

## Wiring a Live Twilio Phone Number

1. Expose the app over HTTPS (e.g., `ngrok http 8000`, Fly.io, Render, or AWS EC2 with TLS).
2. Update `.env`:
   ```env
   PUBLIC_BASE_URL=https://your-public-domain.example.com
   TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   TWILIO_AUTH_TOKEN=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   TWILIO_PHONE_NUMBER=+1XXXXXXXXXX
   TWILIO_VALIDATE_SIGNATURE=true
   # Optional: switch LLM_PROVIDER to openai (or Bedrock/OpenRouter), anthropic, or gemini
   LLM_PROVIDER=openai
   OPENAI_API_KEY=sk-...
   ```
3. In the **Twilio Console** -> **Phone Numbers** -> **Manage** -> **Active Numbers** -> select your number:
   - Under **Voice Configuration** -> **A call comes in**: set **Webhook** to `https://your-public-domain.example.com/twiml/inbound` (`HTTP POST`).
4. Dial your Twilio number—or trigger an outbound call via `POST /api/calls/outbound`.

---

## Docker Deploy

```bash
docker build -t cubiczan-voicedesk .
docker run -p 8000:8000 --env-file .env cubiczan-voicedesk
```

## License

MIT License — Copyright (c) 2026 Cubiczan LLC.
