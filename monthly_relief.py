"""Selective non-cash tuition relief and reversible subscription pauses."""
import uuid

import access_control as A
import db
import monthly_finance as F
import record_history as H
import student_debt as D


def migrate(conn):
    with conn.cursor() as c:
        c.execute("""ALTER TABLE monthly_accounts
            ADD COLUMN IF NOT EXISTS paused_periods INTEGER[] NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS subscription_paused_on DATE;
            ALTER TABLE monthly_receipts ADD COLUMN IF NOT EXISTS target_period_id BIGINT
                REFERENCES monthly_periods(period_id) ON DELETE RESTRICT;""")


def _months(c, student, account, day):
    c.execute("""SELECT p.period_id,p.starts,p.ends,p.price,
        COALESCE((SELECT SUM(x.amount) FROM monthly_allocations x
            JOIN monthly_receipts r USING(receipt_id) WHERE x.period_id=p.period_id
            AND x.active AND r.state='active'),0) AS paid,
        COALESCE((SELECT SUM(w.amount) FROM monthly_waivers w WHERE w.period_id=p.period_id),0) AS waived,
        COALESCE((SELECT SUM(w.amount) FROM monthly_waivers w WHERE w.period_id=p.period_id
            AND w.after_state->>'scope'='subscription_month'),0) AS restorable
        FROM monthly_periods p WHERE p.student_id=%s
            AND date_trunc('month',p.starts)<=date_trunc('month',%s::date)
            AND (%s::date IS NULL OR date_trunc('month',p.starts)<=date_trunc('month',%s::date))
        ORDER BY p.period_no DESC""",
        (student,day,account['departure_on'],account['departure_on']))
    return [dict(id=row['period_id'], start=row['starts'], end=row['ends'],
                 due_date=F.period_due(account,row,day), price=int(row['price']),
                 paid=int(row['paid']), waived=int(row['waived']),
                 restorable=int(row['restorable']),
                 remaining=int(row['price']-row['paid']-row['waived'])) for row in c.fetchall()]


def _summary(conn, c, student, child, account, day, profile):
    F._due_started(c,student,account,as_of=day)
    months = _months(c,student,account,day)
    paused_on = account['departure_on']
    archived = bool(child['archived_at'] or account['archived_at'])
    exempt = account['status']=='exempt'
    can_edit = A.allowed(profile,'accounts.edit') and not archived
    can_relieve = can_edit and not exempt and A.allowed(profile,'accounts.delete')
    revision = F._hash({'account':dict(account),'months':months,'day':day,
                        'ledger_revision':F.receipt_revision(conn,student),'archived':archived})
    return dict(revision=revision,paused=bool(paused_on),paused_on=paused_on,archived=archived,
                exempt=exempt,months=months,can_pause=can_edit and not exempt and not paused_on,
                can_resume=can_edit and bool(paused_on),can_waive=can_relieve,can_restore=can_relieve)


def _locked_summary(conn, c, student, profile):
    # Lock both identities in archive/restore order. All financial writes
    # serialize on the same account row before changing a balance.
    c.execute('SELECT archived_at FROM students WHERE student_id=%s FOR KEY SHARE',(student,))
    child=c.fetchone()
    if not child:
        raise ValueError('الطالب غير موجود.')
    account=F._lock(c,student,for_payment=False)
    day=F.today()
    return _summary(conn,c,student,child,account,day,profile),account,day


def summary(student_id):
    """Read an authorized review of the relevant months and their current balances."""
    conn=db.new_transaction_connection()
    try:
        with conn.cursor() as c:
            A.require(c,'payments.view')
            profile=A.require(c,'accounts.view')
            result,_,_=_locked_summary(conn,c,student_id,profile)
        conn.commit()
        return result
    finally:
        conn.close()


def _waive(c, student, months, *, actor, reason, day, revision):
    rows=[dict(month, ident=None, period_id=month['id']) for month in months]
    return D.waive_in_transaction(c,student,rows,actor=actor,reason=reason,token=str(uuid.uuid4()),
                                 fingerprint=revision,day=day,scope='subscription_month')


def _restore(c, student, ids, *, actor, reason):
    c.execute("""DELETE FROM monthly_waivers WHERE student_id=%s AND period_id=ANY(%s)
        AND after_state->>'scope'='subscription_month' RETURNING *""",(student,ids))
    waivers=[dict(row) for row in c.fetchall()]
    restored=sum(int(row['amount']) for row in waivers)
    F._audit(c,student,None,'subscription_months_restored',actor,{'waivers':waivers,'amount':restored},
             {'month_ids':ids,'restored':restored,'cash':0},reason)
    return restored


def _calendar_index(anchor, day):
    return (day.year-anchor.year)*12+day.month-anchor.month


def _resume(c, student, account, *, actor, reason, day):
    anchor=account['start_date']
    cutoff=account['departure_on']
    return_index=_calendar_index(anchor,day)
    if not 0<=return_index<1199:
        raise ValueError('تاريخ استئناف الاشتراك خارج نطاق الأشهر المسموح.')
    paused_index=max(0,_calendar_index(anchor,cutoff))
    first_skipped=paused_index+int(F.anniversary(anchor,paused_index)<=cutoff)
    c.execute('SELECT period_no FROM monthly_periods WHERE student_id=%s',(student,))
    issued={row['period_no'] for row in c.fetchall()}
    skipped=set(account['paused_periods'])
    skipped.update(set(range(first_skipped,return_index))-issued)
    c.execute("""UPDATE monthly_accounts SET departure_on=NULL,subscription_paused_on=NULL,
        paused_periods=%s WHERE student_id=%s""",(sorted(skipped),student))
    # The return month can be selected and paid immediately, even if its
    # normal anniversary date is later in that same calendar month.
    if account['status']=='regular' and return_index not in issued:
        c.execute("""INSERT INTO monthly_periods(student_id,period_no,starts,ends,price)
            VALUES(%s,%s,%s,%s,%s)""",(student,return_index,F.anniversary(anchor,return_index),
                F.anniversary(anchor,return_index+1),F._tariffs(c)['tuition']))
    F._audit(c,student,None,'subscription_resumed',actor,{'paused_on':cutoff},
             {'resumed_on':day,'cash':0},reason)


def apply(student_id, *, action, period_ids=(), expected_revision, actor, reason):
    """Apply the reviewed selection and lifecycle option as one transaction."""
    if action not in ('waive','restore','pause','resume'):
        raise ValueError('اختر إجراء الاشتراك الصحيح.')
    if not isinstance(period_ids,(tuple,list)) or len(period_ids)>1200 or any(
            type(i) is not int or not 0<i<=2**63-1 for i in period_ids):
        raise ValueError('اختر أشهر الاشتراك من القائمة.')
    ids=sorted(set(period_ids))
    if (not ids and action in ('waive','restore')) or (ids and action=='resume'):
        raise ValueError('اختر الأشهر المناسبة للإجراء.')
    reason=str(reason or '').strip()
    if not reason:
        raise ValueError('اكتب سبب تغيير الاشتراك.')
    conn=db.new_transaction_connection()
    try:
        with conn.cursor() as c:
            A.require(c,'payments.view')
            A.require(c,'accounts.view')
            profile=A.require(c,'accounts.edit')
            actor=profile['username']
            if ids:
                A.require(c,'accounts.delete')
            state,account,day=_locked_summary(conn,c,student_id,profile)
            if state['revision']!=expected_revision:
                raise ValueError('تغيّر الاشتراك منذ فتحه؛ حدّث الأشهر وراجع التغيير من جديد.')
            if not state[f'can_{action}']:
                raise ValueError('حالة حساب الطالب لا تسمح بهذا الإجراء الآن.')
            selected=[month for month in state['months'] if month['id'] in ids]
            balance='restorable' if action=='restore' else 'remaining'
            if len(selected)!=len(ids) or any(month[balance]<=0 for month in selected):
                raise ValueError('بعض الأشهر المختارة غير متاحة؛ راجع الاشتراك من جديد.')
            H.context(c,actor,reason)
            waived=restored=0
            if action=='restore':
                restored=_restore(c,student_id,ids,actor=actor,reason=reason)
            elif selected:
                waived=_waive(c,student_id,selected,actor=actor,reason=reason,day=day,
                              revision=expected_revision)
            if action=='pause':
                A.require(c,'accounts.edit')
                c.execute("""UPDATE monthly_accounts SET departure_on=%s,subscription_paused_on=%s
                    WHERE student_id=%s""",(day,day,student_id))
                F._audit(c,student_id,None,'subscription_paused',actor,{},
                         {'paused_on':day,'waived':waived,'cash':0},reason)
            elif action=='resume':
                _resume(c,student_id,account,actor=actor,reason=reason,day=day)
        conn.commit()
        return dict(waived=waived,restored=restored)
    finally:
        conn.close()
