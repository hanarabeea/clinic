# 16. Smart consultation and prescription preparation (phases 29-33)

The owner's spec "DigiClinic – Intelligent Doctor Workflow & Smart Prescription Preparation" (2026-12-02), mapped onto
what exists. Rule kept from the spec: **the system prepares, the doctor decides.** Nothing is added to a prescription,
approved or sent without a doctor's action; suggestions are learned only from the doctor's own **approved**
prescriptions; no patient data leaves the server (no external AI).

## Spec phase 1: what already exists (reused, not rebuilt)

| Spec need | Already in DigiClinic | Where |
|---|---|---|
| One consultation page, no navigation away | Visit workspace: header, snapshot, form + builder side by side, drawer | `clinical/visit.html`, `workspace.py` |
| Returning-patient summary, changes since last visit | Snapshot (last visit, last Rx, latest readings), `changes_since`, "من آخر زيارة" strip (phase 27) | `clinical/workspace.py` |
| Current / stopped medicines, allergies, chronic conditions, past history | `CurrentMedication`, `Allergy`, `ChronicCondition` (hidden, never deleted), `PastHistoryItem` | `patients` |
| Pending / abnormal investigations | Results loop (phase 24) | `results` |
| Pregnancy context everywhere | Band, header tag, antenatal sheet, curves, risk flags, milestones (phases 12, 24, 25) | `obstetrics` |
| Drug search, categories, favorites, patient's previous drugs, doctor's last dose | Builder | `prescriptions/services.py` |
| Templates (prescription, whole visit), repeat last / from a visit | `PrescriptionTemplate`, `VisitTemplate`, `repeat_last`, `repeat_from`, `workspace.reuse` | |
| Voice (conversation → lines the doctor confirms) | `extraction.py`, offline engine | |
| Safety: allergies, duplicates, pregnancy, breastfeeding, interactions | `safety.py`, `drug_rules.py` (a doctor must review the tables) | |
| Draft → final (immutable) → revision / void; never deleted | Prescription lifecycle | |
| Autosave + local draft restore, finish flow with summary | `visit.html` `finishVisit()` | |
| Send the prescription (PDF) on WhatsApp after the visit, consent, outbox status | `notifications.send_prescription` | |

**Missing** (what phases 29-33 build): a preparation engine that proposes lines (by diagnosis for anyone, from the
previous prescription for returning patients), learned doctor preferences the doctor can see / switch off / reset,
"usually prescribed together", alternatives by active ingredient, a dose shorthand, a keyboard-only builder, the reason
for the visit from reception, a first-visit history checklist with "reported" vs "confirmed by the doctor", a
configurable pre-visit questionnaire, a patient medication schedule message, a QR verification page, and the
draft / printed / sent states.

**Database changes** are all additive (new tables, new nullable columns); no existing column changes meaning.
`PrescriptionItem.instructions` stays the printed dose text (every PDF / template / voice path uses it); the shorthand
keeps its original input and parsed structure next to it.

**Conflicts to avoid**: the voice box and templates already add lines: suggestions use the same `add_item` path and are
marked with their source. Safety checks run on suggested lines exactly like typed ones.

## Phases

| Phase | Spec parts | Contents |
|---|---|---|
| 29 | 4, 5, 6B, 13 (audit) | Preparation engine: suggestions by diagnosis, follow-up proposal from the previous prescription (minus stopped medicines), "usually together", learned preferences screen (see, switch off one drug, switch all off, reset), every line remembers where it came from and why; safety unchanged. |
| 30 | 6A, 6C, 6D, 13 (missing dose) | Alternatives (same ingredients: exact = same strength and form; others marked "needs clinical judgement"), dose shorthand (`1x3x5`, `1-0-1 5d`, `bid`, `tds`, `ق 3 ي 5`) shown interpreted before saving, original kept, ambiguous input refused; keyboard-only builder; "dose missing" warning. |
| 31 | 2A, 2B, 3 | Visit reason at reception; first-visit workspace (what is known, what is missing, reported vs confirmed); configurable questionnaire per specialty (reception or the patient link), never asks what is answered; comparison table (previous value, date, current; missing ≠ changed). |
| 32 | 9, 10 | Arabic medication schedule (morning / midday / night, duration) previewed by the doctor, sent after approval through the outbox; QR verification page (valid / revoked, no medical data). **QR needs a small library: to be downloaded with the owner's OK.** |
| 33 | 7, 8, 11 | Clinician-configured pregnancy protocols (reminders at stages, never medicines by week alone), one review sheet on "finish", draft / awaiting review / approved / printed / sent states, concurrent-edit guard. |

Each phase: tests (the spec's 12 scenarios spread over the phases they belong to), gates, CLAUDE.md notes, commit,
then stop for approval.

### Phase 29: Definition of Done

- The builder shows, as a separate "مقترحات" box (never inside the prescription): for a returning patient, the previous
  prescription's lines that are still relevant (stopped current medicines left out, each with why); for any patient
  with a diagnosis written, what this doctor prescribed for that diagnosis before (only patterns seen in at least
  `MIN_SUPPORT` approved prescriptions, with the count); after a line is added, the medicines this doctor usually gives
  with it.
- Nothing is added until the doctor presses "أضف" (one line) or "أضف الكل"; added lines go through the same safety
  checks and keep `source` + `reason`; the item history records every later change; finalize stays the doctor's.
- No suggestion without enough history ("مفيش اقتراحات كفاية لسه"), none from drafts or voided prescriptions, none of
  a drug the patient is allergic to without its warning, none of a drug already on the prescription.
- Settings → "اقتراحات الروشتة" per doctor: see what was learned (drug, how often, usual dose / duration, diagnoses),
  hide one drug from suggestions, switch suggestions off, reset (learn only from approvals after today).
- Reception 403 / other clinic 404; quality gates green; `tests/test_phase29.py`.

### Phase 33: what was built

- Pregnancy protocol = the clinic's existing milestone schedule (phase 12) with a doctor's note per row and a review
  stamp (`Milestone.doctor_note`, `reviewed_by`, `reviewed_at`). A note shows on the pregnancy band only once a doctor
  reviewed the row (`obstetrics:protocol_review`, clinical.edit); any change to a row's weeks, name, tests or note takes
  the review off. The program never adds a medicine because of the week.
- One review sheet on "إنهاء الكشف" (`clinical:finish_review`): diagnosis, plan and notes, the prescription line by line
  (and whether it is about to be approved and printed), dictated lines still to confirm, safety warnings still to tick,
  investigations, the follow-up date, the advice, what the patient will be sent automatically, and what is empty.
  Read only: it creates nothing and never blocks (the prescription's own checks still stop its approval).
- States (computed, never stored): draft, awaiting review (dictated lines to confirm), approved, printed, sent (a copy or
  the schedule reached the patient), voided. Shown on the builder and the patient's prescription list
  (`services.with_states` for lists).
- Concurrent edits: `draft_for_visit` locks the visit row (one draft per visit even with two tabs); every draft edit
  re-reads the prescription's status from the database, so a tab still holding an approved prescription as a draft is
  refused ("اتعتمدت من شاشة تانية").
