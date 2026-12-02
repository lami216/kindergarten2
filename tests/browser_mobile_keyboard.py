"""Mobile-layout keyboard regressions through the private real TLS services.

KG_MOBILE_KEYBOARD_STATE points to an owned qa_home_attendance fixture. Mobile
Chromium emulation, viewport/visualViewport resize and composition events test
DOM stability; this does not claim to open a native Android software keyboard.
--baseline-root may serve unchanged older assets to reproduce the four bugs
without replacing application files. Typing scenarios discard their drafts;
dedicated no-reason save cases cancel only their private historical test marks.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid

import httpx
from playwright.async_api import async_playwright, expect
from tests.date_entry_helpers import fill_field
from tests.qa_home_attendance import owned_state


ROOT=Path(__file__).resolve().parents[1]
ASSETS=('live/attendance-session.js','live/workspace.js','live/people.js','preview.js')


async def sign_in(page,state,language):
    await page.goto(state['origin'],wait_until='networkidle')
    if language=='fr':
        await page.locator('[data-language=fr]').click()
    await page.locator('#live-login [name=username]').fill(state['username'])
    await page.locator('#live-login [name=password]').fill(state['password'])
    await page.locator('#preview-enter').click()
    await expect(page.locator('#preview-login')).to_be_hidden()


async def go(page,target):
    if target in ('student-attendance','teacher-attendance'):
        await go(page,'students' if target=='student-attendance' else 'teachers')
        await page.locator('#open-student-attendance' if target=='student-attendance' else '[data-person-nav="teacher-attendance"]').click()
        return
    if page.viewport_size['width']<769 and await page.locator('#menu').get_attribute('aria-expanded')!='true':
        await page.locator('#menu').click()
    await page.locator(f'nav [data-page="{target}"]').click()


async def discard_navigation(page,target):
    await go(page,target)
    if await page.locator('#draft-navigation-dialog').is_visible():
        await page.locator('[data-draft-discard]').click()


async def probe(page,selector):
    await page.locator(selector).focus()
    await page.locator(selector).evaluate('''(node,selector)=>{
        window.__keyboardProbe={node,selector};
    }''',selector)


async def probe_state(page):
    return await page.evaluate('''()=>{const p=window.__keyboardProbe,n=p.node;
        return {connected:n.isConnected,same:document.querySelector(p.selector)===n,
            active:document.activeElement===n,value:n.value,start:n.selectionStart,end:n.selectionEnd};}''')


async def stable(page,value,caret=None,active=True):
    actual=await probe_state(page)
    assert actual['connected'] and actual['same'],{'reason':'input node was replaced','state':actual}
    assert actual['active']==active,{'reason':'focus changed','state':actual}
    assert actual['value']==value,{'reason':'input value changed','state':actual}
    if caret is not None:
        assert (actual['start'],actual['end'])==(caret,caret),{'reason':'caret changed','state':actual}


async def keyboard_height(page,height):
    await page.set_viewport_size(dict(width=page.viewport_size['width'],height=height))
    await page.evaluate('''()=>{window.dispatchEvent(new Event('resize'));
        window.visualViewport?.dispatchEvent(new Event('resize'));}''')
    await page.wait_for_timeout(230)


async def ime_insert(page,text,end=True):
    await page.evaluate('''({text,end})=>{
        const n=window.__keyboardProbe.node,a=n.selectionStart,b=n.selectionEnd;
        n.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true,data:''}));
        n.value=n.value.slice(0,a)+text+n.value.slice(b);
        n.setSelectionRange(a+text.length,a+text.length);
        n.dispatchEvent(new CompositionEvent('compositionupdate',{bubbles:true,data:text}));
        n.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertCompositionText',data:text,isComposing:true}));
        if(end)n.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true,data:text}));
    }''',dict(text=text,end=end))


async def first_visible(page):
    return await page.evaluate('''()=>{
        const s=document.querySelector('#roll-scroll'),b=s.getBoundingClientRect();
        return [...document.querySelectorAll('[data-roll-row]')].find(r=>{
            const v=r.getBoundingClientRect();return v.bottom>b.top+2&&v.top<b.bottom-2;
        })?.dataset.rollRow;
    }''')


async def assert_visible_person(page,ident):
    actual=await page.locator(f'[data-roll-row="{ident}"]').evaluate('''r=>{
        const b=document.querySelector('#roll-scroll').getBoundingClientRect(),v=r.getBoundingClientRect();
        return {visible:v.bottom>b.top+2&&v.top<b.bottom-2,top:v.top,bottom:v.bottom,scrollTop:b.top,scrollBottom:b.bottom};
    }''')
    assert actual['visible'],{'reason':'previous first visible person was lost on repagination',**actual}


async def page_to_person(page,ident):
    target=await page.evaluate('''id=>Math.floor(rollFiltered().findIndex(r=>r.id===id)/rollPageSize())+1''',ident)
    for _ in range(12):
        current=await page.evaluate('attendanceState.rollPage')
        if current==target:return
        await page.locator(f'[data-roll-page="{1 if target>current else -1}"]').click()
    raise AssertionError('Could not reach the retained draft through the attendance pager')


async def open_baseline_roll(page,kind):
    await go(page,'student-attendance' if kind=='students' else 'teacher-attendance')
    await expect(page.locator('#start-attendance')).to_be_enabled()
    await page.locator('#start-attendance').click()
    await expect(page.locator('#roll-dialog')).to_be_visible()
    await page.locator('[data-roll-page="1"]').click()
    row=page.locator('[data-roll-row]').first
    ident=await row.get_attribute('data-roll-row')
    await row.locator('[data-roll-status=excused]').click()
    selector=f'[data-roll-excuse="{ident}"]'
    await expect(page.locator(selector)).to_be_visible()
    await page.locator(selector).fill('')
    await probe(page,selector)
    return ident,selector


async def open_roll(page,kind):
    await go(page,'student-attendance' if kind=='students' else 'teacher-attendance')
    await expect(page.locator('#start-attendance')).to_be_enabled()
    await page.locator('#start-attendance').click()
    await expect(page.locator('#roll-dialog')).to_be_visible()
    await page.locator('[data-roll-page="1"]').click()
    row=page.locator('[data-roll-row]').first
    ident=await row.get_attribute('data-roll-row')
    await row.locator('[data-roll-status=excused]').click()
    await expect(page.locator(f'[data-roll-person="{ident}"][data-roll-status=excused]')).to_have_attribute('aria-pressed','true')
    await expect(page.locator('[data-roll-excuse],[data-att-excuse],.roll-excuse')).to_have_count(0)
    await expect(page.locator('#roll-dialog input[required],#roll-dialog textarea[required]')).to_have_count(0)
    await page.locator('#roll-search').fill('')
    await probe(page,'#roll-search')
    return ident,'#roll-search'


async def close_roll(page):
    await page.locator('#roll-dialog [data-roll-exit]').click()
    await expect(page.locator('#discard-attendance')).to_be_visible()
    await page.locator('#discard-attendance').click()
    await expect(page.locator('#roll-dialog')).not_to_be_visible()


def seed(state):
    api=httpx.Client(base_url=state['origin'],verify=False,timeout=30)
    response=api.post('/api/login',json=dict(username=state['username'],password=state['password']),headers={'Origin':state['origin']})
    assert response.status_code==200,'Private fixture login failed'
    headers={'Origin':state['origin'],'X-CSRF-Token':api.get('/api/session').json()['csrf']}
    def call(operation,data):
        r=api.post('/api/'+operation,json=data,headers=headers)
        assert r.status_code==200,f'Private fixture seed failed: {operation}, status={r.status_code}'
        return r.json()
    snapshot=api.get('/api/snapshot').json()
    section=snapshot['departments'][0]['id']
    student_names={s['name'] for s in snapshot['students']}
    for i in range(16):
        name=f'Keyboard لوحة student {i+1:02d}'
        if name not in student_names:
            call('students.create',dict(department_id=section,name=name,birth='2022-01-01',gender='ذكر',
                mother='Synthetic keyboard parent',motherPhone='22556677',mode='exempt',amount='0',
                registration=False,gilet=False,request_token=str(uuid.uuid4())))
    teacher_names={t['name'] for t in snapshot['teachers']}
    for i in range(18):
        name=f'Keyboard لوحة teacher {i+1:02d}'
        if name not in teacher_names:
            call('tools.change',dict(table='teachers',mode='create',confirmed=True,reason='Private keyboard regression seed',
                request_token=str(uuid.uuid4()),values=dict(full_name=name,national_id='KB'+uuid.uuid4().hex[:12],
                    salary='12000',hire_date='2026-09-01',department_id=section)))
    for label in ('Alice','Boris'):
        name='Keyboard archive '+label
        if name not in student_names:
            ident=call('students.create',dict(department_id=section,name=name,birth='2022-01-01',gender='ذكر',
                mother='Synthetic archive parent',motherPhone='22556678',mode='exempt',amount='0',
                registration=False,gilet=False,request_token=str(uuid.uuid4())))['id']
            current=next(s for s in api.get('/api/snapshot').json()['students'] if s['id']==ident)
            call('records.change',dict(type='students',id=ident,mode='cancel',confirmed=True,
                reason='Private keyboard archive fixture',revision=current['revision'],values={},request_token=str(uuid.uuid4())))
    expense_names={e['category'] for e in snapshot['expenses']}
    for category in ('Keyboard stationery','Keyboard transport'):
        if category not in expense_names:
            call('expenses.create',dict(category=category,amount='100',paid='100',payee='Synthetic keyboard vendor',
                date=state['business_day'],notes='Private isolated regression fixture',request_token=str(uuid.uuid4())))
    current=api.get('/api/snapshot').json()
    special=next((d for d in current['departments'] if d['name']=='Keyboard no reason'),None)
    special_id=special['id'] if special else call('departments.create',dict(name='Keyboard no reason'))['id']
    child=next((s for s in current['students'] if s['name']=='Keyboard no-reason student'),None)
    child_id=child['id'] if child else call('students.create',dict(department_id=special_id,
        name='Keyboard no-reason student',birth='2022-01-01',gender='ذكر',mother='Synthetic no reason parent',
        motherPhone='22556679',mode='exempt',amount='0',registration=False,gilet=False,request_token=str(uuid.uuid4())))['id']
    instructor=next((t for t in current['teachers'] if t['name']=='Keyboard no-reason teacher'),None)
    teacher_id=instructor['id'] if instructor else call('tools.change',dict(table='teachers',mode='create',confirmed=True,
        reason='Private no reason fixture',request_token=str(uuid.uuid4()),values=dict(full_name='Keyboard no-reason teacher',
            national_id='KR'+uuid.uuid4().hex[:12],salary='12000',hire_date='2026-09-01',department_id=special_id)))['id']
    return api,headers,dict(department=special_id,students=child_id,teachers=teacher_id)


def saved_state(api,headers,state):
    snapshot=api.get('/api/snapshot').json()
    data={key:snapshot[key] for key in ('receipts','expenses')}
    data['paid']={s['id']:s['account']['paid'] if s.get('account') else None for s in snapshot['students']}
    data['registers']={}
    for kind in ('students','teachers'):
        response=api.post('/api/attendance.read',json=dict(kind=kind,date=state['business_day']),headers=headers)
        assert response.status_code==200
        data['registers'][kind]={r['id']:r['entry'] for r in response.json()['items']}
    return data


async def attendance_case(page,kind,lang,passed,out):
    ident,selector=await open_roll(page,kind)
    value='لوحة' if lang=='ar' else 'Keyboard'
    await page.locator(selector).press_sequentially(value,delay=30)
    await stable(page,value,len(value))
    for height in (510,844,490,844):
        await keyboard_height(page,height)
        await stable(page,value,len(value))
    assert await page.locator(selector).evaluate('(n)=>parseFloat(getComputedStyle(n).fontSize)>=16')
    assert not await page.evaluate('document.documentElement.scrollWidth>innerWidth+1')
    await page.screenshot(path=str(out/f'roll-search-{lang}-{kind}-390.png'),full_page=True)
    await page.locator(selector).evaluate('(n)=>n.setSelectionRange(2,2)')
    await keyboard_height(page,510)
    await stable(page,value,2)
    inserted='و' if lang=='ar' else 'é'
    await page.keyboard.insert_text(inserted)
    value=value[:2]+inserted+value[2:]
    await stable(page,value,3)
    passed(f'{lang}-{kind}:excused_needs_no_reason_and_search_keeps_node_focus_caret_on_keyboard_cycles')

    # A genuine capacity change is postponed while the user is typing.
    value='لوحة' if lang=='ar' else 'Keyboard'
    await page.locator(selector).fill(value)
    await page.locator('[data-roll-page="1"]').click()
    await probe(page,selector)
    anchor=await first_visible(page)
    old_size=await page.evaluate('rollPageSize()')
    await page.set_viewport_size(dict(width=820,height=510))
    await page.wait_for_timeout(230)
    await stable(page,value,len(value))
    assert await page.evaluate('attendanceState.rollRenderedSize')==old_size
    assert await page.evaluate('(id)=>attendanceState.drafts.get(id).status',ident)=='excused'
    await page.locator(selector).evaluate('(n)=>n.blur()')
    await page.wait_for_timeout(280)
    assert await page.evaluate('attendanceState.rollRenderedSize===rollPageSize()')
    await assert_visible_person(page,anchor)
    assert await page.evaluate('(id)=>attendanceState.drafts.get(id).status',ident)=='excused'
    passed(f'{lang}-{kind}:rotation_waits_for_blur_then_repages_without_losing_visible_person_or_draft')

    # Composition may outlive focus. No repagination may detach its target.
    await page.set_viewport_size(dict(width=390,height=844))
    await page.wait_for_timeout(260)
    await page.locator(selector).scroll_into_view_if_needed()
    await probe(page,selector)
    await page.locator(selector).evaluate('(n)=>n.setSelectionRange(n.value.length,n.value.length)')
    marker='عذر' if lang=='ar' else 'été'
    await ime_insert(page,marker,end=False)
    value+=marker
    await page.set_viewport_size(dict(width=820,height=510))
    await page.wait_for_timeout(230)
    await stable(page,value,len(value))
    await page.locator(selector).evaluate('(n)=>n.blur()')
    await page.wait_for_timeout(230)
    await stable(page,value,len(value),active=False)
    await page.evaluate('''text=>window.__keyboardProbe.node.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true,data:text}))''',marker)
    await page.wait_for_timeout(280)
    assert await page.evaluate('attendanceState.rollRenderedSize===rollPageSize()')
    assert await page.evaluate('(id)=>attendanceState.drafts.get(id).status',ident)=='excused'
    passed(f'{lang}-{kind}:ime_target_survives_resize_and_blur_until_composition_finishes')
    await close_roll(page)


async def common_case(page,lang,passed):
    await go(page,'expenses')
    await expect(page.locator('#expense-form')).to_be_visible()
    form=page.locator('#expense-form')
    for name,value in {'category':'Unsaved keyboard draft','amount':'1234.5','payee':'Draft vendor'}.items():
        await form.locator(f'[name="{name}"]').fill(value)
    await form.locator('[name=status]').select_option('partial')
    await form.locator('[name=paid]').fill('100')
    await fill_field(form.locator('[name=date]'),'2026-11-17')
    await form.locator('details').evaluate('(d)=>d.open=true')
    await form.locator('[name=notes]').fill('Unsaved private note')
    draft=await form.evaluate('(f)=>Object.fromEntries(new FormData(f))')
    await form.evaluate('(f)=>window.__expenseDraftForm=f')
    await probe(page,'#expense-search')
    await page.locator('#expense-search').press_sequentially('Keyboard',delay=30)
    await stable(page,'Keyboard',8)
    await keyboard_height(page,500)
    await stable(page,'Keyboard',8)
    assert await form.evaluate('(f)=>f===window.__expenseDraftForm')
    assert await form.evaluate('(f)=>Object.fromEntries(new FormData(f))')==draft
    await page.locator('#expense-search').evaluate('(n)=>n.setSelectionRange(3,3)')
    await ime_insert(page,'é')
    await stable(page,'Keyéboard',4)
    assert await form.evaluate('(f)=>Object.fromEntries(new FormData(f))')==draft
    await page.locator('#expense-search').fill('stationery')
    await expect(page.locator('#expense-rows')).to_contain_text('Keyboard stationery')
    await expect(page.locator('#expense-rows')).not_to_contain_text('Keyboard transport')
    passed(f'{lang}:expense_search_keeps_node_caret_ime_and_every_unsaved_form_field')

    await discard_navigation(page,'students')
    await page.locator('#open-archive').click()
    await probe(page,'#archive-search')
    await page.locator('#archive-search').press_sequentially('Alice',delay=30)
    await stable(page,'Alice',5)
    await keyboard_height(page,844)
    await stable(page,'Alice',5)
    await expect(page.locator('#archive-rows [data-archive-profile]')).to_have_count(1)
    await expect(page.locator('#archive-rows')).to_contain_text('Keyboard archive Alice')
    await page.locator('#archive-search').evaluate('(n)=>n.setSelectionRange(2,2)')
    await ime_insert(page,'é')
    await stable(page,'Aléice',3)
    await expect(page.locator('#archive-rows [data-archive-profile]')).to_have_count(0)
    await page.locator('#archive-search').fill('Boris')
    await expect(page.locator('#archive-rows')).to_contain_text('Keyboard archive Boris')
    passed(f'{lang}:archive_search_keeps_original_node_focus_caret_and_filters_correctly')

    await go(page,'payments')
    await page.locator('[data-finance=payment]').click()
    selected=await page.evaluate('students.find(s=>!s.cancelled&&!s.exempt)?.id')
    await page.locator('#payment-student').select_option(selected)
    await expect(page.locator('#pay-amount')).to_be_visible()
    await page.locator('#pay-amount').fill('1250')
    await fill_field(page.locator('#pay-date'),'2026-11-17')
    await page.locator('#payment-preview-button').click()
    await expect(page.locator('#pay-preview .payment-preview')).to_be_visible()
    preview_text=await page.locator('#pay-preview').inner_text()
    await page.locator('#pay-preview').evaluate('(p)=>window.__paymentDraftPreview=p')
    await page.locator('#payment-form').evaluate('(f)=>window.__paymentDraftForm=f')
    await probe(page,'#payment-search')
    name=await page.evaluate('(id)=>students.find(s=>s.id===id).name',selected)
    for query in (name,'No matching child '+uuid.uuid4().hex[:5],''):
        await page.locator('#payment-search').fill('')
        await page.locator('#payment-search').press_sequentially(query,delay=15)
        await stable(page,query,len(query))
        assert await page.locator('#payment-form').evaluate('(f)=>f===window.__paymentDraftForm')
        await expect(page.locator('#pay-amount')).to_have_value('1250')
        await expect(page.locator('#pay-date')).to_have_value('2026-11-17')
        await expect(page.locator('#payment-student')).to_have_value(selected)
        assert await page.locator('#pay-preview').evaluate('(p)=>p===window.__paymentDraftPreview')
        assert await page.locator('#pay-preview').inner_text()==preview_text
    await keyboard_height(page,510)
    await stable(page,'',0)
    other=await page.evaluate('students.find(s=>!s.cancelled&&!s.exempt&&s.id!==receiptChild)?.id')
    await page.locator('#payment-student').select_option(other)
    assert not await page.evaluate('window.__paymentDraftForm.isConnected')
    await expect(page.locator('#pay-amount')).to_have_value('')
    passed(f'{lang}:payment_search_preserves_selected_child_amount_date_and_only_explicit_change_resets')

    await discard_navigation(page,'students')
    await probe(page,'#student-search')
    await page.locator('#student-search').press_sequentially('Keyboard',delay=20)
    await keyboard_height(page,844)
    await stable(page,'Keyboard',8)
    await page.locator('#add-student').click()
    await probe(page,'#student-form [name=name]')
    value='اسم مسودة' if lang=='ar' else 'Élève brouillon'
    await page.locator('#student-form [name=name]').press_sequentially(value,delay=25)
    await keyboard_height(page,510)
    await stable(page,value,len(value))
    await discard_navigation(page,'dashboard')
    passed(f'{lang}:student_search_and_unsaved_registration_text_keep_focus_on_keyboard_height_change')


async def save_without_reason_case(page,state,api,headers,people,kind,lang,passed,out):
    ident=people[kind]
    on='2026-11-15'
    def entry():
        response=api.post('/api/attendance.read',json=dict(kind=kind,date=on),headers=headers)
        assert response.status_code==200
        return next(row['entry'] for row in response.json()['items'] if row['id']==ident)
    previous=entry()
    assert previous is None or previous['cancelled_at'],'Never overwrite an existing active fixture mark'
    requests=[]
    def captured(request):
        if request.url.endswith('/api/attendance.save'):
            requests.append(request.post_data_json)
    page.on('request',captured)
    try:
        await go(page,'student-attendance' if kind=='students' else 'teacher-attendance')
        await expect(page.locator('#start-attendance')).to_be_enabled()
        await fill_field(page.locator('#attendance-date'),on)
        await page.wait_for_function('(on)=>attendanceState?.date===on',arg=on)
        await page.locator('#attendance-department').select_option(str(people['department']))
        await page.locator('#start-attendance').click()
        await expect(page.locator('[data-roll-row]')).to_have_count(1)
        await page.locator(f'[data-roll-person="{ident}"][data-roll-status=excused]').click()
        await expect(page.locator('[data-roll-excuse],[data-att-excuse],.roll-excuse')).to_have_count(0)
        await expect(page.locator('#roll-dialog input[required],#roll-dialog textarea[required]')).to_have_count(0)
        await page.screenshot(path=str(out/f'no-reason-{lang}-{kind}.png'),full_page=True)
        await page.locator('#roll-review').click()
        async with page.expect_response(lambda response:response.url.endswith('/api/attendance.save')) as saved:
            await page.locator('#roll-save').click()
        assert (await saved.value).status==200,'Saving excused status without a reason failed'
        await expect(page.locator('#roll-dialog')).not_to_be_visible()
        assert len(requests)==1 and len(requests[0]['entries'])==1
        sent=requests[0]['entries'][0]
        assert sent['person']==ident and sent['status']=='excused' and 'excuse' not in sent
        actual=entry()
        assert actual['status']=='excused' and actual['excuse']=='' and actual['cancelled_at'] is None
    finally:
        actual=entry()
        if actual and actual['cancelled_at'] is None:
            cancelled=api.post('/api/attendance.save',json=dict(kind=kind,date=on,
                entries=[dict(person=ident,status='',revision=actual['revision'])],
                reason='Cancel private no-reason regression mark'),headers=headers)
            assert cancelled.status_code==200,'Private test mark cleanup failed'
    assert entry()['cancelled_at'] is not None
    passed(f'{lang}-{kind}:excused_status_without_reason_saves_through_real_ui_then_private_mark_is_cancelled')


async def historical_reason_case(page,state,api,headers,before,passed):
    ident,original=next((ident,row) for ident,row in before['registers']['students'].items()
        if row and row['status']=='excused' and row.get('excuse'))
    child=next(s for s in api.get('/api/snapshot').json()['students'] if s['id']==ident)
    def entry():
        response=api.post('/api/attendance.read',json=dict(kind='students',date=state['business_day']),headers=headers)
        assert response.status_code==200
        return next(r['entry'] for r in response.json()['items'] if r['id']==ident)
    try:
        await go(page,'students')
        await page.locator('#student-search').fill(child['name'])
        await page.locator(f'[data-profile="{ident}"]').click()
        await page.locator(f'[data-att-history=students][data-person="{ident}"]').click()
        await page.locator(f'[data-att-correct="{original["attendance_id"]}"]').click()
        form=page.locator('#attendance-correction')
        await expect(form.locator('[name=excuse]')).to_have_count(0)
        await expect(form).to_contain_text(original['excuse'])
        await expect(form.locator('[name=status]')).to_have_value('excused')
        await form.locator('[name=reason]').fill('Verify unchanged historical attendance status')
        await form.locator('[name=confirmed]').check()
        async with page.expect_response(lambda response:response.url.endswith('/api/attendance.save')) as saved:
            await form.locator('button.primary').click()
        assert (await saved.value).status==200
        await expect(page.locator('#record-dialog')).not_to_be_visible()
        assert entry()==original,'A same-status correction changed the stored historical explanation'
    finally:
        actual=entry()
        if actual and any(actual[k]!=original[k] for k in ('status','excuse','cancelled_at')):
            restored=api.post('/api/attendance.save',json=dict(kind='students',date=state['business_day'],
                entries=[dict(person=ident,status=original['status'],excuse=original['excuse'],revision=actual['revision'])],
                reason='Restore private historical explanation fixture'),headers=headers)
            assert restored.status_code==200
    passed('historical_reason_is_readonly_and_same_status_correction_preserves_original_record')


async def baseline_cases(browser,state,baseline,results):
    async def context():
        c=await browser.new_context(ignore_https_errors=True,viewport=dict(width=390,height=844),is_mobile=True,has_touch=True)
        p=await c.new_page()
        def override(body):
            async def old(route):
                await route.fulfill(status=200,content_type='text/javascript',body=body)
            return old
        for asset in ASSETS:
            source=baseline/('docs/preview.js' if asset=='preview.js' else asset)
            await p.route('**/'+asset+'*',override(source.read_text(encoding='utf-8')))
        await sign_in(p,state,'ar')
        return c,p
    c,p=await context()
    try:
        await open_baseline_roll(p,'students')
        await p.keyboard.insert_text('عذر')
        await keyboard_height(p,500)
        observed=await probe_state(p)
        assert not observed['connected'] and not observed['active'],observed
        results.append(dict(case='baseline_excuse_resize_detaches_focused_input',observed=observed))
    finally:await c.close()
    for target,selector in (('expenses','#expense-search'),('archives','#archive-search')):
        c,p=await context()
        try:
            if target=='archives':
                await go(p,'students');await p.locator('#open-archive').click()
            else:
                await go(p,target)
                await p.locator('#expense-form [name=category]').fill('Unsaved baseline draft')
            await probe(p,selector)
            await p.keyboard.insert_text('K')
            observed=await probe_state(p)
            assert not observed['connected'],observed
            if target=='expenses':
                assert await p.locator('#expense-form [name=category]').input_value()==''
            results.append(dict(case='baseline_'+target+'_search_replaces_input',observed=observed))
        finally:await c.close()
    c,p=await context()
    try:
        await go(p,'payments')
        await p.locator('[data-finance=payment]').click()
        selected=await p.evaluate('students.find(s=>!s.cancelled&&!s.exempt)?.id')
        await p.locator('#payment-student').select_option(selected)
        await p.locator('#pay-amount').fill('1250')
        await p.locator('#payment-form').evaluate('(f)=>window.__oldPayment=f')
        await p.locator('#payment-search').press_sequentially('K')
        assert not await p.evaluate('window.__oldPayment.isConnected')
        results.append(dict(case='baseline_payment_search_replaces_financial_draft',observed=dict(formDetached=True)))
    finally:await c.close()


async def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-root',type=Path)
    args=parser.parse_args()
    path=Path(os.environ.get('KG_MOBILE_KEYBOARD_STATE',os.environ.get('KG_DAILY_STATE',ROOT.parent/'mobile-keyboard-qa'/'state.json')))
    state=owned_state(path.resolve().parent)
    api,headers,people=seed(state)
    before=saved_state(api,headers,state)
    assert any(row and row.get('excuse') for rows in before['registers'].values() for row in rows.values()),'Fixture must retain genuine historical reasons'
    out=Path(os.environ.get('KG_MOBILE_KEYBOARD_OUT',ROOT/'visual-evidence'/'mobile-keyboard'))
    out.mkdir(parents=True,exist_ok=True)
    results,errors=[],[]
    def passed(case):results.append(case)
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='chrome' if sys.platform=='win32' else None)
        page=None
        try:
            if args.baseline_root:
                await baseline_cases(browser,state,args.baseline_root.resolve(),results)
            else:
                for lang in ('ar','fr'):
                    for kind in ('students','teachers'):
                        context=await browser.new_context(ignore_https_errors=True,viewport=dict(width=390,height=844),is_mobile=True,has_touch=True)
                        page=await context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
                        await sign_in(page,state,lang)
                        assert await page.locator('html').get_attribute('dir')==('rtl' if lang=='ar' else 'ltr')
                        await attendance_case(page,kind,lang,passed,out)
                        await context.close()
                    context=await browser.new_context(ignore_https_errors=True,viewport=dict(width=390,height=844),is_mobile=True,has_touch=True)
                    page=await context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
                    await sign_in(page,state,lang)
                    await common_case(page,lang,passed)
                    await context.close()
                assert not errors,errors
                assert saved_state(api,headers,state)==before,'Typing or discarding drafts changed original saved records'
                # Two explicit save tests use dedicated people/a historical
                # day. Their marks are cancelled, never added to the original
                # fixture's current-day attendance or its financial records.
                for kind,lang in (('students','ar'),('teachers','fr')):
                    context=await browser.new_context(ignore_https_errors=True,viewport=dict(width=390,height=844),is_mobile=True,has_touch=True)
                    page=await context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
                    await sign_in(page,state,lang)
                    await save_without_reason_case(page,state,api,headers,people,kind,lang,passed,out)
                    await context.close()
                context=await browser.new_context(ignore_https_errors=True,viewport=dict(width=390,height=844),is_mobile=True,has_touch=True)
                page=await context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
                await sign_in(page,state,'ar')
                await historical_reason_case(page,state,api,headers,before,passed)
                await context.close()
                assert not errors,errors
            assert saved_state(api,headers,state)==before,'Typing or discarding drafts changed saved attendance or financial records'
        except BaseException:
            if page and not page.is_closed():await page.screenshot(path=str(out/'failure.png'),full_page=True)
            raise
        finally:
            name='baseline-results.json' if args.baseline_root else 'results.json'
            asset_root=args.baseline_root.resolve() if args.baseline_root else ROOT
            hashes={asset:hashlib.sha256((asset_root/('docs/preview.js' if asset=='preview.js' else asset)).read_bytes()).hexdigest() for asset in ASSETS}
            (out/name).write_text(json.dumps(dict(passed=results,javascript_errors=errors,
                asset_sha256=hashes,
                coverage='Mobile Chromium layout/visualViewport/IME simulation; native Android keyboard not exercised.'),ensure_ascii=False,indent=2),encoding='utf-8')
            await browser.close();api.close()
    print(json.dumps(dict(passed=results,javascript_errors=errors),ensure_ascii=False))


if __name__=='__main__':asyncio.run(main())
