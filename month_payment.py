"""Allocate a receipt to one issued tuition month when explicitly selected."""
import monthly_finance as F


def period_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError('اختر شهرًا صالحًا للدفعة.')
    return value


def _periods(cursor, account, selected=None, *, historical=False):
    cursor.execute('''SELECT p.period_id AS id,p.starts AS start,p.ends AS end,p.price,
        COALESCE((SELECT SUM(a.amount) FROM monthly_allocations a
          JOIN monthly_receipts r USING(receipt_id)
          WHERE a.period_id=p.period_id AND a.active AND r.state='active'),0) AS paid,
        COALESCE((SELECT SUM(w.amount) FROM monthly_waivers w
          WHERE w.period_id=p.period_id),0) AS waived
        FROM monthly_periods p WHERE p.student_id=%(student)s
          AND (%(period)s::bigint IS NULL OR p.period_id=%(period)s)
        ORDER BY p.period_no''', dict(student=account['student_id'], period=selected))
    return [dict(row, remaining=row['price']-row['paid']-row['waived']) for row in cursor.fetchall()
            if historical or F.period_collectible(account,row['start'])]


def options(conn, student):
    with conn.cursor() as cursor:
        cursor.execute('SELECT * FROM monthly_accounts WHERE student_id=%s', (student,))
        account = cursor.fetchone()
        if not account or account['archived_at'] or account['status'] != 'regular':
            return []
        return [dict(id=row['id'], start=row['start'], remaining=row['remaining'])
                for row in _periods(cursor, account) if row['remaining'] > 0]


def _target(cursor, account, selected, cash, *, historical=False):
    periods = _periods(cursor, account, period_id(selected), historical=historical)
    row = periods[0] if periods else None
    validate_balance(row,cash)
    return row


def validate_balance(row, cash):
    remaining = row['price']-row['paid']-row['waived'] if row is not None else 0
    if remaining <= 0:
        raise ValueError('هذا الشهر غير متاح للدفع. اختر شهرًا عليه رصيد متبقٍ.')
    if cash > remaining:
        raise ValueError('المبلغ أكبر من المتبقي على الشهر المختار.')


def preview(conn, student, selected, cash):
    with conn.cursor() as cursor:
        account = F._lock(cursor, student)
        month = _target(cursor, account, selected, cash)
        tariff = F._tariffs(cursor)['tuition']
        revision = F.receipt_revision(conn, student)
    return dict(amount=cash, revision=revision, tariff=tariff,
                months=[dict(start=month['start'], end=month['end'], price=month['price'],
                             previously_paid=month['paid'], waived=month['waived'], allocating=cash)])


def allocate(cursor, receipt, account, selected, cash, *, historical=False):
    """Caller holds the same account lock used by month waivers and other receipts."""
    month = _target(cursor, account, selected, cash, historical=historical)
    cursor.execute('''INSERT INTO monthly_allocations(receipt_id,period_id,amount)
        VALUES(%s,%s,%s)''', (receipt, month['id'], cash))
