"""Current enrollment groups, collectible balances, and historical cash."""
from datetime import date, datetime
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
    assert not {'exempt_children', 'students_count', 'paused_students', 'archived_students'} & historical.keys()

    A.save_user(employee_name='قارئ التقارير', name='registration_reports', password='1234', permissions=['reports.view'])
    login(client, 'registration_reports', '1234')
    report_scope = client.get('/api/snapshot').json()
    assert report_scope['students'] == report_scope['receipts'] == []
    assert (report_scope['overview']['registration_children'], report_scope['overview']['exempt_children']) == (1, 2)


def test_current_roster_separates_paused_and_archived_without_losing_debt(browser, monkeypatch):
    import monthly_relief
    from tests.test_calendar_collections import enroll, followup, on, pay

    client, _ = browser
    session = login(client)
    day = date(2026, 11, 18)
    on(monkeypatch, day)
    registration = dict(registration=True, amount='1000')
    current = enroll(client, session, day, name='طالب حالي', **registration)
    owes = enroll(client, session, date(2026, 10, 29), name='طالب موقوف عليه مبلغ', **registration)
    settled = enroll(client, session, day, name='طالب موقوف دون مبلغ', **registration)
    archived = enroll(client, session, day, name='طالب مؤرشف', **registration)

    def change(student, action, waive=False):
        state = monthly_relief.summary(student)
        selected = [month['id'] for month in state['months'] if month['remaining'] > 0] if waive else []
        monthly_relief.apply(student, action=action, period_ids=selected, expected_revision=state['revision'],
                            actor='owner', reason='اختبار حالة الاشتراك')

    def dashboard():
        response = client.get('/api/snapshot')
        assert response.status_code == 200, response.text
        return response.json()

    change(owes, 'pause')
    change(settled, 'pause', waive=True)
    student_debt.archive_student(archived, actor='owner')
    snapshot = dashboard()
    by_id = {child['id']: child for child in snapshot['students']}
    states = {student: child['enrollment_status'] for student, child in by_id.items()}
    assert states == {current: 'active', owes: 'paused', settled: 'paused', archived: 'archived'}
    assert by_id[owes]['account']['monthly_collectible'] is True
    assert by_id[settled]['account']['monthly_collectible'] is False
    assert by_id[archived]['account']['monthly_collectible'] is False
    overview = snapshot['overview']
    assert (overview['students_count'], overview['paused_students'], overview['archived_students']) == (1, 2, 1)
    assert (overview['registration_children'], overview['registration_cash'], overview['due_now']) == (1, 4000, 3000)
    assert [(row['id'], row['due_total'], row['can_pay'], row['paused']) for row in followup(client, session)] == [(owes, 3000, True, True)]

    pay(client, session, owes, 3000)
    assert followup(client, session) == []
    assert dashboard()['overview']['paused_students'] == 2
    change(owes, 'resume')
    reopened = post(client, session, 'students.restore', dict(student=archived, reason='استرجاع للمراجعة',
                    revision=by_id[archived]['revision'], account_revision=by_id[archived]['account_revision'], confirmed=True))
    assert reopened.status_code == 200, reopened.text

    restored = dashboard()
    states = {child['id']: child['enrollment_status'] for child in restored['students']}
    assert states == {current: 'active', owes: 'active', settled: 'paused', archived: 'paused'}
    overview = restored['overview']
    assert (overview['students_count'], overview['paused_students'], overview['archived_students']) == (2, 2, 0)
    assert (overview['registration_children'], overview['registration_cash'], overview['due_now']) == (2, 4000, 0)

    A.save_user(employee_name='قارئ الملفات', name='roster_reader', password='1234', permissions=['students.view'])
    login(client, 'roster_reader', '1234')
    visible = dashboard()['students']
    assert {child['id']: child['enrollment_status'] for child in visible} == states
    assert all(child['account'] is None for child in visible)


def test_restored_exempt_student_resumes_without_creating_charges(browser, monkeypatch):
    import monthly_relief
    from tests.test_calendar_collections import enroll, on, records, student

    client, conn = browser
    session = login(client)
    day = date(2026, 11, 18)
    on(monkeypatch, day)
    sid = enroll(client, session, day, name='طالب معفى يعود بعد الأرشفة', mode='exempt')
    student_debt.archive_student(sid, actor='owner')
    archived = student(client, sid)
    reopened = post(client, session, 'students.restore', dict(student=sid, reason='استرجاع الطالب للمراجعة',
                    revision=archived['revision'], account_revision=archived['account_revision'], confirmed=True))
    assert reopened.status_code == 200, reopened.text
    assert student(client, sid)['enrollment_status'] == 'paused'

    state = monthly_relief.summary(sid)
    assert state['exempt'] and state['can_resume'] and not state['can_waive']
    monthly_relief.apply(sid, action='resume', expected_revision=state['revision'], actor='owner', reason='عودة الطالب')
    current = student(client, sid)
    assert current['enrollment_status'] == 'active' and current['exempt'] is True
    for table in ('monthly_fees', 'monthly_periods', 'monthly_receipts', 'monthly_waivers'):
        assert records(conn, table) == []


def test_after_archiving_a_paused_student_due_dates_wait_until_restored(browser, monkeypatch):
    import monthly_relief
    from tests.test_calendar_collections import enroll, followup, on, pay, student

    client, conn = browser
    session = login(client)
    archived_day = datetime.now(F.BUSINESS_TZ).date()
    anchor = archived_day.replace(day=1)
    on(monkeypatch, archived_day)
    sid = enroll(client, session, anchor, name='طالب موقوف يؤرشف قبل أجل الشهر')
    state = monthly_relief.summary(sid)
    monthly_relief.apply(sid, action='pause', expected_revision=state['revision'], actor='owner', reason='إيقاف اختباري')
    assert F.projection(conn, sid)['due_now'] == 0
    student_debt.archive_student(sid, actor='owner')

    on(monkeypatch, F.anniversary(anchor, 1).replace(day=10))
    archived = student(client, sid)
    assert archived['enrollment_status'] == 'archived' and archived['account']['due'] == 0
    assert F._total_due(conn, F.today()) == 0
    assert followup(client, session) == []

    reopened = post(client, session, 'students.restore', dict(student=sid, reason='استرجاع الطالب للمراجعة',
                    revision=archived['revision'], account_revision=archived['account_revision'], confirmed=True))
    assert reopened.status_code == 200, reopened.text
    paused = student(client, sid)
    assert paused['enrollment_status'] == 'paused' and paused['account']['due'] == 3000
    assert F._total_due(conn, F.today()) == 3000
    assert tuple(followup(client, session)[0][key] for key in ('id', 'due_total', 'can_pay')) == (sid, 3000, True)
    pay(client, session, sid, 3000)
    assert F._total_due(conn, F.today()) == 0
