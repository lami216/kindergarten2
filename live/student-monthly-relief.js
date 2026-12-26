/* Month-specific adjustments and subscription status from the student file. */
'use strict';

const reliefText = (key, params) => I18N.tr(`monthlyRelief.${key}`, params);
const reliefAmount = amount => I18N.tr('ui.256481ee805d', {p0: money(amount)});
const reliefMonthFormat = new Intl.DateTimeFormat(I18N.lang, {
    month: 'long', year: 'numeric', timeZone: 'UTC', calendar: 'gregory', numberingSystem: 'latn',
});
const reliefActions = {
    waive: {button: 'waive', note: 'waiveNote', empty: 'noUnpaid', total: 'waiveTotal', permission: 'can_waive', id: 'open-monthly-relief'},
    restore: {button: 'restore', note: 'restoreNote', empty: 'noWaivers', total: 'restoreTotal', permission: 'can_restore', id: 'restore-monthly-relief'},
    pause: {button: 'pause', note: 'pauseNote', total: 'waiveTotal', permission: 'can_pause', id: 'toggle-monthly-pause'},
    resume: {button: 'resume', note: 'resumeNote', permission: 'can_resume', id: 'toggle-monthly-pause'},
};

function reliefActionButton(student, action) {
    const option = reliefActions[action];
    return `<button type="button" class="secondary" id="${option.id}" data-monthly-relief="${action}" data-student="${esc(student.id)}">${reliefText(option.button)}</button>`;
}

const reliefProfile = profile;
profile = function () {
    const html = reliefProfile();
    const student = students.find(item => item.id === profileId);
    if (!student || student.cancelled) return html;
    const template = document.createElement('template');
    template.innerHTML = html;
    const paused = studentEnrollment(student)==='paused';
    if(paused){
        const badge=template.content.querySelector('.file-identity .actions .status:last-child');
        if(badge){badge.textContent=reliefText('paused');badge.classList.add('amber');}
    }
    const panel = template.content.querySelector('.file-account');
    if (!panel || !student.account) return paused?template.innerHTML:html;
    const permissions = liveSession.user.permissions;
    const canEdit = demoActor.admin || ['accounts.view', 'accounts.edit'].every(permission => permissions.includes(permission));
    const canWaive = canEdit && (demoActor.admin || permissions.includes('accounts.delete'));
    const buttons = [];
    if (canWaive && !student.exempt) {
        buttons.push(reliefActionButton(student, 'waive'), reliefActionButton(student, 'restore'));
    }
    if (canEdit && (paused || !student.exempt)) buttons.push(reliefActionButton(student, paused ? 'resume' : 'pause'));
    if (!buttons.length && !paused) return html;
    panel.insertAdjacentHTML('beforeend', `
        <section class="monthly-relief" id="student-monthly-relief" aria-labelledby="monthly-relief-heading">
            <div class="monthly-relief-heading">
                <h3 id="monthly-relief-heading">${reliefText('heading')}</h3>
            </div>
            ${paused ? `<p class="muted">${reliefText('pausedNote')}</p>` : ''}
            ${buttons.length ? `<div class="monthly-relief-actions">${buttons.join('')}</div>` : ''}
        </section>`);
    if (paused) {
        // The new status in the account panel also covers pauses outside the archive workflow.
        const previousNotice = [...template.content.children].find(element =>
            element.classList.contains('notice-box') && element.textContent === I18N.tr('ui.b3a8a223b7cd'));
        previousNotice?.remove();
    }
    return template.innerHTML;
};

function reliefMonthRow(month, action) {
    const restoring = action === 'restore';
    const amount = restoring ? month.restorable : month.remaining;
    const name = reliefMonthFormat.format(new Date(`${month.start}T00:00:00Z`));
    const balance = restoring ? 'alreadyWaived' : 'remaining';
    const collected = month.paid ? `<small>${reliefText('alreadyPaid', {amount: reliefAmount(month.paid)})}</small>` : '';
    return `<label class="relief-month">
        <input name="period" type="checkbox" value="${esc(month.id)}" data-amount="${esc(amount)}">
        <span class="relief-month-name"><strong>${esc(name)}</strong>${collected}</span>
        <span class="relief-month-balance"><small>${reliefText(balance)}</small><strong>${esc(reliefAmount(amount))}</strong></span>
    </label>`;
}

function reliefMonthList(summary, action) {
    if (action === 'resume' || (action === 'pause' && !summary.can_waive)) return [];
    return summary.months.filter(month => (action === 'restore' ? month.restorable : month.remaining) > 0);
}

async function showMonthlyRelief(button) {
    const {student, monthlyRelief: action} = button.dataset;
    const config = reliefActions[action];
    const summary = await liveCall('student.monthly-relief.read', {id: student});
    if (!button.isConnected || profileId !== student || $('#record-dialog').open) return;
    if (summary.archived || !summary[config.permission]) {
        toast(reliefText('unavailable'), 'error');
        return;
    }
    const child = students.find(item => item.id === student);
    const months = reliefMonthList(summary, action);
    const stateAction = action === 'pause' || action === 'resume';
    const note = `<p class="muted relief-student">${esc(child.name)}</p><p class="relief-note">${reliefText(action==='resume'&&summary.exempt?'resumeExemptNote':config.note)}</p>`;
    if (!months.length && !stateAction) {
        openProtected(reliefText(config.button), `${note}<p class="relief-empty">${reliefText(config.empty)}</p>`);
        return;
    }
    const monthInputs = months.length ? `
        <fieldset class="relief-months">
            <legend>${reliefText(action === 'pause' ? 'optionalMonths' : 'chooseMonths')}</legend>
            <div class="relief-month-list">${months.map(month => reliefMonthRow(month, action)).join('')}</div>
        </fieldset>
        <div class="relief-total"><span>${reliefText(config.total)}</span>
            <output aria-live="polite">${esc(reliefAmount(0))}</output>
        </div>` : '';
    openProtected(reliefText(config.button), `${note}
        <form id="student-monthly-relief-form" data-id="${esc(student)}" data-action="${action}" data-revision="${esc(summary.revision)}">
            ${monthInputs}
            <label class="relief-reason">${I18N.tr('ui.36c0f78bca45')}
                <input name="reason" required maxlength="2000">
            </label>
            <p class="error" role="alert"></p>
            <button class="primary" type="submit" ${stateAction ? '' : 'disabled'}>${reliefText(config.button)}</button>
        </form>`);
    const form = $('#student-monthly-relief-form');
    form.addEventListener('change', event => {
        if (event.target.name !== 'period') return;
        const selected = [...form.querySelectorAll('[name="period"]:checked')];
        const sum = selected.reduce((total, checkbox) => total + Number(checkbox.dataset.amount), 0);
        form.querySelector('output').textContent = reliefAmount(sum);
        form.querySelector('button[type="submit"]').disabled = !stateAction && !selected.length;
    });
}

const reliefSubmit = liveSubmit;
liveSubmit = async function (form) {
    if (form.id !== 'student-monthly-relief-form') return reliefSubmit(form);
    const values = new FormData(form);
    const {id, action, revision} = form.dataset;
    const periodIds = values.getAll('period').map(Number);
    const reason = String(values.get('reason')).trim();
    if ((action === 'waive' || action === 'restore') && !periodIds.length) throw Error(reliefText('chooseMonths'));
    if (!reason) throw Error(reliefText('reasonRequired'));
    return liveSaved('student.monthly-relief.update', {
        id, action, revision, period_ids: periodIds, reason, confirmed: true,
    }, form);
};

document.addEventListener('click', async event => {
    const button = event.target.closest('button[data-monthly-relief]');
    if (!button) return;
    button.disabled = true;
    try {
        await showMonthlyRelief(button);
    } catch (error) {
        if (button.isConnected) toast(error.message, 'error');
    } finally {
        button.disabled = false;
    }
});

if (liveSession && liveData) render();
