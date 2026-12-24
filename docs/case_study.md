# PostVisit AI: case study

A system that turns a recorded Tamil or English doctor-patient conversation into a
doctor-approved summary for the patient. Built by a team of two; every number below was
measured and comes with its sample size.

## Problem

After a clinic visit, patients forget what was prescribed: which medicine, how much, when,
for how long, and when to come back. In Tamil Nadu, consultations are spoken in Tamil with
English drug names, and doctors have no time to write a separate summary for each patient.

## What it does

1. The doctor records the visit and uploads it, choosing the language and the patient.
2. A background worker separates the two speakers, transcribes the audio (AI4Bharat
   IndicConformer for Tamil, faster-whisper large-v3-turbo for English, both on CPU) and has
   an LLM extract medicines, dose, frequency, timing, duration, tests and follow-up as JSON.
3. **Gate 1:** the doctor reviews the record. Any medicine the app cannot ground in the
   transcript (unknown name, dose not said, no name heard) blocks sign-off until it is
   corrected or confirmed against the recording.
4. The LLM writes a plain-language summary; **Gate 2:** the doctor approves it.
5. The patient sees only what passed both gates.

Stack: FastAPI, Supabase (Postgres, storage, auth), Next.js 16 / React 19, Docker Compose
(API, worker with a durable job queue, Caddy).

## How it was tested

The full chain was run end to end on real audio, and every failure was written down before
anything was fixed ([step_c_pipeline_run.md](step_c_pipeline_run.md)). That run found
problems the automated tests had missed, including:

- every real upload crashed in the audio check (a tensor type no test had passed in);
- every approved visit returned "not found" to the patient (a data-shape mismatch);
- doctor routes needed no login, and anyone could sign off as any doctor;
- the LLM **invented an antibiotic** from garbled speech, and it reached the patient view;
- a patient could give themselves the doctor role through editable profile data.

All of these were fixed, each with a test that fails without the fix. The suite now has
494 passing tests that run offline in about 20 seconds; tests that call live LLMs are
opt-in, so they no longer burn the daily API quota.

## Results ([step_d_results.md](step_d_results.md))

Two scripted role-play recordings of the same visit (3 medicines, 1 test, a follow-up),
3 runs each through the full pipeline, CPU only.

| | Tamil (56 s audio) | English (47 s audio) |
|---|---|---|
| Word / character error rate | 0.44 / 0.32 | 0.12 / 0.07 |
| Medication precision / recall | 0.67 / 0.67 | 1.00 / 0.67 |
| Errors that reached sign-off without a flag | **0** | **0** |
| Time, upload to doctor review (median of 3) | **14.3 s** | **76.6 s** |

- **Every extraction error was caught.** Amlodipine was lost in both languages (heard as
  "Ambertai" in Tamil; dose without a name in English) and one dose was wrong (500 mg for
  650 mg); each was flagged and blocked sign-off.
- **English is slow because of Whisper on CPU** (49-76 s of the 77 s), not the LLM (2-8 s).

## Running on free tiers

The LLM layer is Groq first, then Cloudflare Workers AI, then a rule-based backup that labels
the record, with a 55-second time budget for the whole chain. Measured: Groq 3.0 s;
Cloudflare 17.1 s when Groq is unavailable; both extracted all three medicines on the Tamil
test transcript. Free capacity is about 100 + 35 extractions a day.

## Limits

- **Small, synthetic data:** n = 2 recordings, and one person voiced both doctor and patient,
  which makes speaker separation less realistic. The numbers show failure modes; they are not
  a general accuracy claim. Next: 5-10 recordings with two different speakers.
- **Not for real patients as deployed:** free LLM tiers may log or use what is sent. A clinic
  would need paid tiers with a signed data agreement.
- **Doctor time saved has not been measured.** It needs a timed study (writing a summary by
  hand vs reviewing PostVisit's draft).

## Resume line

> Built PostVisit AI, a Tamil/English clinical-conversation pipeline (diarization, ASR, LLM
> extraction, two doctor-approval gates) on FastAPI, Supabase and Next.js. End-to-end testing
> found production-blocking defects, including an LLM-invented antibiotic reaching patients
> and an unauthenticated sign-off route; fixed them with grounding checks that blocked every
> extraction error in evaluation (0 unflagged errors over 6 runs), 14 s upload-to-review on
> Tamil audio on CPU, and a free-tier LLM fallback chain.
