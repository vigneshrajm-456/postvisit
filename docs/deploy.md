# Deploying PostVisit AI (staging)

One Docker host runs the backend with `docker-compose.yml`:

```
browser -> proxy (Caddy: HTTPS, 100 MB uploads) -> api (FastAPI) -> Supabase
                                                    api -> workflow_jobs <- worker -> Groq -> Cloudflare -> rule-based
```

The frontend (Next.js) runs separately, for example on Vercel. Architecture and failure
handling: [reliability.md](reliability.md).

Use synthetic or consented role-play recordings only. The LLM providers are on free
tiers, which are not a fit for real patient data (see the last section).

## 1. What you need

| Item | Notes |
|---|---|
| Docker host | **At least 10 GB RAM** (the worker is capped at 8 GB and loads IndicConformer + Whisper large-v3-turbo), 4+ CPU cores, **15 GB free disk** (image, ~2.4 GB Tamil model, ~1.5 GB Whisper model, uploads). A small cloud VM works; free 512 MB-1 GB tiers do not. |
| Domain name (optional) | Point it at the host for automatic HTTPS from Caddy. Without one, the API runs on plain HTTP port 80. |
| Supabase project | Migrations `supabase/migrations/001` to `008` applied, in order (SQL editor). |
| Hugging Face read token | The Tamil ASR model `ai4bharat/indic-conformer-600m-multilingual` is gated: accept its terms on huggingface.co with the account that owns the token. |
| Groq API key | Primary LLM. |
| Cloudflare account ID + API token | Fallback LLM. Token permission: Account > Workers AI > Read, limited to the one account. |
| Vercel account | For the frontend. |

## 2. Backend `.env` on the host

Copy `.env.example` to `.env` next to `docker-compose.yml` and fill in:

```
# Supabase (Project Settings -> API Keys / JWT Keys)
SUPABASE_URL=https://<project-ref>.supabase.co
SUPABASE_SERVICE_ROLE_KEY=<legacy service_role key, eyJ...>
SUPABASE_JWT_SECRET=<legacy JWT secret>     # older tokens; current tokens are ES256, checked via JWKS
SUPABASE_STORAGE_BUCKET=postvisit-media

# LLM: Groq first, Cloudflare second
GROQ_API_KEY=...
LLM_PROVIDER=groq
LLM_MODEL=qwen/qwen3.8-27b
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_API_TOKEN=...

# Speech models
HF_TOKEN=hf_...

# Web
CORS_ALLOWED_ORIGINS=https://<your-frontend>.vercel.app
SITE_ADDRESS=api.<your-domain>          # or :80 without a domain
```

Notes:

- `APP_ENV=production` and `WORKER_MODE=external` are set by `docker-compose.yml`. Never run a
  server with `APP_ENV=test`: it accepts logins without a password.
- The service-role key must be the **legacy** `service_role` key: on the project used for
  testing, the new `sb_secret_...` key was refused by the database API (HTTP 401) while storage
  accepted it.
- Keep `.env` out of git and out of chat. Rotate any key that was ever pasted somewhere.

## 3. Start the backend

```
docker compose up -d --build
docker compose ps
```

- The worker's first start downloads both speech models into the `hf-cache` volume
  (about 4 GB; allow up to 10 minutes). Later starts reuse them.
- Check: `curl https://api.<your-domain>/ready` returns 200, and
  `curl https://api.<your-domain>/api/v1/consultations` without a token returns **401**.
- `GET /health` reports the worker heartbeat, job queue, disk and LLM circuit breakers.
- The API refuses uploads when the upload disk is 95% full (`DISK_REFUSE_PERCENT`) and
  `/health` warns from 80%. Keep the host's disk well below that.

## 4. Demo accounts

From a machine with the project's Python environment and the same Supabase settings:

```
python scripts/seed_demo.py --doctor-email <doctor email> --patient-email <patient email>
```

It creates one doctor and one patient (role in `app_metadata`, the only place the API trusts),
the private media bucket if missing, and the patient's profile. It prints the generated
passwords once (store them in a password manager) and the patient's ID, which the doctor
enters when uploading that patient's recording.

In Supabase, turn off **Authentication -> Sign In / Providers -> Allow new users to sign up**,
so only these accounts exist.

## 5. Frontend on Vercel

- Root directory: `postvisit-frontend`.
- Environment variables:

  ```
  NEXT_PUBLIC_API_BASE_URL=https://api.<your-domain>
  NEXT_PUBLIC_SUPABASE_URL=https://<project-ref>.supabase.co
  NEXT_PUBLIC_SUPABASE_ANON_KEY=<publishable key, sb_publishable_...>   # public by design
  ```

- With the two Supabase variables set, the login page asks for email and password. Without
  them it shows the demo sign-in, which a production API rejects.
- Add the Vercel URL to `CORS_ALLOWED_ORIGINS` on the backend and restart the API.

## 6. First end-to-end check

1. Sign in as the doctor. Upload a synthetic recording, choose its language, enter the
   demo patient's ID.
2. Wait for **pending review**. Every flagged medicine must be fixed or confirmed
   ("I checked the recording") before sign-off.
3. Approve the record, generate the patient summary, read it, approve it.
4. Sign in as the patient: the approved summary is there; nothing unapproved is.
5. Write down what failed and how long each step took, as in
   [step_c_pipeline_run.md](step_c_pipeline_run.md).

## Security checklist before sharing the link

- [ ] `APP_ENV=production` (set by compose; check nothing overrides it).
- [ ] Supabase sign-ups disabled.
- [ ] Media bucket private.
- [ ] Service-role key, JWT secret, Groq, Cloudflare and Hugging Face tokens only on the host.
- [ ] Only synthetic or consented recordings.
- [ ] HTTPS (`SITE_ADDRESS` set to a domain) before anyone signs in from outside your network.

## Limits of this setup

- **Free LLM tiers:** Groq about 100 extractions a day, Cloudflare about 35 (10,000 Neurons,
  ~286 each). After that the rule-based backup runs and the record says so. Free tiers may
  log or use what is sent; a real clinic needs paid tiers with a signed data agreement.
- **Sign-in tokens are not refreshed:** after about an hour the user signs in again.
- **One worker thread:** consultations are processed one at a time, in upload order.
