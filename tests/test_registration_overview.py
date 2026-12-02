"""Current registration counts are separate from historical cash receipts."""
from datetime import date
import uuid

import access_control as A
import account_records
import monthly_finance as F
import student_debt
from tests.test_access_control import access
from tests.test_gilet_exemption import exemption
from tests.test_live_pages_http import browser, intake, login, post


def test_overview_separates_current_registration_payments_from_exemptions(browser, monkeypatch):
    client, conn = browser
    session = login(client)
    day = date(2026, 11, 18)
    monkeypatch.setattr(F, 'today', lambda: day)

    def enroll(name, **options):
        created = post(client, session, 'students.create', intake(
            name=name, start_date=day.isoformat(), **options,
        ))
        assert created.status_code == 200, created.text
        return created.json()['id']

    def overview():
        response = client.get('/api/snapshot')
        assert response.status_code == 200, response.text
        return response.json()['overview']

    full = dict(mode='pay', registration=True, amount='1000')
    enroll('مسدد حالي', **full)
    converted = enroll('معفى بعد السداد', **full)
    archived = enroll('مسدد مؤرشف', **full)
    closed_account = enroll('مسدد باشتراك ملغى', **full)
    voided = enroll('وصل ملغى', **full)
    enroll('معفى عند التسجيل', mode='exempt')
    archived_exempt = enroll('معفى مؤرشف', mode='exempt')
    partial = enroll('رسم مدفوع جزئيًا')
    waived = enroll('رسم أُسقط دون قبض')

    with conn.cursor() as cursor:
        # An old partial allocation can exist even though the current intake
        # form requires the entire selected fee to be covered.
        A.require(cursor, 'payments.create')
        cursor.execute("""INSERT INTO monthly_receipts
            (student_id,amount,received_on,payer,request_token,request_hash,created_by)
            VALUES(%s,400,%s,'ولي الأمر',%s,'partial-registration-fixture','owner')
            RETURNING receipt_id""", (partial, day, str(uuid.uuid4())))
        receipt = cursor.fetchone()['receipt_id']
        cursor.execute("""INSERT INTO monthly_allocations(receipt_id,fee_id,amount)
            SELECT %s,fee_id,400 FROM monthly_fees WHERE student_id=%s AND kind='registration'""",
            (receipt, partial))

    before = overview()
    assert (before['students_count'], before['registration_children'], before['exempt_children']) == (9, 5, 2)
    assert before['registration_cash'] == 5400

    result, _ = exemption(client, session, converted)
    assert result.status_code == 200, result.text
    after_conversion = overview()
    assert (after_conversion['registration_children'], after_conversion['exempt_children']) == (4, 3)
    assert after_conversion['total_cash'] == before['total_cash']
    assert after_conversion['registration_cash'] == before['registration_cash']

    for student in (archived, archived_exempt):
        student_debt.archive_student(student, actor='owner')
    account_records.change_account(closed_account, actor='owner', reason='إلغاء اشتراك اختباري', cancel=True)
    receipt = F.projection(conn, voided)['receipts'][0]['receipt_id']
    F.cancel_receipt(receipt, 'قبض تجريبي غير صحيح', actor='owner')
    for student in (partial, waived):
        student_debt.waive_debt(student, 'تسوية من دون قبض', True, actor='owner')

    final = overview()
    assert (final['students_count'], final['archived_students']) == (7, 2)
    assert (final['registration_children'], final['exempt_children']) == (1, 2)
    assert final['total_cash'] == final['registration_cash'] == 4400
    historical = F.financial_report(conn, day, day, materialize=False)
    assert historical['registration_children'] == 4
    assert historical['registration_cash'] == final['registration_cash']
    assert not {'exempt_children', 'students_count', 'archived_students'} & historical.keys()

    A.save_user(employee_name='قارئ التقارير', name='registration_reports', password='1234', permissions=['reports.view'])
    login(client, 'registration_reports', '1234')
    report_scope = client.get('/api/snapshot').json()
    assert report_scope['students'] == report_scope['receipts'] == []
    assert (report_scope['overview']['registration_children'], report_scope['overview']['exempt_children']) == (1, 2)
