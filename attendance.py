"""Separate, audited daily registers. Unmarked days are never absences."""
from datetime import date, datetime, timedelta
from urllib.parse import quote
from psycopg2 import sql
import access_control as A
import record_history as H
import records as R
import monthly_finance as F

KINDS = {'students': ('student_attendance','students','student_id','student_attendance'),
         'teachers': ('teacher_attendance','teachers','national_id','teacher_attendance')}
STATUSES = {'present','absent','excused'}


def migrate(conn):
    with conn.cursor() as c:
        c.execute('ALTER TABLE teachers ADD COLUMN IF NOT EXISTS department_id INTEGER REFERENCES school_departments(department_id) ON DELETE RESTRICT')
        for table, entity, pk, _ in KINDS.values():
            c.execute(sql.SQL('''CREATE TABLE IF NOT EXISTS {} (
                attendance_id BIGSERIAL PRIMARY KEY, person_id VARCHAR(20) NOT NULL REFERENCES {}({}) ON DELETE RESTRICT,
                on_date DATE NOT NULL, status TEXT NOT NULL CHECK(status IN ('present','absent','excused')),
                excuse TEXT NOT NULL DEFAULT '', department_id INTEGER REFERENCES school_departments(department_id) ON DELETE RESTRICT,
                department_name TEXT NOT NULL DEFAULT '', revision BIGINT NOT NULL DEFAULT 1,
                cancelled_at TIMESTAMPTZ, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE(person_id,on_date))''').format(
                    sql.Identifier(table),sql.Identifier(entity),sql.Identifier(pk)))
            # Schema 22 removes only the original, automatically named rule
            # requiring a reason. Existing attendance, reasons and audit rows
            # are retained; status validity and person/day uniqueness remain.
            c.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT IF EXISTS {}').format(
                sql.Identifier(table),sql.Identifier(table+'_check')))
            c.execute(sql.SQL('CREATE INDEX IF NOT EXISTS {} ON {}(on_date) WHERE cancelled_at IS NULL').format(
                sql.Identifier(table+'_date'),sql.Identifier(table)))


def kind_config(kind):
    if not isinstance(kind,str) or kind not in KINDS: raise ValueError('اختر سجل الطلاب أو المعلمين.')
    return KINDS[kind]


def day(value):
    try: value=date.fromisoformat(value)
    except (TypeError,ValueError): raise ValueError('تاريخ الحضور غير صحيح.') from None
    if not date(1990,1,1)<=value<=F.today(): raise ValueError('لا يمكن تسجيل حضور بتاريخ مستقبلي أو غير صالح.')
    return value


def percentages(counts):
    counts={k:int(counts.get(k,0)) for k in ('present','absent','excused')}
    total=sum(counts.values())
    return {**counts,'total':total,'attendance_rate':round(counts['present']*100/total,1) if total else None,
            'absence_rate':round((counts['absent']+counts['excused'])*100/total,1) if total else None}


# Resolve service dates from the pause ledger, including resumed accounts.
# A resume also carries its original cutoff for older restored accounts.
PAUSED_STUDENTS = sql.SQL('''WITH transitions AS (
        SELECT h.student_id,h.audit_id,v.effective_on::date AS effective_on,v.paused
        FROM monthly_audit h CROSS JOIN LATERAL (VALUES
            (CASE h.action WHEN 'subscription_paused' THEN h.after_state->>'paused_on'
               WHEN 'subscription_resumed' THEN h.after_state->>'resumed_on'
               WHEN 'student_restored_for_review' THEN h.after_state->>'departure_on' END,
             h.action<>'subscription_resumed'),
            (CASE WHEN h.action='subscription_resumed' THEN h.before_state->>'paused_on' END,TRUE)
        ) AS v(effective_on,paused)
        WHERE h.action IN ('subscription_paused','subscription_resumed','student_restored_for_review')
            AND (%(students)s::varchar[] IS NULL OR h.student_id=ANY(%(students)s))
            AND v.effective_on::date<=%(day)s
    ), latest AS (
        SELECT DISTINCT ON (student_id) student_id,paused FROM transitions
        ORDER BY student_id,effective_on DESC,audit_id DESC,paused
    )
    SELECT a.student_id FROM monthly_accounts a LEFT JOIN latest l USING(student_id)
    WHERE (%(students)s::varchar[] IS NULL OR a.student_id=ANY(%(students)s))
        AND (a.archived_at IS NULL OR (a.archived_at AT TIME ZONE 'Africa/Nouakchott')::date>%(day)s)
        AND (l.paused OR (a.subscription_paused_on IS NULL AND a.departure_on<=%(day)s))''')


def daily(conn, data=None):
    """Today's aggregate only, with the same eligible roster as daily read.

    Client dates/filters never change this home summary. Unmarked people are
    reported separately, not counted as absent or included in percentages.
    No names, portraits, excuses or historical attendance are returned.
    """
    # Capture the clock before the business date: crossing midnight between
    # these reads only causes one harmless early refresh, not a stale 24h view.
    now = datetime.now(F.BUSINESS_TZ)
    on = F.today()
    midnight = datetime.combine(now.date()+timedelta(days=1), datetime.min.time(), tzinfo=F.BUSINESS_TZ)
    refresh_after_ms = max(1000, min(86401000, int((midnight-now).total_seconds()*1000)+1000))
    result = dict(date=on, refresh_after_ms=refresh_after_ms, students=None, teachers=None)
    with conn.cursor() as c:
        # Read the actual session grants once; reports/student-file access is
        # not a substitute for either attendance register's view permission.
        profile = A.current(c, lock=False)
        allowed = [kind for kind, (_, _, _, resource) in KINDS.items()
                   if A.allowed(profile, resource+'.view')]
        if not allowed:
            raise A.AccessDenied('ليس لديك صلاحية لتنفيذ هذا الإجراء.')
        for kind in allowed:
            table, entity, pk, _ = KINDS[kind]
            begins = 'birth_date' if kind == 'students' else 'hire_date'
            pause_filter=sql.SQL('')
            if kind == 'students':
                pause_filter=sql.SQL(' AND (a.person_id IS NOT NULL OR p.student_id NOT IN ({}))').format(PAUSED_STUDENTS)
            # The unique person/day key keeps each eligible person in exactly
            # one row. All sections share this denominator; no averaged rates.
            c.execute(sql.SQL('''SELECT COUNT(*) AS roster_total,
                    COUNT(*) FILTER(WHERE a.status='present') AS present,
                    COUNT(*) FILTER(WHERE a.status='absent') AS absent,
                    COUNT(*) FILTER(WHERE a.status='excused') AS excused
                FROM {} p LEFT JOIN {} a ON a.person_id=p.{}
                    AND a.on_date=%(day)s AND a.cancelled_at IS NULL
                WHERE p.archived_at IS NULL AND (p.{} IS NULL OR p.{}<=%(day)s){}''').format(
                    sql.Identifier(entity), sql.Identifier(table), sql.Identifier(pk),
                    sql.Identifier(begins), sql.Identifier(begins),pause_filter),dict(day=on,students=None))
            counts = c.fetchone()
            summary = percentages(counts)
            roster_total = int(counts['roster_total'])
            unmarked = roster_total-summary['total']
            result[kind] = dict(summary, roster_total=roster_total,
                                unmarked=unmarked, complete=unmarked == 0)
    return result


def overview(conn, data):
    """Saved person-day attendance for the selected day, week and month.

    Unlike today's active-roster home card, historical aggregates retain
    subsequently archived people and their section at the time of recording.
    Unmarked dates and presumed school days never enter the denominator.
    """
    kind = data.get('kind')
    table, _, _, resource = kind_config(kind)
    on = day(data.get('date'))
    selected = data.get('department_id')
    department = None
    if selected not in (None, ''):
        if isinstance(selected, bool) or not isinstance(selected, (int, str)):
            raise ValueError('اختر قسمًا صحيحًا.')
        value = str(selected).strip()
        if not value or len(value) > 10 or not value.isdecimal():
            raise ValueError('اختر قسمًا صحيحًا.')
        department = int(value)
        if not 1 <= department <= 2147483647:
            raise ValueError('اختر قسمًا صحيحًا.')
    starts = dict(day=on, week=on-timedelta(days=on.weekday()), month=on.replace(day=1))
    with conn.cursor() as c:
        A.require(c, resource+'.view', lock=False)
        if department is not None:
            # An archived section may still have legitimate attendance in a
            # past period; current placement never relabels those records.
            c.execute('SELECT department_id FROM school_departments WHERE department_id=%s', (department,))
            if not c.fetchone():
                raise ValueError('اختر قسمًا صحيحًا.')
        c.execute(sql.SQL('''WITH ranges(period,starts,ends) AS (VALUES
                ('day',%s::date,%s::date),('week',%s::date,%s::date),('month',%s::date,%s::date))
            SELECT r.period,r.starts,r.ends,
                COUNT(*) FILTER(WHERE a.status='present') AS present,
                COUNT(*) FILTER(WHERE a.status='absent') AS absent,
                COUNT(*) FILTER(WHERE a.status='excused') AS excused,
                COUNT(DISTINCT a.on_date) AS recorded_days
            FROM ranges r LEFT JOIN {} a ON a.on_date BETWEEN r.starts AND r.ends
                AND a.cancelled_at IS NULL AND (%s::integer IS NULL OR a.department_id=%s)
            GROUP BY r.period,r.starts,r.ends''').format(sql.Identifier(table)),
            (on,on,starts['week'],on,starts['month'],on,department,department))
        rows = {row['period']:row for row in c.fetchall()}
    periods = {key:dict(start=starts[key],end=on,summary=percentages(rows[key]),
                        recorded_days=int(rows[key]['recorded_days'])) for key in starts}
    return dict(kind=kind, date=on, department=department, periods=periods)


def summaries(conn,kind,start=None,end=None):
    table,_,_,resource=kind_config(kind)
    if not A.can(resource+'.view'): return {}
    with conn.cursor() as c:
        c.execute(sql.SQL('''SELECT person_id,COUNT(*) FILTER(WHERE status='present') AS present,
            COUNT(*) FILTER(WHERE status='absent') AS absent,COUNT(*) FILTER(WHERE status='excused') AS excused
            FROM {} WHERE cancelled_at IS NULL AND (%s::date IS NULL OR on_date>=%s)
            AND (%s::date IS NULL OR on_date<=%s) GROUP BY person_id''').format(sql.Identifier(table)),(start,start,end,end))
        return {r['person_id']:percentages(r) for r in c.fetchall()}


def read(conn,data):
    table,entity,pk,resource=kind_config(data.get('kind'))
    with conn.cursor() as c:
        A.require(c,resource+'.view')
        person=data.get('person')
        if person:
            if not isinstance(person,str) or len(person)>20:raise ValueError('الملف غير صحيح.')
            c.execute(sql.SQL('SELECT {} FROM {} WHERE {}=%s').format(sql.Identifier(pk),sql.Identifier(entity),sql.Identifier(pk)),(person,))
            if not c.fetchone(): raise ValueError('الملف غير موجود.')
            # Bounded, newest-first history; no truncation of totals.
            try: page=int(data.get('page',1))
            except (ValueError,TypeError):raise ValueError('صفحة غير صحيحة.') from None
            if not 1<=page<=100000: raise ValueError('صفحة غير صحيحة.')
            c.execute(sql.SQL('SELECT COUNT(*) AS n FROM {} WHERE person_id=%s AND cancelled_at IS NULL').format(sql.Identifier(table)),(person,))
            total=c.fetchone()['n']
            c.execute(sql.SQL('SELECT * FROM {} WHERE person_id=%s AND cancelled_at IS NULL ORDER BY on_date DESC LIMIT 30 OFFSET %s').format(sql.Identifier(table)),(person,(page-1)*30))
            return dict(items=[dict(r) for r in c.fetchall()],total=total,page=page,pages=max(1,(total+29)//30),
                        summary=summaries(conn,data['kind']).get(person,percentages({})))
        on=day(data.get('date'))
        c.execute(sql.SQL('SELECT * FROM {} WHERE on_date=%s').format(sql.Identifier(table)),(on,))
        records={r['person_id']:dict(r) for r in c.fetchall()}
        if entity=='students':
            c.execute(sql.SQL('''SELECT s.student_id AS id,s.full_name AS name,
                sd.department_id,d.name AS department,p.revision AS photo_revision,p.image_data IS NOT NULL AS photo_present
                FROM students s LEFT JOIN student_photos p USING(student_id) LEFT JOIN student_departments sd USING(student_id)
                LEFT JOIN school_departments d USING(department_id)
                WHERE s.archived_at IS NULL AND (s.birth_date IS NULL OR s.birth_date<=%(day)s)
                    AND (s.student_id NOT IN ({}) OR s.student_id=ANY(%(marked)s))
                ORDER BY s.full_name,s.student_id''').format(PAUSED_STUDENTS),
                dict(day=on,students=None,marked=[ident for ident,row in records.items() if not row['cancelled_at']]))
        else:
            c.execute('''SELECT t.national_id AS id,t.full_name AS name,
                t.department_id,d.name AS department,COALESCE(t.display_national_id,t.national_id) AS identity
                FROM teachers t LEFT JOIN school_departments d USING(department_id) WHERE t.archived_at IS NULL AND (t.hire_date IS NULL OR t.hire_date<=%s) ORDER BY t.full_name,t.national_id''',(on,))
        roster=[{**dict(r),'entry':records.get(r['id'])} for r in c.fetchall()]
        if entity=='students':
            for row in roster:
                present=row.pop('photo_present');revision=row.pop('photo_revision') or 0
                row['photo']={'revision':revision,'data':('/api/attendance-photo/'+quote(row['id'],safe='')+'?v='+str(revision)) if present else None}
        month=on.replace(day=1)
        return dict(date=on,items=roster,summaries=summaries(conn,data['kind'],month,on),period_start=month,period_end=on)


def photo(conn, person):
    """Portrait only for an active student, independently of full file access."""
    with conn.cursor() as c:
        A.require(c,'student_attendance.view',lock=False)
        c.execute('''SELECT p.image_data FROM student_photos p JOIN students s USING(student_id)
            WHERE p.student_id=%s AND s.archived_at IS NULL''',(person,))
        row=c.fetchone()
        return bytes(row['image_data']) if row and row['image_data'] else None


def save(conn,data,profile):
    table,entity,pk,resource=kind_config(data.get('kind')); on=day(data.get('date'))
    entries=data.get('entries')
    if not isinstance(entries,list) or not entries or len(entries)>1000:raise ValueError('حدد من 1 إلى 1000 سجل للحفظ.')
    normalized={}
    for item in entries:
        if not isinstance(item,dict):raise ValueError('بيانات الحضور غير صحيحة.')
        ident=item.get('person');status=item.get('status');excuse=item.get('excuse','')
        if not isinstance(ident,str) or not ident or len(ident)>20 or ident in normalized:raise ValueError('تكرار أو خطأ في اختيار الملف.')
        if status not in STATUSES|{''}:raise ValueError('حالة الحضور غير صحيحة.')
        if not isinstance(excuse,str) or len(excuse)>1000:raise ValueError('العذر حتى 1000 حرف.')
        excuse=excuse.strip() if status=='excused' else ''
        if type(item.get('revision')) is not int or item['revision']<0:raise ValueError('أعد تحميل سجل الحضور.')
        normalized[ident]=(status,excuse,item['revision'],'excuse' in item)
    with conn.cursor() as c:
        A.require(c,resource+'.view')
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('attendance:'+table+':'+str(on),))
        H.context(c,profile['username'],str(data.get('reason') or 'تحديث سجل الحضور اليومي')[:2000])
        for ident,(status,excuse,revision,has_excuse) in sorted(normalized.items()):
            # Entity lock prevents a concurrent archive from accepting new attendance.
            c.execute(sql.SQL('SELECT * FROM {} WHERE {}=%s FOR SHARE').format(sql.Identifier(entity),sql.Identifier(pk)),(ident,))
            person=c.fetchone()
            if not person:raise ValueError('الملف غير موجود؛ حدّث القائمة.')
            c.execute(sql.SQL('SELECT * FROM {} WHERE person_id=%s AND on_date=%s FOR UPDATE').format(sql.Identifier(table)),(ident,on))
            old=c.fetchone();cancelled=not status
            # The simplified status-only UI has no reason field. Omitting
            # that field must not erase an earlier explanation on an unchanged
            # excused record (including restoration of its cancelled entry).
            if old and status=='excused' and old['status']=='excused' and not has_excuse:
                excuse=old['excuse']
            if old and old['revision']!=revision:raise ValueError('تغيّر حضور أحد الأشخاص من جلسة أخرى؛ أعد تحميل اليوم قبل الحفظ.')
            if not old and revision:raise ValueError('تغيّر السجل؛ أعد تحميل اليوم.')
            if not old and cancelled:continue
            action='delete' if cancelled else 'edit' if old else 'create'
            A.require(c,resource+'.'+action)
            if person['archived_at'] and (not old or on>person['archived_at'].date()):raise ValueError('لا يمكن تسجيل حضور جديد لملف مؤرشف.')
            if entity=='students' and not old:
                # Lock in the same order as pause/resume. Read its ledger in a
                # new statement after the lock so waiting sees the committed change.
                c.execute('SELECT student_id FROM monthly_accounts WHERE student_id=%s FOR SHARE',(ident,))
                c.execute(PAUSED_STUDENTS,dict(day=on,students=[ident]))
                if c.fetchone():
                    raise ValueError('الاشتراك متوقف في هذا التاريخ؛ لا يمكن تسجيل حضور جديد.')
            begins=person.get('hire_date') if entity=='teachers' else person.get('birth_date')
            if begins and on<begins:raise ValueError('التاريخ أقدم من تاريخ التوظيف أو ميلاد الطالب.')
            if old:
                if (not old['cancelled_at'] and old['status']==status and old['excuse']==excuse) or (old['cancelled_at'] and cancelled):continue
                c.execute(sql.SQL('''UPDATE {} SET status=CASE WHEN %s='' THEN status ELSE %s END,excuse=CASE WHEN %s='' THEN excuse ELSE %s END,
                    cancelled_at=CASE WHEN %s THEN now() ELSE NULL END,revision=revision+1,updated_at=now() WHERE attendance_id=%s''').format(sql.Identifier(table)),
                    (status,status,status,excuse,cancelled,old['attendance_id']))
            else:
                if entity=='students':
                    c.execute('SELECT d.department_id,d.name FROM student_departments sd JOIN school_departments d USING(department_id) WHERE student_id=%s',(ident,))
                else:c.execute('SELECT department_id,name FROM school_departments WHERE department_id=%s',(person['department_id'],))
                department=c.fetchone() or {}
                c.execute(sql.SQL('INSERT INTO {}(person_id,on_date,status,excuse,department_id,department_name) VALUES(%s,%s,%s,%s,%s,%s)').format(sql.Identifier(table)),
                    (ident,on,status,excuse,department.get('department_id'),department.get('name') or ''))
    conn.commit()
    return {'saved':len(normalized)}
