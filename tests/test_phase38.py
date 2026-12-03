"""Insurance claims (plan 17 E): a payer's invoices gathered into a monthly claim, prior approvals on its lines, the
payer's answer with the rejected part billed to the patient or written off, money received, the shortfall written off
at close, and the books' verification of all of it."""

from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.billing import services as billing
from apps.claims import services as claims
from apps.claims.models import AuthStatus, BatchStatus, ClaimBatch, ClaimItem, Resolution
from apps.claims.services import ClaimError
from apps.invoicing import services as invoicing
from apps.invoicing.services import InvoiceError
from apps.ledger import verify
from apps.ledger.models import JournalEntry
from apps.treasury import services as treasury
from tests import test_invoicing as base

D = Decimal
S = base.S
TODAY = base.TODAY
MARCH = date(2026, 3, 1)
clock = base.clock
world = base.world
_lines = base._lines


def _covered(world, *, requires_preauth=False):
    """A payer covering 80 %, one visit (400 → 320 on the payer) and one operation (5000 → 4000)."""
    org, user = world["org"], world["reception"]
    payer = invoicing.save_payer(
        org, name="شركة النيل", by=user, default_percent=D("80"), requires_preauth=requires_preauth
    )
    patient = base._patient(world)
    invoicing.set_coverage(patient, payer=payer, percent=D("80"), member_no="N-77", by=user)
    appt = base._appt(world, patient=patient)
    billing.record_payment(appt, amount=D("80"), by=user)
    appt = base._go(appt, S.ARRIVED, by=user)
    op = base._finish(base._operation(world, patient), world["doctor_user"])
    return payer, patient, appt, op


def _issue_op(op, user):
    return invoicing.issue_account_invoice(op.patient, keys=[f"operation:{op.pk}"], by=user)


def _items(batch):
    return {("visit" if i.invoice.appointment_id else "op"): i for i in batch.items.filter(is_active=True)}


def test_a_claim_gathers_the_payers_share_and_picks_up_prior_approvals(world):
    org, user, owner = world["org"], world["reception"], world["owner"]
    payer, patient, _appt, op = _covered(world, requires_preauth=True)
    with pytest.raises(ClaimError, match="لازم يتكتب رقمها"):
        claims.save_authorization(org, payer=payer, patient=patient, description="عملية", requested_on=TODAY,
                                  status=AuthStatus.APPROVED, by=user)  # fmt: skip
    auth = claims.save_authorization(
        org, payer=payer, patient=patient, description="كحت", requested_on=TODAY, status=AuthStatus.APPROVED,
        number="PA-1", approved_amount="4000", operation=op, by=user,
    )  # fmt: skip
    with pytest.raises(ClaimError, match="متسجل قبل كده"):
        claims.save_authorization(org, payer=payer, patient=patient, description="تاني", requested_on=TODAY,
                                  status=AuthStatus.APPROVED, number="PA-1", by=user)  # fmt: skip
    op_invoice = _issue_op(op, user)

    with pytest.raises(ClaimError, match="لسه ما جاش"):
        claims.build_batch(payer, date(2026, 4, 1), by=owner)
    batch = claims.build_batch(payer, MARCH, by=owner)
    assert batch.label == "CLM-2026-00001" and batch.status == BatchStatus.DRAFT
    items = _items(batch)
    assert (items["visit"].claimed, items["op"].claimed) == (D("320"), D("4000"))
    assert items["op"].invoice == op_invoice and items["op"].preauth_no == auth.number
    assert claims.missing_preauth(batch) == [items["visit"]]  # the payer asks for a number on every line
    assert claims.totals(batch)["claimed"] == D("4320") and claims.outstanding(batch) == 0  # a draft owes nothing yet
    with pytest.raises(ClaimError, match="مفيش فواتير"):
        claims.build_batch(payer, MARCH, by=owner)  # nothing left that is not in a live claim

    # a draft follows its invoices: a credit note on the operation takes its line out
    invoicing.credit_invoice(op_invoice, reason="السعر غلط", by=owner)
    claims.refresh(batch)
    assert list(_items(batch)) == ["visit"]
    again = _issue_op(op, user)  # re-invoiced: joins the draft on the next refresh
    claims.refresh(batch)
    assert _items(batch)["op"].invoice == again
    claims.set_preauth(_items(batch)["visit"], "V-9", by=owner)
    assert claims.missing_preauth(batch) == []
    claims.remove_item(_items(batch)["visit"], by=owner)
    assert list(_items(batch)) == ["op"] and len(claims.claimable(payer, TODAY)) == 1  # the visit waits again
    assert verify.verify(org) == []


def test_answering_a_claim_bills_the_rejected_part_to_the_patient_or_writes_it_off(world):
    org, user, owner = world["org"], world["reception"], world["owner"]
    payer, patient, _appt, op = _covered(world)
    op_invoice = _issue_op(op, user)
    batch = claims.build_batch(payer, MARCH, by=owner)
    with pytest.raises(ClaimError, match="لازم تكون اتبعتت"):
        claims.answer(_items(batch)["op"], approved="3500", reason="x", resolution=Resolution.PATIENT, by=owner)
    claims.submit(batch, by=owner, payer_ref="NILE-03")
    batch.refresh_from_db()
    assert (batch.status, batch.payer_ref) == (BatchStatus.SUBMITTED, "NILE-03")
    with pytest.raises(InvoiceError, match="مطالبة"):
        invoicing.credit_invoice(op_invoice, reason="x", by=owner)  # the payer was already asked for it
    with pytest.raises(ClaimError, match="اتبعتت"):
        claims.refresh(batch)

    visit_item, op_item = _items(batch)["visit"], _items(batch)["op"]
    with pytest.raises(ClaimError, match="فين"):
        claims.answer(op_item, approved="3500", reason="مش مغطى", by=owner)
    with pytest.raises(ClaimError, match="سبب"):
        claims.answer(op_item, approved="3500", resolution=Resolution.PATIENT, by=owner)
    with pytest.raises(ClaimError, match="بين صفر"):
        claims.answer(op_item, approved="4001", by=owner)
    claims.answer(op_item, approved="3500", reason="مستلزمات مش مغطاة", resolution=Resolution.PATIENT, by=owner)
    assert _lines(ClaimItem.objects.get(pk=op_item.pk), "answer:1") == [
        ("patients_receivable", D("500.00"), D("0.00"), "", "patient", patient.pk),
        ("payers_receivable", D("0.00"), D("500.00"), "", "payer", payer.pk),
    ]
    # she owes her 20 % of the operation (1000) and now the 500 the payer refused
    assert invoicing.patient_balance(patient) == D("1500") and invoicing.payer_balance(payer) == D("3820")
    states, _left = invoicing.account_state(patient)
    op_state = next(s for s in states if s.invoice == op_invoice)
    assert (op_state.billed_back, op_state.due) == (D("500"), D("1500"))  # her 20 % plus what the payer refused

    # entered wrong: taken back, then written off instead
    claims.undo_answer(ClaimItem.objects.get(pk=op_item.pk), by=owner)
    assert invoicing.patient_balance(patient) == D("1000") and invoicing.payer_balance(payer) == D("4320")
    assert JournalEntry.objects.filter(source_type="claims.claimitem", source_event="undo:1").count() == 1
    claims.answer(ClaimItem.objects.get(pk=op_item.pk), approved="3500", reason="مش مغطى",
                  resolution=Resolution.WRITE_OFF, by=owner)  # fmt: skip
    assert _lines(ClaimItem.objects.get(pk=op_item.pk), "answer:2") == [
        ("claim_rejections", D("500.00"), D("0.00"), "theatre", "", None),
        ("payers_receivable", D("0.00"), D("500.00"), "", "payer", payer.pk),
    ]
    assert invoicing.patient_balance(patient) == D("1000")
    batch.refresh_from_db()
    assert batch.status == BatchStatus.SUBMITTED  # the visit has no answer yet
    assert claims.approve_rest(batch, by=owner) == 1
    batch.refresh_from_db()
    assert batch.status == BatchStatus.ANSWERED and ClaimItem.objects.get(pk=visit_item.pk).approved == D("320")
    assert verify.verify(org) == []

    # money in, the rest written off at close
    bank = treasury.treasury(org, "bank_main")
    with pytest.raises(ClaimError, match="أكبر من الباقي"):
        claims.receive(batch, amount="3821", treasury_obj=bank, by=owner)
    voucher = claims.receive(batch, amount="3000", treasury_obj=bank, by=owner)
    assert voucher.party_id == payer.pk and claims.outstanding(batch) == D("820")
    with pytest.raises(ClaimError, match="سبب"):
        claims.close(batch, by=owner, reason="")
    claims.close(batch, by=owner, reason="الجهة خصمت فروق أسعار")
    batch.refresh_from_db()
    assert (batch.status, batch.written_off) == (BatchStatus.CLOSED, D("820"))
    # 820 spread over the two invoices by what was approved on each (320 visit, 3500 operation)
    assert _lines(batch, "close") == [
        ("claim_rejections", D("68.69"), D("0.00"), "outpatient", "", None),
        ("claim_rejections", D("751.31"), D("0.00"), "theatre", "", None),
        ("payers_receivable", D("0.00"), D("820.00"), "", "payer", payer.pk),
    ]
    assert invoicing.payer_balance(payer) == 0 and claims.outstanding(batch) == 0
    assert verify.verify(org) == []


def test_a_claim_paid_in_full_closes_by_itself_and_a_cancelled_one_frees_its_invoices(world):
    org, user, owner = world["org"], world["reception"], world["owner"]
    payer, _patient, _appt, op = _covered(world)
    _issue_op(op, user)
    first = claims.build_batch(payer, MARCH, by=owner)
    claims.submit(first, by=owner)
    with pytest.raises(ClaimError, match="سبب"):
        claims.cancel_batch(first, by=owner, reason=" ")
    claims.cancel_batch(first, by=owner, reason="اتعملت بالغلط")
    first.refresh_from_db()
    assert first.status == BatchStatus.CANCELLED and claims.outstanding(first) == 0
    assert len(claims.claimable(payer, TODAY)) == 2

    second = claims.build_batch(payer, MARCH, by=owner)
    assert second.label == "CLM-2026-00002"
    claims.submit(second, by=owner)
    claims.approve_rest(second, by=owner)
    with pytest.raises(ClaimError, match="اترد عليها"):
        claims.cancel_batch(second, by=owner, reason="x")
    bank = treasury.treasury(org, "bank_main")
    claims.receive(second, amount="4320", treasury_obj=bank, by=owner)
    second.refresh_from_db()
    assert (second.status, second.written_off) == (BatchStatus.CLOSED, 0)
    assert invoicing.payer_balance(payer) == 0 and verify.verify(org) == []


def test_verification_finds_an_answer_taken_back_without_its_reversal(world):
    org, user, owner = world["org"], world["reception"], world["owner"]
    payer, _patient, _appt, op = _covered(world)
    _issue_op(op, user)
    batch = claims.build_batch(payer, MARCH, by=owner)
    claims.submit(batch, by=owner)
    item = _items(batch)["op"]
    claims.answer(item, approved="3000", reason="x", resolution=Resolution.WRITE_OFF, by=owner)
    assert verify.verify(org) == []
    ClaimItem.objects.filter(pk=item.pk).update(answered=False, approved=0, rejected=0)  # undone behind the books' back
    problems = [p.message for p in verify.verify(org)]
    assert any("ردود مطالبات اترجع فيها من غير قيد عكس" in m for m in problems)


def test_claim_screens_and_permissions(client, world):
    org, user, owner = world["org"], world["reception"], world["owner"]
    payer, patient, _appt, op = _covered(world, requires_preauth=True)
    _issue_op(op, user)

    client.force_login(user)  # reception: prior approvals only
    assert client.get(reverse("claims:home")).status_code == 403
    assert client.get(reverse("claims:auths")).status_code == 200
    page = client.get(reverse("claims:auth_new") + f"?patient={patient.pk}").content.decode()
    assert "كحت وتنظيف" in page  # her operation can be linked
    resp = client.post(reverse("claims:auth_new"), {
        "patient": patient.pk, "payer": payer.pk, "description": "كحت", "requested_on": "2026-03-10",
        "status": "approved", "number": "PA-7", "operation": op.pk,
    })  # fmt: skip
    assert resp.status_code == 302
    assert client.post(reverse("claims:new"), {"payer": payer.pk, "month": "2026-03"}).status_code == 403

    client.force_login(owner)
    assert "شركة النيل" in client.get(reverse("claims:home")).content.decode()
    resp = client.post(reverse("claims:new"), {"payer": payer.pk, "month": "2026-03"})
    batch = ClaimBatch.objects.get(organization=org)
    assert resp["Location"] == reverse("claims:batch", args=[batch.pk])
    page = client.get(resp["Location"]).content.decode()
    assert "CLM-2026-00001" in page and "PA-7" in page and "رقم موافقة مسبقة" in page  # the visit has none
    assert client.get(resp["Location"] + "?format=xlsx")["Content-Type"].startswith("application/vnd.openxml")
    client.post(reverse("claims:submit", args=[batch.pk]), {"date": "2026-03-10", "payer_ref": "R1"})
    batch.refresh_from_db()
    assert batch.status == BatchStatus.SUBMITTED
    op_item = _items(batch)["op"]
    client.post(reverse("claims:item_answer", args=[op_item.pk]),
                {"approved": "3600", "resolution": "patient", "reason": "مش مغطى"})  # fmt: skip
    assert ClaimItem.objects.get(pk=op_item.pk).rejected == D("400")
    client.post(reverse("claims:approve_rest", args=[batch.pk]))
    bank = treasury.treasury(org, "bank_main")
    client.post(reverse("claims:receive", args=[batch.pk]), {"amount": "3000", "treasury": bank.pk})
    page = client.get(reverse("claims:batch", args=[batch.pk])).content.decode()
    assert "التحصيلات" in page and "اقفل المطالبة" in page
    client.post(reverse("claims:close", args=[batch.pk]), {"reason": "فروق"})
    batch.refresh_from_db()
    assert batch.status == BatchStatus.CLOSED and batch.written_off == D("920")
    account = client.get(reverse("invoicing:account", args=[patient.pk])).content.decode()
    assert "منها مرفوض من الجهة" in account

    client.force_login(world["other_owner"])  # another clinic sees nothing of it
    assert client.get(reverse("claims:batch", args=[batch.pk])).status_code == 404
    assert client.post(reverse("claims:close", args=[batch.pk]), {"reason": "x"}).status_code == 404
    assert client.get(reverse("claims:auth_edit", args=[op.authorizations.get().pk])).status_code == 404
