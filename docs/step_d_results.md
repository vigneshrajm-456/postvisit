# Step D: measured results (2026-12-24)

Harness: [scripts/step_d_metrics.py](../scripts/step_d_metrics.py), dataset
[eval/dataset.json](../eval/dataset.json). Reports:
`reports/step_d/metrics_20261224_144909.json`, `..._211737.json`, `..._212012.json`.

Full API pipeline (upload, worker, audio check, diarization + ASR, LLM extraction,
validation), records in memory, real models. LLM chain: Groq `qwen/qwen3.8-27b`, then
Cloudflare Workers AI, then the rule-based backup. CPU only (Intel i5-13420H, 16 GB),
Windows 11.

## Data, and what it can and cannot show

Two scripted role-play recordings of a doctor-patient visit (3 medicines, 1 test, a
follow-up). **One person voiced both doctor and patient**, so speaker separation here is
easier to get wrong and less representative than a real visit. Gold labels come from the
reading script, assuming it was read word for word. Fictional roles, no real patient.
**n = 2 recordings, 3 runs each:** good for finding failure modes, too small for a general
accuracy claim.

## Results

| | rec_01 Tamil (56.5 s) | rec_02 English (46.7 s) |
|---|---|---|
| ASR | IndicConformer 600M | faster-whisper large-v3-turbo, int8 |
| WER / CER | 0.44 / 0.32 | 0.12 / 0.07 |
| Medication precision / recall | 0.67 / 0.67 | 1.00 / 0.67 |
| Strength correct | 1 / 2 | 2 / 2 |
| Invented medicines reaching sign-off unflagged | 0 | 0 |
| End to end, p50 (3 runs) | **14.3 s** (14.2, 14.3, 18.4) | **76.6 s** (58.3, 78.7, 76.6) |
| Transcription | 9.8-13.6 s | **49-76 s** |
| LLM extraction | 2.8-3.5 s | 1.9-7.9 s |
| LLM layer that answered | Groq, 3 of 3 | Groq, 3 of 3 |

Quality numbers were identical in all 3 runs: transcription is deterministic and the
LLM runs at temperature 0. p95 over 3 runs is not meaningful, so only p50 is given.

## What failed, and what caught it

- **Amlodipine was missed in both languages.** Tamil ASR heard it as "Ambertai"; the app
  flagged "Ambertai is not in PostVisit's medicine list", which blocks sign-off until the
  doctor corrects it. In English the dose was heard without a name; the app flagged
  "No medicine name was heard for this dose", which also blocks sign-off.
- **Tamil: Paracetamol 500 mg instead of 650 mg.** Flagged: "strength '500 mg' is not said in
  its supporting sentence", blocking sign-off.
- No error reached the patient view without a flag the doctor had to resolve.

## What this says to do next

1. **English is slow because of Whisper on CPU** (transcription 1.0-1.6 x the audio length),
   not the LLM. Cheapest fix to try: `WHISPER_BEAM_SIZE=1`. A GPU host would also remove it.
2. **Amlodipine** is the one drug both ASR paths lose; add it (and other common
   antihypertensives) to whatever spelling and hint lists the ASR and medicine checks use,
   then re-run this dataset.
3. **More data:** at least 5-10 recordings with two different speakers, before quoting any
   accuracy figure outside this repository.
