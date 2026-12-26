"""Selected tuition relief and returning from an actual subscription pause."""
from datetime import date

import pytest

import access_control as A
import monthly_finance as F
import monthly_relief as R
from tests.test_access_control import access, sign, worker
from tests.test_calendar_collections import enroll, followup, on, pay, records, student
from tests.test_live_pages_http import browser, login, post


def change(sid, action, month_ids=(), *, state=None):
    current=state or R.summary(sid)
    return R.apply(sid,action=action,period_ids=month_ids,expected_revision=current['revision'],
                   actor='owner',reason='قرار إدارة الروضة')


def month_ids(state):
    return {row['start'].month:row['id'] for row in state['months']}


def test_selective_relief_and_reinstatement_preserve_cash_and_other_months(browser, monkeypatch):
    client,conn=browser
    session=login(client)
    on(monkeypatch,date(2027,1,12))
    sid=enroll(client,session,date(2026,10,1))
    pay(client,session,sid,500)
    original_receipts=records(conn,'monthly_receipts')
    original_allocations=records(conn,'monthly_allocations')
    initial=R.summary(sid)
    ids=month_ids(initial)
    assert change(sid,'waive',[ids[10],ids[12]],state=initial)=={'waived':5500,'restored':0}
    current=R.summary(sid)
    assert current['paused'] is False and current['exempt'] is False
    assert F.projection(conn,sid)['due_now']==3000
    assert F._total_due(conn,F.today())==3000
    assert [row['due_date'] for row in followup(client,session)[0]['due_periods']]==['2026-12-10']
    assert [row['restorable'] for row in current['months'] if row['restorable']]==[3000,2500]
    with pytest.raises(ValueError,match='تغيّر الاشتراك'):
        change(sid,'waive',[ids[11]],state=initial)
    assert change(sid,'restore',[ids[10]])=={'waived':0,'restored':2500}
    assert F.projection(conn,sid)['due_now']==5500
    assert R.summary(sid)['months'][1]['restorable']==3000
    assert records(conn,'monthly_receipts')==original_receipts
    assert records(conn,'monthly_allocations')==original_allocations
    audit=records(conn,'monthly_audit')
    assert [row['action'] for row in audit[-2:]]==['subscription_months_waived','subscription_months_restored']
    assert all(row['actor']=='owner' and row['reason'] for row in audit[-2:])


def test_pause_debts_mature_and_resume_skips_missing_months(browser, monkeypatch):
    from records import revision
    from subscription_dates import correct_start

    client,conn=browser
    session=login(client)
    on(monkeypatch,date(2026,11,1))
    sid=enroll(client,session,date(2026,10,29))
    change(sid,'pause')
    assert F.projection(conn,sid)['due_now']==0
    on(monkeypatch,date(2027,1,12))
    paused=R.summary(sid)
    assert paused['paused_on']==date(2026,11,1)
    assert [row['start'].month for row in paused['months']]==[10]
    assert F.projections(conn)[sid]['due_now']==F._total_due(conn,F.today())==3000
    assert followup(client,session)[0]['due_periods'][0]['due_date']=='2026-11-10'
    assert change(sid,'waive',[paused['months'][0]['id']])['waived']==3000
    assert followup(client,session)==[]
    change(sid,'resume')
    current=R.summary(sid)
    assert not current['paused']
    assert [row['start'].month for row in current['months']]==[1,10]
    preview=F.payment_preview(conn,sid,3000)
    assert preview['months'][0]['start']==date(2027,1,29)
    assert len(preview['months'])==1
    pay(client,session,sid,3000)
    on(monkeypatch,date(2027,2,28))
    ledger=F.projections(conn)[sid]
    assert [row['start'].month for row in ledger['periods']]==[10,1,2]
    assert ledger['due_now']==0
    assert ledger['cash_paid']==3000

    with conn.cursor() as cursor, pytest.raises(ValueError,match='تغيير الشهر'):
        correct_start(cursor,sid,'2026-09-29',actor='owner',reason='تصحيح التسجيل',birth=None,
                      expected=revision(ledger['account']),expected_ledger=F.receipt_revision(conn,sid))
    assert [row['start'].month for row in F.projections(conn)[sid]['periods']]==[10,1,2]


def test_pause_and_waive_permissions_and_atomic_selected_month_validation(browser, monkeypatch):
    client,conn=browser
    session=login(client)
    on(monkeypatch,date(2026,11,11))
    sid=enroll(client,session,date(2026,10,1))
    state=R.summary(sid)
    only_october=month_ids(state)[10]
    with pytest.raises(ValueError,match='الأشهر المختارة غير متاحة'):
        change(sid,'pause',[only_october,999999],state=state)
    assert F.projection(conn,sid)['due_now']==3000
    assert not R.summary(sid)['paused']
    _, no_payments=worker(['accounts.view'],name='accounts_only')
    _, limited=worker(['payments.view','accounts.view','accounts.edit'],name='pause_only')
    sign(no_payments)
    with pytest.raises(A.AccessDenied):
        R.summary(sid)
    sign(limited)
    can_pause=R.summary(sid)
    assert can_pause['can_pause'] and not can_pause['can_waive']
    with pytest.raises(A.AccessDenied):
        change(sid,'pause',[only_october],state=can_pause)
    assert change(sid,'pause',state=can_pause)['waived']==0
    assert records(conn,'monthly_audit')[-1]['actor']=='pause_only'
    assert F.projection(conn,sid)['due_now']==3000


@pytest.mark.parametrize('archived_then_restored', [False, True])
def test_paused_account_only_takes_new_payments_for_eligible_months(browser, monkeypatch, archived_then_restored):
    from student_debt import archive_student

    client,conn=browser
    session=login(client)
    day=date(2026,11,18)
    on(monkeypatch,day)
    sid=enroll(client,session,date(2026,10,1))
    october=pay(client,session,sid,3000)
    prepayment=pay(client,session,sid,3500)

    if archived_then_restored:
        archive_student(sid,actor='owner')
        archived=student(client,sid)
        restored=post(client,session,'students.restore',dict(student=sid,reason='مراجعة الحساب',
            revision=archived['revision'],account_revision=archived['account_revision'],confirmed=True))
        assert restored.status_code==200,restored.text
    else:
        change(sid,'pause')

    assert post(client,session,'payments.months',dict(student=sid)).json()==[]
    with pytest.raises(ValueError,match='الاشتراك متوقف'):
        F.payment_preview(conn,sid,1000)
    with pytest.raises(ValueError,match='الاشتراك متوقف'):
        F.take_payment(sid,1000,actor='owner')
    assert F.projection(conn,sid)['cash_paid']==6500

    # A date correction must still preserve the pre-existing December
    # advance, even though the paused account cannot collect more for it.
    corrected,created=F.correct_receipt(prepayment,3500,'تصحيح تاريخ الدفع',actor='owner',
                                       received_on=date(2026,11,17))
    assert created
    allocations=[r for r in records(conn,'monthly_allocations') if r['receipt_id']==corrected]
    assert [r['amount'] for r in allocations]==[3000,500]

    assert F.cancel_receipt(october,'استبدال دفعة أكتوبر',actor='owner')
    preview=F.payment_preview(conn,sid,3000)
    assert [(m['start'],m['allocating']) for m in preview['months']]==[(date(2026,10,1),3000)]
    pay(client,session,sid,3000)
    assert F.projection(conn,sid)['cash_paid']==6500
