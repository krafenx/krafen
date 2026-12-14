'use strict';

const byId = id => document.getElementById(id);
const messages = {
    invalid_fields: 'Проверь имя и длину пароля или заполненные поля.',
    name_taken: 'Имя занято или зарезервировано. Выбери другое.',
    invalid_invite: 'Код неверный, уже использован или истёк.',
    bad_login: 'Неверное имя или пароль.',
    signed_out: 'Сессия истекла. Обнови страницу и войди снова.',
    missing: 'Профиль недоступен.'
};

function notice(text, error = false) {
    byId('notice').textContent = text;
    byId('notice').classList.toggle('error', error);
}

async function api(path, method = 'GET', body) {
    const response = await fetch('/api/members/' + path, {
        method, cache: 'no-store',
        headers: body ? { 'Content-Type': 'application/json' } : {},
        body: JSON.stringify(body)
    });
    const data = await response.json().catch(() => null);
    if (response.status === 429) throw Error('Слишком много попыток. Подожди минуту.');
    if (!response.ok || !data) throw Error(messages[data?.detail] || 'Запрос не выполнен. Попробуй ещё раз.');
    return data;
}

async function perform(button, action) {
    button.disabled = true;
    notice('');
    try {
        await action();
    } catch (error) {
        notice(error instanceof TypeError ? 'Сервер недоступен. Попробуй ещё раз.' : error.message, true);
    } finally {
        button.disabled = false;
    }
}

function mode(register) {
    byId('invitation').hidden = byId('rules').hidden = !register;
    const fields = byId('auth').elements;
    fields.code.disabled = !register;
    fields.code.required = register;
    fields.password.autocomplete = register ? 'new-password' : 'current-password';
    byId('enter').textContent = register ? 'Создать профиль' : 'Войти';
    for (const id of ['register', 'login']) {
        const active = (id === 'register') === register;
        byId(id).classList.toggle('active', active);
        byId(id).setAttribute('aria-pressed', String(active));
    }
    notice('');
}

byId('login').onclick = () => mode(false);
byId('register').onclick = () => mode(true);
byId('auth').onsubmit = event => {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(event.currentTarget));
    perform(byId('enter'), async () => {
        await api('code' in body ? 'register' : 'login', 'POST', body);
        location.replace('/account');
    });
};

byId('edit').onsubmit = event => {
    event.preventDefault();
    const form = event.currentTarget;
    const body = Object.fromEntries(new FormData(form));
    body.public = form.elements.public.checked;
    perform(form.querySelector('button'), async () => {
        await api('me', 'PUT', body);
        notice(body.public ? 'Профиль и коллекции доступны по ссылке.' : 'Профиль и коллекции видны только тебе.');
    });
};

byId('logout').onclick = () => perform(byId('logout'), async () => {
    await api('logout', 'POST');
    location.replace('/account');
});
byId('issue').onclick = () => perform(byId('issue'), async () => {
    const data = await api('invites', 'POST');
    byId('code').textContent = data.code;
});

function showCollections(username) {
    const nav = byId('collections');
    for (const link of nav.querySelectorAll('[data-section]')) {
        link.href = '/' + username + '/' + link.dataset.section;
    }
    nav.hidden = false;
}

async function load() {
    const slug = location.pathname.split('/')[1].toLowerCase();
    if (!['account', 'account.html'].includes(slug)) {
        const { member } = await api('profile/' + encodeURIComponent(slug));
        showCollections(member.username);
        byId('heading').textContent = member.display_name;
        document.title = member.display_name + ' · krafen';
        byId('handle').textContent = '/' + member.username;
        byId('bio').textContent = member.bio;
        byId('bio').hidden = !member.bio;
        byId('back').href = '/account';
        byId('back').textContent = 'Мой профиль';
        notice('');
        return;
    }

    const { member } = await api('me');
    if (member) {
        showCollections(member.username);
        const form = byId('edit');
        form.elements.display_name.value = member.display_name;
        form.elements.bio.value = member.bio;
        form.elements.public.checked = Boolean(member.public);
        byId('handle').textContent = '/' + member.username;
        byId('preview').href = '/' + member.username;
        form.hidden = false;
        notice('');
    } else {
        mode(location.hash === '#register');
        byId('auth').hidden = false;
    }
    const admin = await fetch('/api/admin', { cache: 'no-store' }).then(r => r.json()).catch(() => null);
    if (admin?.ok && admin.profile === 'krafen') {
        byId('signup-link').textContent = location.host + '/account#register';
        byId('invites').hidden = false;
        if (location.hash === '#invites') byId('invites').scrollIntoView();
    } else if (location.hash === '#invites') {
        notice('Приглашения доступны владельцу сайта после входа в админку.');
    }
}

window.addEventListener('pageshow', event => {
    if (event.persisted) location.reload();
});
load().catch(error => notice(error.message, true));
