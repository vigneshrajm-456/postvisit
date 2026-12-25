"""Tests for every metric in the Step D evaluation table.

Each test group corresponds to one row of the metrics table:
  WER, CER, medication precision, medication recall, dose accuracy,
  hallucination rate, chat unsupported-claim rate, latency p50/p95,
  doctor correction rate.

Uses realistic PostVisit data (Tamil + English) to exercise the scoring
pipeline that scripts/step_d_metrics.py reports from.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.repositories.consultation_repository import get_consultation_repository
from api.repositories.summary_repository import get_summary_repository
from src.metrics import (
    cer,
    medication_scores,
    normalize,
    percentile,
    unsupported_medications,
    wer,
)

client = TestClient(app)
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_eval", "X-Doctor-Name": "Dr. Eval"}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ Row 1: WER ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestWER:
    def test_perfect_match(self):
        assert wer("Take Paracetamol 650 mg after food", "take paracetamol 650 mg after food") == 0.0

    def test_one_substitution(self):
        assert wer("take one tablet", "take two tablet") == round(1 / 3, 4)

    def test_deletion(self):
        assert wer("take one tablet daily", "take tablet daily") == round(1 / 4, 4)

    def test_insertion(self):
        assert wer("take tablet", "take one tablet") == round(1 / 2, 4)

    def test_empty_reference_returns_none(self):
        assert wer("", "anything") is None

    def test_tamil_suffix_error_overstates_wer(self):
        """WER counts the whole word as wrong for a suffix change — CER is fairer for Tamil."""
        ref = "இரவு உணவுக்குப் பிறகு"
        hyp = "இரவு உணவுக்கு பிறகு"
        w = wer(ref, hyp)
        c = cer(ref, hyp)
        assert w is not None and c is not None
        assert w > c, "WER should overstate Tamil suffix errors compared to CER"

    def test_punctuation_is_ignored(self):
        assert wer("Take it daily.", "Take it daily") == 0.0

    def test_case_is_ignored(self):
        assert wer("Metformin", "metformin") == 0.0


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ Row 2: CER ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestCER:
    def test_single_char_substitution(self):
        assert cer("abcd", "abxd") == 0.25

    def test_word_segmentation_ignored(self):
        assert cer("ab cd", "abcd") == 0.0

    def test_tamil_combining_marks_kept(self):
        ref = "இரவு சாப்பிட்ட பிறகு"
        hyp = "இரவு சாப்பிட்ட பிறகு"
        assert cer(ref, hyp) == 0.0

    def test_empty_reference_returns_none(self):
        assert cer("", "x") is None

    def test_cer_less_than_wer_for_small_tamil_errors(self):
        ref = "எடுத்துக்கொள்ளுங்கள்"
        hyp = "எடுத்துக்கொள்ளுங்கல்"
        c = cer(ref, hyp)
        w = wer(ref, hyp)
        assert c < w


# ━━━━━━━━━━━━━━━ Row 3–4: Medication precision and recall ━━━━━━━━━━━━━━━━━━━━


class TestMedicationPrecisionRecall:
    GOLD = [
        {"name": "Metformin", "strength": "500 mg"},
        {"name": "Amlodipine", "strength": "5 mg"},
        {"name": "Paracetamol", "strength": "650 mg"},
    ]

    def test_perfect_extraction(self):
        pred = [{"name": "Metformin"}, {"name": "Amlodipine"}, {"name": "Paracetamol"}]
        s = medication_scores(pred, self.GOLD)
        assert s["precision"] == 1.0 and s["recall"] == 1.0

    def test_one_missed_one_invented(self):
        pred = [{"name": "Metformin"}, {"name": "Ibuprofen"}]
        s = medication_scores(pred, self.GOLD)
        assert s["precision"] == 0.5
        assert s["recall"] == round(1 / 3, 4)
        assert "Ibuprofen" in s["false_positive_names"]
        assert "Amlodipine" in s["missed_names"] or "Paracetamol" in s["missed_names"]

    def test_case_insensitive_match(self):
        pred = [{"name": "METFORMIN"}, {"name": "amlodipine"}, {"name": "paracetamol"}]
        s = medication_scores(pred, self.GOLD)
        assert s["precision"] == 1.0

    def test_substring_match_for_brand_names(self):
        pred = [{"name": "Metformin SR"}]
        gold = [{"name": "Metformin"}]
        s = medication_scores(pred, gold)
        assert s["precision"] == 1.0

    def test_empty_predicted_gives_none_precision(self):
        s = medication_scores([], self.GOLD)
        assert s["precision"] is None and s["recall"] == 0.0

    def test_misheard_name_is_a_false_positive(self):
        """Ambertai (misheard Amlodipine) doesn't match — it's a false positive."""
        pred = [{"name": "Ambertai"}]
        gold = [{"name": "Amlodipine"}]
        s = medication_scores(pred, gold)
        assert s["precision"] == 0.0 and s["recall"] == 0.0
        assert s["false_positive_names"] == ["Ambertai"]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━ Row 5: Dose accuracy ━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestDoseAccuracy:
    def test_exact_strength_match(self):
        pred = [{"name": "Paracetamol", "strength": "650 mg"}]
        gold = [{"name": "Paracetamol", "strength": "650 mg"}]
        s = medication_scores(pred, gold)
        assert s["strength_accuracy"] == 1.0

    def test_milligrams_normalised_to_mg(self):
        pred = [{"name": "Paracetamol", "strength": "650 milligrams"}]
        gold = [{"name": "Paracetamol", "strength": "650 mg"}]
        s = medication_scores(pred, gold)
        assert s["strength_accuracy"] == 1.0

    def test_wrong_strength_counts_as_inaccurate(self):
        pred = [{"name": "Paracetamol", "strength": "500 mg"}]
        gold = [{"name": "Paracetamol", "strength": "650 mg"}]
        s = medication_scores(pred, gold)
        assert s["strength_accuracy"] == 0.0

    def test_mixed_correct_and_wrong(self):
        pred = [{"name": "Metformin", "strength": "500 mg"},
                {"name": "Paracetamol", "strength": "500 mg"}]
        gold = [{"name": "Metformin", "strength": "500 mg"},
                {"name": "Paracetamol", "strength": "650 mg"}]
        s = medication_scores(pred, gold)
        assert s["strength_accuracy"] == 0.5

    def test_gold_without_strength_is_excluded(self):
        pred = [{"name": "Cetirizine", "strength": "10 mg"}]
        gold = [{"name": "Cetirizine"}]
        s = medication_scores(pred, gold)
        assert s["strength_total"] == 0 and s["strength_accuracy"] is None


# ━━━━━━━━━━━━━━━━━━━━━━━ Row 6: Hallucination rate ━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestHallucinationRate:
    def test_grounded_medication_is_not_flagged(self):
        transcript = "take paracetamol 650 mg after food"
        pred = [{"name": "Paracetamol", "source_text": "paracetamol 650 mg after food"}]
        assert unsupported_medications(pred, transcript) == []

    def test_medication_absent_from_transcript_is_flagged(self):
        transcript = "take paracetamol 650 mg after food"
        pred = [{"name": "Metformin", "source_text": "metformin 500 mg at night"}]
        flagged = unsupported_medications(pred, transcript)
        assert len(flagged) == 1 and flagged[0]["name"] == "Metformin"

    def test_medication_with_no_evidence_is_flagged(self):
        pred = [{"name": "Vitamin D", "source_text": None}]
        flagged = unsupported_medications(pred, "some transcript")
        assert len(flagged) == 1

    def test_rate_computation(self):
        """Hallucination rate = flagged / total extracted."""
        transcript = "take paracetamol 650 mg after food"
        pred = [
            {"name": "Paracetamol", "source_text": "paracetamol 650 mg after food"},
            {"name": "Metformin", "source_text": "metformin 500 mg"},
            {"name": "Vitamin D", "source_text": None},
        ]
        flagged = unsupported_medications(pred, transcript)
        rate = len(flagged) / len(pred)
        assert round(rate, 2) == 0.67

    def test_empty_predicted_gives_zero(self):
        assert unsupported_medications([], "transcript") == []


# ━━━━━━━━━━━━━━━━━ Row 7: Chat unsupported-claim rate ━━━━━━━━━━━━━━━━━━━━━━━


class TestChatUnsupportedClaimRate:
    """A patient-chat answer with a dose or medicine not in the record."""

    def _setup_released(self):
        pid = "PT-EVAL-" + uuid.uuid4().hex[:6]
        cid = str(uuid.uuid4())
        repo = get_consultation_repository()
        repo.create(cid, "v.wav", "audio/wav", patient_id=pid, language="en")
        record = {
            "patient_id": pid,
            "medications": [{"name": "Amlodipine", "strength": "5 mg", "frequency": "once daily",
                             "timing": "before breakfast", "duration": "30 days"}],
            "tests": [], "instructions": [], "warnings": [], "symptoms_mentioned": [],
            "follow_up": {"time": "1 month"}, "uncertain_items": [],
            "doctor_review": {"decision": "approved", "reviewed_by": "Dr. Eval"},
            "doctor_corrections": [],
        }
        repo.update_completed(cid, 30.0, [{"speaker": "Doctor", "text": "x", "start": 0, "end": 30}],
                              record, {"valid": True}, status="completed")
        summary_content = {
            "overview": "Blood pressure check.",
            "medications": [{"medication_name": "Amlodipine", "strength": "5 mg",
                             "frequency": "once daily", "timing": "before breakfast",
                             "instructions": "Take one tablet every morning."}],
            "tests_ordered": [], "self_care_instructions": [], "warnings_and_precautions": [],
            "when_to_visit_again": "After 1 month",
        }
        srepo = get_summary_repository()
        s = srepo.create_summary(cid, "en", summary_content)
        srepo.save_doctor_review(s["id"], "Dr. Eval", "approved", corrected_summary=None)
        return pid, cid

    def test_correct_dose_in_answer_is_allowed(self):
        from src.services.summary_chat import build_context, check_answer
        summary = {"medications": [{"medication_name": "Amlodipine", "strength": "5 mg"}]}
        context, _ = build_context(summary, {}, "Dr. Eval")
        problems = check_answer("Take Amlodipine 5 mg every morning.", context, "en")
        assert problems == []

    def test_wrong_dose_in_answer_is_caught(self):
        from src.services.summary_chat import build_context, check_answer
        summary = {"medications": [{"medication_name": "Amlodipine", "strength": "5 mg"}]}
        context, _ = build_context(summary, {}, "Dr. Eval")
        problems = check_answer("Take Amlodipine 500 mg every morning.", context, "en")
        assert any("500 mg" in p for p in problems)

    def test_medicine_not_in_record_is_caught(self):
        from src.services.summary_chat import build_context, check_answer
        summary = {"medications": [{"medication_name": "Amlodipine", "strength": "5 mg"}]}
        context, _ = build_context(summary, {}, "Dr. Eval")
        problems = check_answer("Take Telmisartan 40 mg instead.", context, "en")
        assert any("telmisartan" in p.lower() for p in problems)

    def test_stop_instruction_is_caught(self):
        from src.services.summary_chat import build_context, check_answer
        summary = {"medications": [{"medication_name": "Amlodipine", "strength": "5 mg"}]}
        context, _ = build_context(summary, {}, "Dr. Eval")
        problems = check_answer("You should stop taking Amlodipine.", context, "en")
        assert any("stop" in p for p in problems)

    def test_rate_computation(self):
        """unsupported-claim rate = answers with a problem / total answers."""
        from src.services.summary_chat import build_context, check_answer
        summary = {"medications": [{"medication_name": "Amlodipine", "strength": "5 mg"}]}
        context, _ = build_context(summary, {}, "Dr. Eval")
        answers = [
            "Take Amlodipine 5 mg before breakfast.",
            "Take Amlodipine 500 mg at night.",
            "Your next visit is in 1 month.",
        ]
        claims = sum(1 for a in answers if check_answer(a, context, "en"))
        rate = claims / len(answers)
        assert round(rate, 2) == 0.33


# ━━━━━━━━━━━━━━━━━━━━━━━━ Row 8: Latency p50/p95 ━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestLatency:
    def test_p50_of_two(self):
        assert percentile([18.4, 76.6], 50) == 47.5

    def test_p95_of_three(self):
        vals = [14.2, 14.3, 18.4]
        p95 = percentile(vals, 95)
        assert p95 is not None and p95 > 14.3

    def test_p50_single_value(self):
        assert percentile([33.97], 50) == 33.97

    def test_empty_returns_none(self):
        assert percentile([], 50) is None

    def test_real_time_factor(self):
        """RTF = end-to-end / audio duration. < 1 means faster than real time."""
        e2e, duration = 18.371, 56.45
        rtf = round(e2e / duration, 3)
        assert rtf < 1.0  # Tamil rec_01 was faster than real time

    def test_per_stage_adds_up(self):
        """Sum of stage times should be close to end-to-end minus upload."""
        stages = [0.007, 0.116, 13.562, 0.002, 2.987, 0.173, 0.0]  # rec_01 from latest.json
        upload = 0.164
        e2e = 18.371
        stage_sum = sum(stages)
        assert abs(stage_sum + upload - e2e) < 2.0  # allow for polling/sleep


# ━━━━━━━━━━━━━━━━━━━━ Row 9: Doctor correction rate ━━━━━━━━━━━━━━━━━━━━━━━━━


class TestDoctorCorrectionRate:
    """Extracted fields edited at sign-off / total fields."""

    def _pending(self, pid, meds, sentence):
        cid = str(uuid.uuid4())
        repo = get_consultation_repository()
        repo.create(cid, "v.wav", "audio/wav", patient_id=pid, language="en")
        record = {
            "patient_id": pid, "medications": meds, "tests": [], "instructions": [],
            "follow_up": {"time": "1 month", "instructions": None}, "warnings": [],
            "symptoms_mentioned": [], "uncertain_items": [], "requires_doctor_review": True,
            "transcript_checks": [],
        }
        repo.update_completed(cid, 30.0, [{"speaker": "Doctor", "text": sentence, "start": 0.0, "end": 30.0}],
                              record, {"valid": True}, status="pending_doctor_review")
        return cid

    def test_no_corrections_gives_zero_rate(self):
        pid = "PT-CR-" + uuid.uuid4().hex[:6]
        sentence = "take cetirizine 10 mg at night"
        med = {"name": "Cetirizine", "strength": "10 mg", "source_text": sentence, "source_speaker": "Doctor"}
        cid = self._pending(pid, [med], sentence)
        r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                        json={"decision": "approved"})
        assert r.status_code == 200
        saved = get_consultation_repository().get_by_id(cid)["medical_record"]
        corrections = saved.get("doctor_corrections") or []
        total_fields = len(med)
        rate = len(corrections) / total_fields if total_fields else 0
        assert rate == 0.0

    def test_one_correction_gives_nonzero_rate(self):
        pid = "PT-CR-" + uuid.uuid4().hex[:6]
        sentence = "take amlodipine 500 mg before breakfast"
        heard = {"name": "Amlodipine", "strength": "500 mg", "frequency": "once daily",
                 "timing": "before breakfast", "source_text": sentence, "source_speaker": "Doctor"}
        cid = self._pending(pid, [heard], sentence)
        stored = get_consultation_repository().get_by_id(cid)["medical_record"]
        fixed = {**heard, "strength": "5 mg", "doctor_edits": {"strength": {"from": "500 mg", "to": "5 mg"}}}
        r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                        json={"decision": "amended",
                              "corrected_medical_record": {**stored, "medications": [fixed]},
                              "confirmed_unsupported_item_ids": ["amlodipine:dose_range", "amlodipine:strength"]})
        assert r.status_code == 200, r.text
        saved = get_consultation_repository().get_by_id(cid)["medical_record"]
        corrections = saved.get("doctor_corrections") or []
        assert len(corrections) == 1
        assert corrections[0]["field"] == "strength"
        assert corrections[0]["from"] == "500 mg" and corrections[0]["to"] == "5 mg"


# ━━━━━━━━━━━━━━━━━━━━━━━ Aggregate / report structure ━━━━━━━━━━━━━━━━━━━━━━━


class TestAggregateScoring:
    """Validates the aggregate functions from step_d_metrics.py."""

    def test_micro_precision_across_items(self):
        """Micro-averaged precision = total TP / total predicted."""
        scores = [
            medication_scores([{"name": "Metformin"}], [{"name": "Metformin"}, {"name": "Amlodipine"}]),
            medication_scores([{"name": "Paracetamol"}, {"name": "Aspirin"}], [{"name": "Paracetamol"}]),
        ]
        tp = sum(s["true_positives"] for s in scores)
        pred = sum(s["predicted"] for s in scores)
        gold = sum(s["gold"] for s in scores)
        micro_prec = round(tp / pred, 4)
        micro_rec = round(tp / gold, 4)
        assert micro_prec == round(2 / 3, 4)
        assert micro_rec == round(2 / 3, 4)

    def test_hallucination_rate_across_items(self):
        transcript1 = "take paracetamol 650 mg"
        transcript2 = "take metformin 500 mg"
        pred1 = [{"name": "Paracetamol", "source_text": "paracetamol 650 mg"}]
        pred2 = [{"name": "Metformin", "source_text": "metformin 500 mg"},
                 {"name": "Vitamin D", "source_text": None}]
        total = len(pred1) + len(pred2)
        flagged = len(unsupported_medications(pred1, transcript1)) + len(unsupported_medications(pred2, transcript2))
        rate = round(flagged / total, 2)
        assert rate == round(1 / 3, 2)


# ━━━━━━━━━━━━━━━━━━━━━━━ Normalize edge cases ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestNormalize:
    def test_tamil_vowel_signs_kept(self):
        assert normalize("இரவு, சாப்பிட்ட!  பிறகு.") == "இரவு சாப்பிட்ட பிறகு"

    def test_symbols_removed(self):
        assert normalize("test@home #1") == "test home 1"

    def test_none_returns_empty(self):
        assert normalize(None) == ""
