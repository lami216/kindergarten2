"""Status-only excused absence, preserving history and authorization on PostgreSQL."""
from datetime import timedelta
import json

import pytest
from psycopg2 import sql

import access_control as A
import attendance as AT
import monthly_finance as F
import schema_migrations as M
from tests.test_access_control import access, child
from tests.test_attendance import student, teacher
from tests.test_live_pages_http import browser, login, post


def entity(client, session, kind):
    return student(client, session) if kind == 'students' else teacher(client, session)


def payload(kind, ident, status='excused', revision=0, **values):
    return dict(kind=kind, date=str(F.today()), entries=[
        dict(person=ident, status=status, revision=revision, **values)])


def rows(conn, table):
    with conn.cursor() as cursor:
        cursor.execute(sql.SQL('SELECT * FROM {} ORDER BY 1').format(sql.Identifier(table)))
        return [dict(row) for row in cursor.fetchall()]


def all_table_rows(conn):
    """Stable full-table values, including bytea and tables without a row key."""
    with conn.cursor() as cursor:
        cursor.execute("""SELECT tablename FROM pg_tables WHERE schemaname=current_schema()
            AND tablename<>'app_schema_migrations' ORDER BY tablename""")
        tables = [row['tablename'] for row in cursor.fetchall()]
        result = {}
        for table in tables:
            cursor.execute(sql.SQL('SELECT to_jsonb(t) AS value FROM {} t').format(sql.Identifier(table)))
            result[table] = sorted(json.dumps(row['value'], sort_keys=True, ensure_ascii=False)
                                   for row in cursor.fetchall())
        return result


@pytest.mark.parametrize('kind', ['students', 'teachers'])
def test_http_excused_status_needs_no_reason_and_counts_as_absence(browser, kind):
    client, conn = browser
    session = login(client)
    ident = entity(client, session, kind)
    for offset, values in enumerate(({}, {'excuse':''}, {'excuse':'  '})):
        data = payload(kind, ident, **values)
        data['date'] = str(F.today()-timedelta(days=offset))
        result = post(client, session, 'attendance.save', data)
        assert result.status_code == 200, result.text
    history = post(client, session, 'attendance.read', dict(kind=kind, person=ident)).json()
    assert history['summary'] == dict(present=0, absent=0, excused=3, total=3,
                                    attendance_rate=0, absence_rate=100)
    assert all(row['status']=='excused' and row['excuse']=='' for row in history['items'])
    table = AT.KINDS[kind][0]
    with conn.cursor() as cursor:
        cursor.execute('SELECT actor,action FROM record_changes WHERE table_name=%s ORDER BY change_id', (table,))
        assert [dict(row) for row in cursor.fetchall()] == [dict(actor='owner', action='created')]*3


@pytest.mark.parametrize('kind', ['students', 'teachers'])
def test_service_omitted_reason_preserves_old_reason_and_noop_revision(browser, kind):
    client, conn = browser
    session = login(client)
    ident = entity(client, session, kind)
    profile = A.refresh(conn)
    assert AT.save(conn, payload(kind, ident, excuse='  إذن طبي سابق  '), profile)['saved'] == 1
    before = rows(conn, AT.KINDS[kind][0])
    audit = rows(conn, 'record_changes')
    AT.save(conn, payload(kind, ident, revision=1), profile)
    assert rows(conn, AT.KINDS[kind][0]) == before
    assert rows(conn, 'record_changes') == audit
    # Cancellation retains the saved explanation; restoration without an
    # optional explanation restores the same historical information.
    AT.save(conn, payload(kind, ident, status='', revision=1), profile)
    cancelled = rows(conn, AT.KINDS[kind][0])[0]
    assert cancelled['cancelled_at'] is not None and cancelled['excuse']=='إذن طبي سابق'
    AT.save(conn, payload(kind, ident, revision=2), profile)
    restored = rows(conn, AT.KINDS[kind][0])[0]
    assert restored['cancelled_at'] is None and restored['excuse']=='إذن طبي سابق'
    assert restored['revision'] == 3
    # Explicit corrections remain possible for existing API integrations.
    AT.save(conn, payload(kind, ident, revision=3, excuse=''), profile)
    changed = rows(conn, AT.KINDS[kind][0])[0]
    assert changed['excuse']=='' and changed['revision']==4
    history = rows(conn, 'record_changes')[-1]
    assert history['before_state']['excuse']=='إذن طبي سابق'
    assert history['after_state']['excuse']==''


@pytest.mark.parametrize('kind', ['students', 'teachers'])
def test_status_only_permission_boundaries_and_failed_batch_rollback(browser, kind):
    client, conn = browser
    owner = login(client)
    ident = entity(client, owner, kind)
    other = entity(client, owner, kind)
    resource = AT.KINDS[kind][3]
    A.save_user(employee_name='مسجل الحضور فقط', name='optional_attendance_worker',
                password='1234', permissions=[resource+'.create'])
    worker = login(client, 'optional_attendance_worker', '1234')
    assert post(client, worker, 'attendance.save', payload(kind, ident)).status_code == 200
    original = rows(conn, AT.KINDS[kind][0])
    audit = rows(conn, 'record_changes')
    assert post(client, worker, 'attendance.save', payload(kind, ident, status='present', revision=1)).status_code == 403
    assert post(client, worker, 'attendance.save', payload(kind, ident, status='', revision=1)).status_code == 403
    batch = payload(kind, other)
    batch['entries'].append(dict(person='zzzz_missing', status='excused', revision=0))
    rejected = post(client, worker, 'attendance.save', batch)
    assert rejected.status_code == 422, rejected.text
    assert rows(conn, AT.KINDS[kind][0]) == original
    assert rows(conn, 'record_changes') == audit


def test_schema21_upgrade22_preserves_rows_reasons_cash_users_and_other_constraints(browser, access, monkeypatch):
    client, conn = browser
    session = login(client)
    for kind in ('students', 'teachers'):
        ident = entity(client, session, kind)
        saved = post(client, session, 'attendance.save', payload(kind, ident, excuse='سبب تاريخي محفوظ'))
        assert saved.status_code == 200, saved.text
    A.save_user(employee_name='قارئ الحضور', name='retained_attendance_reader', password='1234',
                permissions=['student_attendance.view', 'teacher_attendance.view'])
    # Compatibility services can create legacy terms after schema21. An
    # attendance-only upgrade must not reapply the earlier billing adoption.
    legacy, created = child()
    assert created
    legacy_account = next(row for row in rows(conn, 'monthly_accounts') if row['student_id']==legacy)
    assert legacy_account['calendar_due_day'] is None and legacy_account['due_at_period_end'] is False
    with conn.cursor() as cursor:
        for table in ('student_attendance', 'teacher_attendance'):
            # Reconstruct exactly the source version21 rule, and an unrelated
            # local check that this narrowly scoped migration must retain.
            cursor.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} CHECK(status<>'excused' OR length(btrim(excuse))>0)").format(
                sql.Identifier(table), sql.Identifier(table+'_check')))
            cursor.execute(sql.SQL('ALTER TABLE {} ADD CONSTRAINT {} CHECK(length(excuse)<=1000)').format(
                sql.Identifier(table), sql.Identifier(table+'_excuse_length_check')))
        cursor.execute('DELETE FROM app_schema_migrations WHERE version>=22')
        cursor.execute('INSERT INTO app_schema_migrations(version) VALUES(21) ON CONFLICT DO NOTHING')
    before = all_table_rows(conn)
    migration = access[1]()
    try:
        real_migrate = AT.migrate
        def fail_after_ddl(connection):
            real_migrate(connection)
            raise RuntimeError('Isolated failure after attendance DDL')
        with monkeypatch.context() as patch:
            patch.setattr(AT, 'migrate', fail_after_ddl)
            with pytest.raises(RuntimeError, match='Isolated failure'):
                M.upgrade(migration)
        assert all_table_rows(conn) == before
        with conn.cursor() as cursor:
            cursor.execute('SELECT MAX(version) AS version FROM app_schema_migrations')
            assert cursor.fetchone()['version'] == 21
            for table in ('student_attendance', 'teacher_attendance'):
                cursor.execute('SELECT conname FROM pg_constraint WHERE conrelid=%s::regclass', (table,))
                assert table+'_check' in [row['conname'] for row in cursor.fetchall()]
        assert M.upgrade(migration)
        assert not M.upgrade(migration)
    finally:
        migration.close()
    after = all_table_rows(conn)
    assert after == before, [table for table in before.keys() | after.keys()
                             if before.get(table) != after.get(table)]
    with conn.cursor() as cursor:
        cursor.execute('SELECT MAX(version) AS version FROM app_schema_migrations')
        assert cursor.fetchone()['version'] == M.VERSION
        for table in ('student_attendance', 'teacher_attendance'):
            cursor.execute('SELECT conname,contype FROM pg_constraint WHERE conrelid=%s::regclass', (table,))
            constraints = {row['conname']:row['contype'] for row in cursor.fetchall()}
            assert table+'_check' not in constraints
            assert constraints[table+'_status_check']=='c'
            assert constraints[table+'_excuse_length_check']=='c'
            assert 'u' in constraints.values()
    for kind in ('students', 'teachers'):
        ident = entity(client, session, kind)
        assert post(client, session, 'attendance.save', payload(kind, ident)).status_code == 200
