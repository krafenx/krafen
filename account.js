'use strict';

const byId = id => document.getElementById(id);
const messages = {
    invalid_appearance: 'Проверь размер и формат изображений и выбранный цвет.',
    contact_unavailable: 'Действие недоступно. Проверь имя и обнови список заявок.',
    invalid_fields: 'Проверь имя и длину пароля или заполненные поля.',
    name_taken: 'Имя занято или зарезервировано. Выбери другое.',
    invalid_invite: 'Код неверный, уже использован или истёк.',
    bad_login: 'Неверное имя или пароль.',
    signed_out: 'Сессия истекла. Обнови страницу и войди снова.',
    missing: 'Профиль недоступен.'
};

let noticeTimer;
function notice(text, error = false) {
    clearTimeout(noticeTimer);
    if (text && !error && document.body.classList.contains('dashboard-mode')) {
        noticeTimer = setTimeout(() => notice(''), 5000);
    }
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

const pageTitles = {
    login: ['00', 'Вход в кабинет'],
    register: ['00', 'Регистрация по приглашению'],
    'dashboard-overview-panel': ['01', 'Личный кабинет'],
    edit: ['02', 'Профиль и видимость'],
    builder: ['03', 'Конструктор профиля'],
    appearance: ['04', 'Оформление страницы'],
    community: ['05', 'Друзья и достижения'],
    'account-connections': ['06', 'Подключения'],
    'account-security': ['07', 'Безопасность и данные'],
    invites: ['08', 'Участники и приглашения']
};

function showTitle(target) {
    const [number, label] = pageTitles[target];
    byId('page-number').textContent = number;
    byId('handle').textContent = number + ' / ' + label;
    const accent = document.createElement('span');
    accent.className = 'grad';
    const dashboard = document.body.classList.contains('dashboard-mode');
    accent.textContent = '.';
    const tab = byId('dashboard-sidebar').querySelector('[data-dashboard-target="' + target + '"]');
    const title = target === 'register' ? 'Регистрация' : target === 'login' ? 'Вход' : tab.textContent;
    if (!dashboard && target !== 'invites') byId('handle').textContent = 'Закрытая альфа';
    byId('heading').replaceChildren(title, accent);
    document.title = label + ' · krafen';
}

function mode(register) {
    document.body.classList.add('auth-mode');
    showTitle(register ? 'register' : 'login');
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

const dashMenu = byId('dash-menu');
function setMenuOpen(open) {
    dashMenu.setAttribute('aria-expanded', String(open));
    byId('dashboard-sidebar').classList.toggle('expanded', open);
}
dashMenu.onclick = () => setMenuOpen(dashMenu.getAttribute('aria-expanded') !== 'true');
document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && dashMenu.getAttribute('aria-expanded') === 'true') {
        setMenuOpen(false);
        dashMenu.focus();
    }
});

let dashboardAdminEnabled = false;
function activateDashboard(target) {
    const selected = document.getElementById(target === 'builder' ? 'edit' : target);
    if (!selected || !selected.hasAttribute('data-dashboard-panel')) return;
    if (selected.id === 'invites' && !dashboardAdminEnabled) return;
    setMenuOpen(false);
    notice('');
    for (const panel of document.querySelectorAll('[data-dashboard-panel]')) {
        panel.hidden = panel !== selected;
    }
    for (const link of document.querySelectorAll('[data-dashboard-target]')) {
        link.classList.toggle('active', link.dataset.dashboardTarget === target);
    }
    if (document.body.classList.contains('auth-mode')) byId('auth').hidden = target === 'invites';
    showTitle(target);
    const active = byId('dashboard-sidebar').querySelector('.active');
    for (const link of byId('dashboard-sidebar').querySelectorAll('a')) {
        if (link === active) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
    }
    active?.scrollIntoView?.({ inline: 'nearest', block: 'nearest' });
    byId('dashboard-overview-cards').hidden = !['edit', 'dashboard-overview-panel'].includes(target);
    document.body.dataset.panel = target;
    studio?.select(target);
    if (target === 'community') syncCommunity();
    if (target === 'builder') selected.prepend(byId('builder'));
    else if (target === 'edit') byId('visibility-help').after(byId('builder'));
    window.scrollTo(0, 0);
    history.replaceState(null, '', target === 'edit' ? '/dashboard' : '/dashboard#' + target);
}
for (const link of document.querySelectorAll('[data-dashboard-target]')) {
    link.addEventListener('click', event => {
        event.preventDefault();
        activateDashboard(link.dataset.dashboardTarget);
    });
}

window.addEventListener('hashchange', () => {
    const target = location.hash.slice(1);
    if (document.body.classList.contains('dashboard-mode') || (target === 'invites' && dashboardAdminEnabled)) {
        activateDashboard(target || 'edit');
    } else if (document.body.classList.contains('auth-mode')) {
        byId('invites').hidden = true;
        byId('auth').hidden = false;
        mode(target === 'register');
    }
});

byId('login').onclick = () => mode(false);
byId('register').onclick = () => mode(true);
byId('auth').onsubmit = event => {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(event.currentTarget));
    perform(byId('enter'), async () => {
        await api('code' in body ? 'register' : 'login', 'POST', body);
        location.replace('/dashboard');
    });
};

let studio;
function readProfile(form) {
    const body = Object.fromEntries(new FormData(form));
    body.layout = readLayout();
    body.public = form.elements.public.checked;
    body.friends_only = form.elements.friends_only.checked;
    body.spotify_public = form.elements.spotify_public.checked;
    body.statsfm_public = form.elements.statsfm_public.checked;
    body.statsfm_user_id = form.elements.statsfm_user_id.value.trim();
    body.public_sections = ['watchlist', 'gamelist', 'wishlist', 'setup'].filter(name => form.elements['section_' + name].checked);
    body.section_order = [...byId('section-order-list').children].map(item => item.dataset.section);
    body.social_links = [...byId('social-link-rows').querySelectorAll('.social-link-row')].map(row => ({
        service: row.querySelector('select').value, url: row.querySelector('input[type=url]').value.trim(),
        label: row.querySelector('[data-label]').value.trim(), mode: row.querySelector('[data-mode]').value,
        hidden: !row.querySelector('[type=checkbox]').checked
    })).filter(link => link.url);
    return body;
}

byId('edit').onsubmit = event => {
    event.preventDefault();
    const form = event.currentTarget;
    const body = readProfile(form);
    perform(form.querySelector('button[type="submit"]'), async () => {
        await api('me', 'PUT', body);
        studio?.saved(body);
        updateOverview(body);
        notice(body.public && body.friends_only ? 'Профиль доступен только друзьям.' : body.public ? 'Профиль и выбранные разделы доступны по ссылке.' : 'Профиль и коллекции видны только тебе.');
    });
};

byId('disconnect-spotify').onclick = () => perform(byId('disconnect-spotify'), async () => {
    await api('me/connections/spotify', 'DELETE');
    byId('connection-status').textContent = 'Spotify отключён.';
    byId('disconnect-spotify').hidden = true;
    const count = byId('dashboard-connections-count');
    count.textContent = String(Math.max(0, Number(count.textContent) - 1));
});

byId('logout').onclick = () => perform(byId('logout'), async () => {
    await api('logout', 'POST');
    location.replace('/dashboard');
});
byId('password-form').onsubmit = event => {
    event.preventDefault();
    const form = event.currentTarget;
    const body = Object.fromEntries(new FormData(form));
    perform(form.querySelector('button'), async () => {
        await api('me/password', 'POST', body);
        form.reset();
        notice('Пароль изменён. Другие сессии завершены.');
    });
};
byId('revoke-sessions').onclick = () => perform(byId('revoke-sessions'), async () => {
    const result = await api('me/sessions/revoke-others', 'POST', {});
    notice(`Другие сессии завершены: ${result.revoked}.`);
});
byId('delete-account').onsubmit = event => {
    event.preventDefault();
    const form = event.currentTarget;
    const body = Object.fromEntries(new FormData(form));
    const confirmUsername = body.confirm_username;
    delete body.confirm_username;
    if (confirmUsername !== form.dataset.username) {
        notice('Имя аккаунта не совпадает.', true);
        return;
    }
    if (!window.confirm('Удалить аккаунт и все четыре коллекции? Это действие нельзя отменить.')) return;
    perform(form.querySelector('button'), async () => {
        await api('me', 'DELETE', body);
        location.replace('/dashboard');
    });
};
byId('issue').onclick = () => perform(byId('issue'), async () => {
    const data = await api('invites', 'POST');
    byId('code').textContent = data.code;
    await renderInvites();
});

async function renderInvites() {
    const { invites } = await api('invites');
    const list = byId('invite-list');
    list.replaceChildren();
    if (!invites.length) {
        const empty = document.createElement('li');
        empty.textContent = 'Приглашений пока нет.';
        list.append(empty);
        return;
    }
    const statusLabels = { active: 'Действует', used: 'Использован', expired: 'Истёк', revoked: 'Отозван' };
    for (const invite of invites) {
        const row = document.createElement('li');
        const details = document.createElement('span');
        const expires = new Date(invite.expires * 1000).toLocaleString('ru-RU');
        details.textContent = `${invite.id.slice(0, 10)}… · ${statusLabels[invite.status] || invite.status} · ${expires}`;
        row.append(details);
        if (invite.status === 'active') {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn-action';
            button.textContent = 'Отозвать';
            button.setAttribute('aria-label', `Отозвать приглашение ${invite.id.slice(0, 10)}`);
            button.onclick = () => perform(button, async () => {
                await api(`invites/${invite.id}/revoke`, 'POST', {});
                await renderInvites();
                notice('Приглашение отозвано.');
            });
            row.append(button);
        }
        list.append(row);
    }
}

async function renderAlphaMetrics() {
    const { metrics, members, databases_bytes: databases, disk_free_bytes: freeBytes } = await api('admin/metrics');
    const panel = byId('alpha-metrics');
    panel.replaceChildren();
    const read = metrics.read || {};
    const write = metrics.write || {};
    const mb = bytes => `${(Number(bytes || 0) / 1024 / 1024).toFixed(1)} МиБ`;
    const gb = bytes => bytes == null ? 'Недоступно' : `${(Number(bytes) / 1024 / 1024 / 1024).toFixed(1)} ГиБ`;
    const providerRows = Object.entries(metrics)
        .filter(([key]) => key.startsWith('provider:'))
        .map(([key, value]) => [`Внешний API · ${key.slice('provider:'.length)}`,
            `ошибки 5xx ${value.http_5xx || 0} · 429 ${value.rate_limited || 0} · p95 ${value.p95_ms || 0} мс`]);
    const values = [
        ['Аккаунты', `${members.active} активных из ${members.total} (${members.suspended} приостановлено)`],
        ['Чтение коллекций · p95', `${read.p95_ms || 0} мс · выборка ${read.recent_samples || 0}`],
        ['Сохранение · p95', `${write.p95_ms || 0} мс · выборка ${write.recent_samples || 0}`],
        ['Сохранения: ошибки / конфликты / SQLite busy', `${write.error || 0} / ${write.conflict || 0} / ${write.sqlite_busy || 0}`],
        ['Чтения с ошибкой / SQLite busy', `${read.error || 0} / ${read.sqlite_busy || 0}`],
        ['auth.db + WAL/SHM', mb(databases['auth.db'])],
        ['krafen.db + WAL/SHM', mb(databases['krafen.db'])],
        ['Свободно на диске', gb(freeBytes)],
        ...providerRows
    ];
    for (const [label, value] of values) {
        const dt = document.createElement('dt');
        const dd = document.createElement('dd');
        dt.textContent = label;
        dd.textContent = value;
        panel.append(dt, dd);
    }
}

async function renderMembers() {
    const { members } = await api('admin/members');
    const list = byId('member-list');
    list.replaceChildren();
    if (!members.length) {
        const empty = document.createElement('li');
        empty.textContent = 'Участников пока нет.';
        list.append(empty);
        return;
    }
    for (const member of members) {
        const row = document.createElement('li');
        const label = document.createElement('span');
        label.textContent = `${member.display_name} (@${member.username}) · ${member.suspended ? 'приостановлен' : 'активен'}`;
        row.append(label);
        const reset = document.createElement('button');
        reset.type = 'button';
        reset.className = 'btn-action';
        reset.textContent = 'Сбросить пароль';
        reset.onclick = () => {
            if (!window.confirm(`Выдать временный пароль участнику @${member.username}?`)) return;
            perform(reset, async () => {
                const result = await api(`admin/${member.username}/reset-password`, 'POST', {});
                byId('temporary-password').textContent = `Временный пароль для @${member.username}: ${result.temporary_password}`;
                notice('Пароль показан один раз. Передай его участнику безопасным способом.');
                await renderMembers();
            });
        };
        row.append(reset);
        const status = document.createElement('button');
        status.type = 'button';
        status.className = 'btn-action';
        status.textContent = member.suspended ? 'Возобновить' : 'Приостановить';
        status.onclick = () => perform(status, async () => {
            await api(`admin/${member.username}/${member.suspended ? 'resume' : 'suspend'}`, 'POST', {});
            await renderMembers();
            notice(member.suspended ? 'Аккаунт возобновлён.' : 'Аккаунт приостановлен; его сессии завершены.');
        });
        row.append(status);
        list.append(row);
    }
}

const SOCIAL_SERVICES = ['Website', 'Discord', 'YouTube', 'GitHub', 'X', 'TikTok', 'Instagram', 'Steam', 'Pinterest', 'Telegram', 'Bluesky', 'Kick', 'Spotify', 'Apple Music', 'SoundCloud', 'stats.fm', 'Last.fm'];
function renumberLinks() {
    let count = 0;
    for (const row of byId('social-link-rows').children) {
        const num = row.querySelector('.link-preview .num');
        if (num) num.textContent = row.querySelector('input[type=checkbox]').checked ? String(++count).padStart(2, '0') : '';
    }
}

function addSocialLink(link = {}) {
    const row = document.createElement('div');
    row.className = 'social-link-row actions';
    const select = document.createElement('select');
    select.className = 'kf-input';
    for (const service of SOCIAL_SERVICES) {
        const option = document.createElement('option'); option.value = service; option.textContent = service === 'Website' ? 'Свой сайт' : service;
        select.append(option);
    }
    if (SOCIAL_SERVICES.includes(link.service)) select.value = link.service;
    const input = document.createElement('input'); input.className = 'kf-input'; input.type = 'url'; input.placeholder = 'https://…'; input.maxLength = 500; input.value = link.url || '';
    const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'btn-action'; remove.textContent = 'Убрать';
    remove.onclick = () => { row.remove(); renumberLinks(); updateDraft(); };
    select.setAttribute('aria-label', 'Сервис');
    input.setAttribute('aria-label', 'Адрес ссылки');
    input.pattern = 'https://.+';
    input.title = 'Адрес должен начинаться с https://';
    const label = document.createElement('input');
    label.dataset.label = '';
    label.maxLength = 48;
    label.value = link.label || '';
    label.className = 'kf-input';
    label.placeholder = 'Своя подпись';
    label.setAttribute('aria-label', label.placeholder);
    const mode = document.createElement('select');
    mode.className = 'kf-input';
    mode.dataset.mode = '';
    mode.setAttribute('aria-label', 'Вид ссылки');
    mode.add(new Option('Карточка с краткой подписью', 'compact'));
    mode.add(new Option('Карточка с доменом', 'card'));
    mode.value = link.mode || 'compact';
    const visible = document.createElement('label');
    const toggle = document.createElement('input');
    toggle.type = 'checkbox';
    toggle.checked = !link.hidden;
    visible.append(toggle, ' Показывать');
    row.append(select, input, label, mode, visible);
    for (const [direction, caption] of [[-1, 'Выше'], [1, 'Ниже']]) {
        const move = document.createElement('button');
        move.type = 'button';
        move.className = 'btn-action';
        move.textContent = caption;
        move.onclick = () => {
            const neighbor = direction === -1 ? row.previousElementSibling : row.nextElementSibling;
            if (neighbor) row.parentNode.insertBefore(direction === -1 ? row : neighbor, direction === -1 ? neighbor : row);
            renumberLinks();
            updateDraft();
            move.focus();
        };
        row.append(move);
    }
    const preview = document.createElement('span');
    preview.className = 'link-preview';
    preview.setAttribute('aria-label', 'Предпросмотр ссылки');
    function previewLink() {
        preview.hidden = true;
        if (!input.value || !input.validity.valid) return;
        try {
            const url = new URL(input.value);
            if (url.protocol !== 'https:' || !url.hostname) return;
            preview.hidden = false;
            decorateLink(preview, { label: label.value.trim(), service: select.value, mode: mode.value }, url, 1);
        } catch { /* The browser reports invalid URLs on submit. */ }
    }
    row.oninput = () => { previewLink(); renumberLinks(); };
    row.append(remove, preview);
    byId('social-link-rows').append(row);
    row.oninput();
}
byId('add-social-link').onclick = () => {
    if (byId('social-link-rows').children.length >= 9) return notice('Можно добавить до 9 ссылок.', true);
    addSocialLink();
};
async function loadStatsFmWidget(username) {
    const box = byId('statsfm-widget');
    try {
        const response = await fetch(`/api/members/${encodeURIComponent(username)}/statsfm${new URLSearchParams(location.search).get('view') === 'guest' ? '?view=guest' : ''}`, { cache: 'no-store' });
        if (!response.ok) return;
        const data = await response.json();
        if (!data.connected) return;
        const heading = byId('statsfm-header'); heading.replaceChildren();
        if (data.profile.avatar && /^https:\/\//i.test(data.profile.avatar)) {
            const avatar = document.createElement('img'); avatar.src = data.profile.avatar; avatar.alt = ''; avatar.width = 48; avatar.height = 48; avatar.loading = 'lazy';
            avatar.style.cssText = 'width:48px;height:48px;object-fit:cover;border-radius:50%'; heading.append(avatar);
        }
        const title = document.createElement('strong'); title.textContent = `${data.profile.display_name} · stats.fm`; heading.append(title);
        if (/^[A-Za-z0-9_-]+$/.test(data.profile.custom_id || '')) {
            const profileLink = document.createElement('a'); profileLink.href = `https://stats.fm/user/${encodeURIComponent(data.profile.custom_id)}`;
            profileLink.target = '_blank'; profileLink.rel = 'noopener noreferrer'; profileLink.textContent = 'Открыть ↗'; heading.append(profileLink);
        }
        const summary = byId('statsfm-summary'); summary.replaceChildren();
        for (const [value, label] of [[Number(data.minutes || 0).toLocaleString('ru-RU'), 'минут · 4 недели'], [Number(data.streams || 0).toLocaleString('ru-RU'), 'прослушиваний · 4 недели']]) {
            const item = part(summary, 'div', '');
            part(item, 'span', label);
            part(item, 'strong', value);
        }
        const list = byId('statsfm-top-tracks'); list.replaceChildren();
        for (const track of (data.top_tracks || []).slice(0, 5)) {
            const row = part(list, 'li', '', 'music-history-row');
            renderMusicRow(row, track, true);
        }
        list.hidden = !list.children.length;
        box.hidden = false;
    } catch { /* stats.fm widget is optional; keep the rest of the profile available */ }
}

function renderMusicRow(row, track, compact, blur) {
    const art = part(row, 'div', '♪', compact ? 'music-history-art' : 'music-art');
    if (/^https:\/\//i.test(track.image)) {
        const image = new Image();
        image.alt = '';
        image.loading = 'lazy';
        image.onload = () => {
            if (blur) blur.style.backgroundImage = 'url(' + JSON.stringify(image.src) + ')';
        };
        image.onerror = () => { art.textContent = '♪'; };
        image.src = track.image;
        art.replaceChildren(image);
    }
    const meta = part(row, 'div', '', compact ? 'music-history-meta' : 'col');
    part(meta, 'div', track.name, compact ? 'music-history-name' : 'track-title');
    part(meta, 'div', track.artist, compact ? 'music-history-artist' : 'track-artist');
}

async function loadSpotifyWidget(username) {
    const box = byId('spotify-widget');
    try {
        const response = await fetch(`/api/members/${encodeURIComponent(username)}/spotify${new URLSearchParams(location.search).get('view') === 'guest' ? '?view=guest' : ''}`, { cache: 'no-store' });
        if (!response.ok) return;
        const data = await response.json();
        if (!data.connected || !data.track) return;
        const badge = box.querySelector('.status-badge');
        badge.classList.toggle('live', !!data.track.is_playing);
        badge.classList.toggle('muted', !data.track.is_playing);
        part(badge, 'span', '', 'dot');
        badge.append(data.track.is_playing ? 'играет сейчас' : 'недавно играло');
        const recent = byId('spotify-recent');
        function renderTrack(item, compact) {
            const linked = /^https:\/\/open\.spotify\.com\//i.test(item.url);
            const row = part(compact ? recent : byId('spotify-now-playing'), linked ? 'a' : 'div', '',
                compact ? 'music-history-row' : 'music-main');
            if (linked) {
                row.href = item.url;
                row.target = '_blank';
                row.rel = 'noopener noreferrer';
            }
            renderMusicRow(row, item, compact, compact ? null : box.querySelector('.music-blur'));
        }
        renderTrack(data.track, false);
        for (const item of data.recent || []) renderTrack(item, true);
        const toggle = box.querySelector('.music-history-toggle');
        toggle.hidden = !recent.children.length;
        toggle.onclick = () => {
            recent.hidden = !recent.hidden;
            toggle.classList.toggle('open', !recent.hidden);
            toggle.setAttribute('aria-expanded', String(!recent.hidden));
            toggle.textContent = recent.hidden ? 'История ▾' : 'История ▴';
        };
        box.hidden = false;
    } catch { /* profile is still usable if the music provider is unavailable */ }
}

function decorateLink(anchor, link, url, number) {
    anchor.replaceChildren();
    anchor.classList.add('social-card');
    anchor.title = url.hostname;
    const host = url.hostname.replace(/^www[.]/, '');
    const services = {
        't.me':'Telegram', 'telegram.me':'Telegram', 'discord.com':'Discord', 'discord.gg':'Discord',
        'youtube.com':'YouTube', 'youtu.be':'YouTube', 'instagram.com':'Instagram',
        'tiktok.com':'TikTok', 'x.com':'X', 'twitter.com':'X', 'steamcommunity.com':'Steam'
    };
    const service = Object.hasOwn(services, host) ? services[host] : link.service;
    const icons = byId('contact-icons').content;
    const icon = icons.querySelector('[data-service="' + service + '"]') || icons.querySelector('[data-service="Website"]');
    const title = link.label || (service === 'Website' ? host : service);
    const descriptions = { Discord:'Личный профиль и чат', YouTube:'Видео и записи',
        Instagram:'Фотографии и истории', TikTok:'Короткие видео', X:'Заметки и новости', Steam:'Игровой профиль' };
    const handle = service === 'Telegram' && url.pathname.match(/^[/]([a-zA-Z0-9_]+)[/]?$/);
    const caption = handle ? (/канал/i.test(title) ? 'Telegram-канал @' : 'Личные сообщения — @') + handle[1] : descriptions[service];
    part(anchor, 'span', String(number).padStart(2, '0'), 'num');
    anchor.append(icon.cloneNode(true));
    part(anchor, 'div', title, 'name');
    part(anchor, 'div', link.mode === 'card' || !services[host] ? host : caption || host, 'desc');
    part(anchor, 'span', '›', 'chev');
}

function renderSocialLinks(links, doc = document) {
    const byId = id => doc.getElementById(id);
    const nav = byId('profile-social-links'); nav.replaceChildren();
    for (const link of links || []) {
        if (!SOCIAL_SERVICES.includes(link.service) || !/^https:\/\//i.test(link.url)) continue;
        const anchor = document.createElement('a');
        anchor.href = link.url;
        anchor.className = 'social-card';
        anchor.target = '_blank';
        anchor.rel = 'noopener noreferrer';
        decorateLink(anchor, link, anchor, nav.children.length + 1);
        nav.append(anchor);
    }
    nav.hidden = !nav.children.length;
}

const blockList = byId('block-list');
const defaultBlocks = [...blockList.children];
const blockRows = new Map(defaultBlocks.map(row => [row.dataset.block, row]));

const library = {
    status: ['Статус', 'Что сейчас происходит', 100],
    quote: ['Цитата', 'Любимая фраза', 280],
    tags: ['Интересы', 'До 12 тегов через запятую', 310],
    clock: ['Часы', 'Время по выбранному UTC'],
    countdown: ['До события', 'Название и дата по UTC', 64]
};
const editors = new Map();

function drawWidget(box, key, value) {
    box.replaceChildren();
    if (key === 'tags') {
        const list = document.createElement('div');
        list.className = 'tag-list';
        for (const tag of value) {
            const chip = document.createElement('span');
            chip.textContent = '#' + tag;
            list.append(chip);
        }
        box.append(list);
    } else if (key === 'clock') {
        const clock = document.createElement('time');
        clock.className = box.classList.contains('clock-body') ? 'time-value' : 'widget-time';
        clock.dataset.offset = value;
        box.append(clock);
        if (clock.classList.contains('time-value')) part(box, 'div', '', 'time-date');
        tick(clock);
    } else if (key === 'countdown') {
        if (!value.date) return;
        const timer = document.createElement('time');
        timer.dateTime = value.date;
        timer.dataset.deadline = value.date;
        box.append(value.title + ' · ', timer);
        tick(timer);
    } else box.textContent = key === 'quote' && value ? '«' + value + '»' : value;
}

function offsetLabel(minutes) {
    const absolute = Math.abs(minutes);
    return 'UTC' + (minutes < 0 ? '−' : '+') + Math.floor(absolute / 60) + ':' + String(absolute % 60).padStart(2, '0');
}
function tick(clock) {
    if (clock.dataset.deadline) {
        const days = Math.ceil((Date.parse(clock.dataset.deadline) - Date.now()) / 86400000);
        clock.textContent = days > 0 ? days + ' дн.' : days === 0 ? 'Сегодня' : 'Завершено';
        return;
    }
    const offset = Number(clock.dataset.offset);
    const local = new Date(Date.now() + offset * 60000);
    if (clock.classList.contains('time-value')) {
        clock.textContent = local.toISOString().slice(11, 19);
        if (clock.dataset.birthday) homeBuilder.tickBirthday(clock, local);
        const date = clock.nextElementSibling;
        if (date.dataset.day !== local.toISOString().slice(0, 10)) {
            date.dataset.day = local.toISOString().slice(0, 10);
            date.textContent = clock.dataset.home ? local.toLocaleDateString('ru-RU', { day:'2-digit', month:'long', year:'numeric', timeZone:'UTC' }) : local.toLocaleDateString('ru-RU', { weekday:'long', day:'numeric', month:'long', timeZone:'UTC' });
        }
    } else clock.textContent = local.toISOString().slice(11, 16) + ' · ' + offsetLabel(offset);
}
function tickWidgets() {
    if (!document.hidden) document.querySelectorAll('time[data-offset],time[data-deadline]').forEach(tick);
}
let widgetTimer;
function scheduleWidgets() {
    clearTimeout(widgetTimer);
    if (document.hidden || !document.querySelector('time[data-offset],time[data-deadline]')) return;
    tickWidgets();
    const period = document.querySelector('time.time-value') ? 1000 : 60000;
    widgetTimer = setTimeout(scheduleWidgets, period + 20 - Date.now() % period);
}
document.addEventListener('visibilitychange', scheduleWidgets);

function addWidget(key, value) {
    const [title, hint, limit] = library[key];
    const editor = document.createElement('div');
    editor.className = 'widget-editor';
    editor.dataset.editor = key;
    const label = document.createElement('label');
    label.textContent = title + ' · ' + hint;
    const field = document.createElement(key === 'clock' ? 'select' : 'input');
    field.className = 'kf-input';
    field.required = true;
    if (key === 'clock') {
        for (let minutes = -720; minutes <= 840; minutes += 15) field.add(new Option(offsetLabel(minutes), minutes));
        field.value = value ?? 180;
    } else {
        field.maxLength = limit;
        field.value = key === 'tags' ? (value || []).join(', ') : key === 'countdown' ? value?.title || '' : value || '';
    }
    label.append(field);
    editor.append(label);
    const date = document.createElement('input');
    if (key === 'countdown') {
        date.type = 'date';
        date.required = true;
        date.className = 'kf-input';
        date.setAttribute('aria-label', 'Дата события по UTC');
        date.value = value?.date || '';
        editor.append(date);
    }
    const sample = document.createElement('div');
    sample.className = 'widget-body';
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'btn-action';
    remove.textContent = 'Удалить виджет';
    editor.append(sample, remove);
    byId('widget-editors').append(editor);
    const row = defaultBlocks[0].cloneNode(true);
    row.dataset.block = key;
    const toggle = row.querySelector('input');
    toggle.id = 'show-' + key;
    toggle.checked = false;
    row.querySelector('label').replaceChildren(toggle, ' ' + title);
    for (const button of row.querySelectorAll('button')) {
        button.disabled = false;
        button.setAttribute('aria-label', title + (button.dataset.step === '1' ? ' ниже' : ' выше'));
    }
    blockRows.set(key, row);
    blockList.append(row);
    const add = byId('add-' + key);
    add.hidden = true;
    remove.onclick = () => {
        row.remove();
        editor.remove();
        blockRows.delete(key);
        editors.delete(key);
        add.hidden = false;
        refreshBlocks();
        add.focus();
    };
    function read() {
        const text = field.value.trim();
        if (key === 'tags') return [...new Set(text.split(',').map(tag => tag.trim().replace(/^#+/, '').trim()).filter(Boolean))];
        if (key === 'countdown') return { title: text, date: date.value };
        return key === 'clock' ? Number(text) : text;
    }
    function update() {
        const data = read();
        let error = field.value.trim() ? '' : 'Заполни поле или удали виджет.';
        if (key === 'tags' && (!data.length || data.length > 12 || data.some(tag => tag.length > 24)
                || new Set(data.map(tag => tag.toLowerCase())).size !== data.length)) {
            error = 'Укажи от 1 до 12 разных тегов длиной до 24 символов.';
        }
        field.setCustomValidity(error);
        drawWidget(sample, key, data);
        scheduleWidgets();
    }
    editor.oninput = update;
    editors.set(key, read);
    update();
    refreshBlocks();
    if (value === undefined) field.focus();
}

for (const [key, [title, hint]] of Object.entries(library)) {
    const button = document.createElement('button');
    button.id = 'add-' + key;
    button.type = 'button';
    button.textContent = '+ ' + title;
    const caption = document.createElement('small');
    caption.textContent = hint;
    button.append(caption);
    button.onclick = () => addWidget(key);
    byId('widget-library').append(button);
}

function readLayout() {
    return {
        ...homeBuilder.read(),
        order: [...blockList.children].map(row => row.dataset.block),
        widgets: Object.fromEntries([...editors].map(([key, read]) => [key, read()])),
        hidden: ['collections', 'bio', 'links', ...editors.keys()].filter(key => !byId('show-' + key).checked)
    };
}

function refreshBlocks() {
    const labels = [];
    for (const row of blockList.children) {
        row.querySelector('[data-step="-1"]').disabled = !row.previousElementSibling;
        row.querySelector('[data-step="1"]').disabled = !row.nextElementSibling;
        if (row.querySelector('input').checked) labels.push(row.querySelector('label').textContent.trim());
    }
    byId('block-summary').textContent = (byId('public-profile').checked ? 'Порядок показа' : 'После публикации')
        + ' · ' + (labels.join(' → ') || 'Все блоки скрыты');
    byId('statsfm-user-id').required = byId('statsfm-public').checked;
    updateDraft();
}

function loadLayout(layout) {
    for (const [key, value] of Object.entries(layout.widgets || {})) addWidget(key, value);
    for (const key of layout.order) blockList.append(blockRows.get(key));
    for (const key of ['collections', 'bio', 'links', ...editors.keys()]) byId('show-' + key).checked = !layout.hidden.includes(key);
    refreshBlocks();
}

byId('reset-order').onclick = () => {
    blockList.append(...defaultBlocks, ...[...editors.keys()].map(key => blockRows.get(key)));
    refreshBlocks();
};
byId('public-profile').addEventListener('change', refreshBlocks);
blockList.addEventListener('change', refreshBlocks);
blockList.onclick = event => {
    const button = event.target.closest('[data-step]');
    if (!button) return;
    const row = button.closest('li');
    if (button.dataset.step === '-1') blockList.insertBefore(row, row.previousElementSibling);
    else blockList.insertBefore(row.nextElementSibling, row);
    refreshBlocks();
    (button.disabled ? row.querySelector('button:enabled') : button).focus();
};

let drag;
blockList.onpointerdown = event => {
    if (!event.target.closest('.grip') || event.button !== 0 || drag) return;
    const row = event.target.closest('li');
    drag = { row, id: event.pointerId, before: row.nextElementSibling };
    blockList.setPointerCapture(event.pointerId);
    row.classList.add('moving');
};
blockList.onpointermove = event => {
    if (event.pointerId !== drag?.id) return;
    const { row } = drag;
    const other = document.elementFromPoint(event.clientX, event.clientY)?.closest('[data-block]');
    if (!other || other === row || other.parentElement !== blockList) return;
    const bounds = other.getBoundingClientRect();
    const down = row.offsetTop < other.offsetTop;
    if ((event.clientY >= bounds.top + bounds.height / 2) !== down) return;
    blockList.insertBefore(row, down ? other.nextElementSibling : other);
    refreshBlocks();
};
function finishMove(event) {
    if (event.pointerId !== drag?.id) return;
    if (event.type === 'pointercancel') blockList.insertBefore(drag.row, drag.before);
    drag.row.classList.remove('moving');
    drag = null;
    refreshBlocks();
}
blockList.onpointerup = blockList.onpointercancel = blockList.onlostpointercapture = finishMove;

function arrangeProfile(member, doc = document) {
    const byId = id => doc.getElementById(id);
    const blocks = { collections: 'collections', bio: 'bio', links: 'profile-social-links',
        spotify: 'spotify-widget', statsfm: 'statsfm-widget' };
    const container = byId('profile-blocks');
    for (const key of member.block_order) {
        if (blocks[key]) {
            container.append(byId(blocks[key]));
            continue;
        }
        if (!library[key] || !Object.hasOwn(member.widgets, key)) continue;
        if (key === 'countdown') {
            const event = member.widgets.countdown;
            const clock = container.lastElementChild;
            const paired = clock?.dataset.widget === 'clock';
            const card = paired ? clock : part(container, 'section', '', 'glass pad-card reveal');
            const fields = part(card, 'div', '', 'mini-grid');
            fields.dataset.widget = key;
            const date = part(fields, 'div', '');
            part(date, 'span', event.title);
            part(date, 'strong', new Date(event.date).toLocaleDateString('ru-RU', { day:'numeric', month:'long', timeZone:'UTC' }));
            const remaining = part(fields, 'div', '');
            part(remaining, 'span', 'Осталось');
            const timer = part(part(remaining, 'strong', '', 'mono'), 'time', '');
            timer.dateTime = timer.dataset.deadline = event.date;
            tick(timer);
            continue;
        }
        const card = document.createElement('section');
        card.className = 'glass pad-card reveal';
        card.dataset.widget = key;
        const caption = document.createElement('div');
        caption.className = 'music-eyebrow';
        caption.textContent = key === 'clock' ? offsetLabel(member.widgets.clock) : library[key][0];
        const content = document.createElement('div');
        content.className = key === 'clock' ? 'clock-body' : 'widget-body';
        drawWidget(content, key, member.widgets[key]);
        card.append(caption, content);
        container.append(card);
    }
    if (doc === document) scheduleWidgets();
    if (!member.block_order.includes('collections')) byId('collections').hidden = true;
}

const SECTION_LABELS = { watchlist: 'Watchlist', gamelist: 'Gamelist', wishlist: 'Wishlist', setup: 'Setup' };
function updateDraft() {
    studio?.update();
    const fields = byId('edit').elements;
    const sections = [...byId('section-order-list').children]
        .map(row => row.dataset.section)
        .filter(key => fields['section_' + key].checked)
        .map(key => SECTION_LABELS[key]);
    const summary = byId('publication-summary');
    if (!fields.public.checked) {
        summary.textContent = 'После сохранения профиль и его коллекции будут видны только тебе.';
    } else {
        const visible = ['имя и оформление'];
        if (byId('show-bio').checked && fields.bio.value.trim()) visible.push('описание');
        if (byId('show-collections').checked) visible.push(...sections);
        if (byId('show-links').checked) {
            const count = [...byId('social-link-rows').children].filter(row =>
                row.querySelector('input[type=checkbox]').checked && row.querySelector('input[type=url]').value.trim()).length;
            if (count) visible.push('ссылки (' + count + ')');
        }
        for (const key of editors.keys()) {
            if (byId('show-' + key).checked) visible.push(library[key][0]);
        }
        if (fields.spotify_public.checked) visible.push('Spotify');
        if (fields.statsfm_public.checked) visible.push('stats.fm');
        if (byId('home-enabled').checked) {
            visible.push('заполненные поля шаблона главной, включая дату рождения и реквизиты, если они указаны');
        }
        summary.textContent = (fields.friends_only.checked ? 'Только друзья увидят ' : 'Все посетители увидят ')
            + visible.join(', ') + '. Также видны выбранные значки и подтверждённая пара.';
    }
    if (byId('draft-card').hidden) return;
    byId('draft-name').textContent = fields.display_name.value.trim();
    byId('draft-bio').textContent = byId('show-bio').checked ? fields.bio.value.trim() : '';
    byId('draft-visibility').textContent = fields.public.checked ? (fields.friends_only.checked ? 'Только друзья' : 'Открытый профиль') : 'Закрытый профиль · только для тебя';
    byId('draft-sections').textContent = fields.public.checked && byId('show-collections').checked && sections.length
        ? sections.join(' · ') : 'Гости не увидят коллекции';
}

byId('edit').addEventListener('input', updateDraft);
byId('toggle-draft').onclick = () => {
    const card = byId('draft-card');
    card.hidden = !card.hidden;
    byId('toggle-draft').setAttribute('aria-expanded', String(!card.hidden));
    updateDraft();
};
byId('hide-sections').onclick = () => {
    for (const key of Object.keys(SECTION_LABELS)) byId('edit').elements['section_' + key].checked = false;
    updateDraft();
};

function renderSectionOrder(order) {
    const list = byId('section-order-list'); list.replaceChildren();
    for (const section of order) {
        if (!SECTION_LABELS[section]) continue;
        const item = document.createElement('li'); item.dataset.section = section;
        const label = document.createElement('span'); label.textContent = SECTION_LABELS[section];
        const controls = document.createElement('span'); controls.className = 'order-buttons';
        for (const [direction, symbol, title] of [['up', '↑', 'Переместить выше'], ['down', '↓', 'Переместить ниже']]) {
            const button = document.createElement('button'); button.type = 'button'; button.dataset.move = direction;
            button.setAttribute('aria-label', title + ': ' + SECTION_LABELS[section]); button.title = button.getAttribute('aria-label'); button.textContent = symbol;
            controls.append(button);
        }
        item.append(label, controls); list.append(item);
    }
    [...list.children].forEach((item, index, rows) => {
        item.querySelector('[data-move="up"]').disabled = index === 0;
        item.querySelector('[data-move="down"]').disabled = index === rows.length - 1;
    });
}
byId('section-order-list').addEventListener('click', event => {
    const button = event.target.closest('[data-move]');
    if (!button) return;
    const row = button.closest('li');
    if (button.dataset.move === 'up' && row.previousElementSibling) row.parentNode.insertBefore(row, row.previousElementSibling);
    if (button.dataset.move === 'down' && row.nextElementSibling) row.parentNode.insertBefore(row.nextElementSibling, row);
    renderSectionOrder([...byId('section-order-list').children].map(item => item.dataset.section));
    updateDraft();
});

function showCollections(username, visibleSections = ['watchlist', 'gamelist', 'wishlist', 'setup'], sectionOrder = visibleSections, doc = document) {
    const byId = id => doc.getElementById(id);
    const nav = byId('collections');
    const links = new Map([...nav.querySelectorAll('[data-section]')].map(link => [link.dataset.section, link]));
    const ordered = sectionOrder.filter(section => links.has(section));
    for (const section of ['watchlist', 'gamelist', 'wishlist', 'setup']) if (!ordered.includes(section)) ordered.push(section);
    for (const section of ordered) nav.append(links.get(section));
    let visibleCount = 0;
    for (const link of nav.querySelectorAll('[data-section]')) {
        link.href = '/' + username + '/' + link.dataset.section;
        link.hidden = !visibleSections.includes(link.dataset.section);
        if (!link.hidden) visibleCount++;
    }
    nav.hidden = visibleCount === 0;
}

byId('copy-url').onclick = async () => {
    try {
        await navigator.clipboard.writeText(byId('profile-url').href);
        notice('Ссылка скопирована.');
    } catch {
        notice('Скопируй адрес вручную через меню ссылки.', true);
    }
};

const defaultAccent = '#a31313';

function paintStyle(root, prefix, style) {
    root.classList.add('styled-profile');
    root.style.setProperty('--accent', style.accent || defaultAccent);
    if (prefix === 'profile' && style.accent && style.accent !== defaultAccent) {
        root.style.setProperty('--crimson-bright', style.accent);
        root.dataset.customAccent = 'true';
    }
    for (const key of ['shape', 'font', 'align', 'density']) root.dataset[key] = style[key] || '';
    const shade = { dark: '#050509ce,#050509ef', light: '#05050980,#050509bb' }[style.shade] || '#05050999,#050509db';
    root.classList.toggle('has-cover-background', !!style.background);
    root.style.backgroundImage = style.background
        ? 'linear-gradient(' + shade + '),url("' + style.background + '")' : '';
    for (const key of ['avatar', 'banner']) {
        const image = root.ownerDocument.getElementById(prefix + '-' + key);
        image.hidden = !style[key];
        if (style[key]) image.src = style[key];
        else image.removeAttribute('src');
    }
}

function setupAppearance(member) {
    const form = byId('appearance');
    const status = byId('style-status');
    const accent = byId('accent');
    const submit = form.querySelector('[type=submit]');
    const resets = [];
    const encoders = [];
    let saved = member.appearance || {};
    let changes = {};
    let busy = false;

    const options = form.querySelectorAll('[data-style]');
    for (const option of options) option.onchange = () => {
        changes[option.dataset.style] = option.value;
        status.textContent = '';
        preview();
    };
    function preview() {
        const appearance = { ...saved, ...changes };
        paintStyle(byId('style-preview'), 'sample', appearance);
        studio?.style(appearance, !!Object.keys(changes).length);
        submit.disabled = busy || !Object.keys(changes).length;
    }
    function reset() {
        changes = {};
        resets.forEach(clear => clear());
        accent.value = saved.accent || defaultAccent;
        for (const option of options) option.value = saved[option.dataset.style] || option.options[0].value;
        status.textContent = '';
        preview();
    }
    accent.oninput = () => {
        changes.accent = accent.value;
        status.textContent = '';
        preview();
    };
    for (const color of [defaultAccent, '#bcaaff', '#79e0cb', '#ff96ae', '#ffbc68', '#8dc9ff', '#dedede']) {
        const button = document.createElement('button');
        button.type = 'button';
        button.style.backgroundColor = color;
        button.setAttribute('aria-label', 'Цвет ' + color);
        button.onclick = () => { accent.value = color; accent.oninput(); };
        byId('swatches').append(button);
    }

    for (const [key, title, width, height] of [
        ['avatar', 'Аватар', 320, 320], ['banner', 'Баннер', 1200, 400], ['background', 'Фон', 1440, 900]
    ]) {
        const box = document.createElement('fieldset');
        box.innerHTML = '<legend>' + title + ' · ' + width + ' × ' + height + '</legend>' +
            '<input type="file" id="file-' + key + '" aria-label="' + title + '" accept="image/jpeg,image/png,image/webp">' +
            '<div class="crop" hidden><label>Масштаб<input type="range" min="100" max="300" value="100"></label>' +
            '<label>По ширине<input type="range" value="50"></label><label>По высоте<input type="range" value="50"></label></div>' +
            '<button type="button" class="btn-action">Убрать</button>';
        byId('image-fields').append(box);
        const file = box.querySelector('[type=file]');
        const controls = box.querySelector('.crop');
        const [zoom, x, y] = controls.querySelectorAll('input');
        const canvas = document.createElement('canvas');
        canvas.width = width;
        canvas.height = height;
        const context = canvas.getContext('2d', { alpha: false });
        let source;
        let frame;
        function clear() {
            cancelAnimationFrame(frame);
            source?.close();
            source = null;
            controls.hidden = true;
            file.value = '';
            zoom.value = 100;
            x.value = y.value = 50;
        }
        resets.push(clear);
        function draw() {
            const scale = Math.max(width / source.width, height / source.height) * zoom.value / 100;
            const w = source.width * scale;
            const h = source.height * scale;
            context.fillStyle = '#101013';
            context.fillRect(0, 0, width, height);
            context.drawImage(source, (width - w) * x.value / 100, (height - h) * y.value / 100, w, h);
            const url = canvas.toDataURL('image/jpeg', 0.83);
            changes[key] = url;
            preview();
        }
        encoders.push(patch => {
            if (!source) return;
            for (const quality of [0.85, 0.72, 0.58, 0.43, 0.3, 0.18]) {
                patch[key] = canvas.toDataURL('image/jpeg', quality);
                if (patch[key].length <= 320000) return;
            }
            throw Error('Выбери менее детальное изображение для поля «' + title + '».');
        });
        controls.oninput = () => {
            cancelAnimationFrame(frame);
            frame = requestAnimationFrame(draw);
        };
        file.onchange = async () => {
            const upload = file.files[0];
            if (!upload) return;
            clear();
            busy = true;
            form.inert = true;
            status.textContent = 'Подготовка изображения…';
            try {
                if (upload.size > 8388608 || !['image/png','image/jpeg','image/webp'].includes(upload.type)) throw Error();
                source = await createImageBitmap(upload, { resizeWidth: width * 2, resizeQuality: 'high' });
                if (source.height > 10000) throw Error();
                controls.hidden = false;
                draw();
                status.textContent = 'Проверь кадр перед сохранением.';
            } catch {
                clear();
                status.textContent = 'Не удалось открыть файл. Выбери JPG, PNG или WebP до 8 МБ.';
            } finally {
                form.inert = false;
                busy = false;
                preview();
            }
        };
        box.querySelector('button').onclick = () => {
            clear();
            changes[key] = null;
            status.textContent = 'Изображение будет удалено после сохранения.';
            preview();
        };
    }
    byId('undo-style').onclick = reset;
    form.onsubmit = async event => {
        event.preventDefault();
        if (busy) return;
        busy = true;
        form.inert = true;
        status.textContent = 'Сохранение…';
        try {
            await new Promise(resolve => requestAnimationFrame(resolve));
            const patch = { ...changes };
            for (const encode of encoders) encode(patch);
            saved = (await api('me/appearance', 'PUT', patch)).appearance;
            updateDashboardArt(saved);
            reset();
            status.textContent = 'Оформление сохранено.';
        } catch (error) {
            status.textContent = error.message;
        } finally {
            busy = false;
            form.inert = false;
            preview();
        }
    };
    reset();
}

const awards = {
    author: ['✎ Автор', 'Заполни описание профиля'],
    artist: ['◈ Художник', 'Добавь аватар, баннер и фон'],
    designer: ['✦ Дизайнер', 'Настрой три виджета из библиотеки'],
    friend: ['∞ На связи', 'Добавь первого друга'],
    audience: ['★ В центре внимания', 'Собери 10 открытий за 30 дней']
};
const actions = {
    request: 'Добавить в друзья', cancel: 'Отменить заявку', accept: 'Принять',
    decline: 'Отклонить', remove: 'Удалить из друзей', block: 'Заблокировать',
    unblock: 'Разблокировать', pair: 'Предложить пару', unpair: 'Отменить пару'
};
const states = { none: ['request'], outgoing: ['cancel'], incoming: ['accept','decline'], friend: ['remove'], blocked: ['unblock'] };
const stateTitles = { outgoing: 'Заявка отправлена', incoming: 'Входящая заявка', friend: 'В друзьях', blocked: 'Заблокирован' };
function part(parent, tag, text, cls) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    node.textContent = text;
    parent.append(node);
    return node;
}

let communityRevision = 0;
async function syncCommunity(username, action) {
    const revision = ++communityRevision;
    const message = byId('contact-result');
    message.textContent = 'Обновление…';
    try {
        const data = action ? await api('me/contacts/' + encodeURIComponent(username), 'POST', { action })
            : await api('me/community');
        if (revision !== communityRevision) return;
        renderCommunity(data);
        studio?.community({
            partner:data.contacts.find(item => item.duo && item.partner && item.accessible)?.username,
            badges:data.badges.filter(key => data.earned.includes(key))
        });
        message.textContent = action === 'request' ? 'Заявка отправлена.' : '';
    } catch (error) {
        if (revision === communityRevision) message.textContent = error.message;
    }
}

function contactButtons(parent, item, onProfile = false) {
    const choices = [...states[item.state]];
    if (item.state === 'friend' && !onProfile) choices.unshift(item.duo || item.partner ? 'unpair' : 'pair');
    if (item.state === 'friend' && item.partner && !item.duo && !onProfile) choices.unshift('pair');
    if (item.state !== 'blocked') choices.push('block');
    for (const action of choices) {
        const caption = action === 'pair' && item.partner ? 'Принять пару' : actions[action];
        const button = part(parent, 'button', caption, 'btn-action');
        button.type = 'button';
        button.dataset.action = action;
        button.onclick = () => {
            if (['remove','block','pair'].includes(action) && !confirm(caption + ' · /' + item.username +
                    (action === 'pair' ? '? Прежний выбор пары будет заменён.' : '?'))) return;
            perform(button, async () => {
                if (!onProfile) return syncCommunity(item.username, action);
                await api('me/contacts/' + item.username, 'POST', { action });
                if (action === 'block' || action === 'remove') location.replace('/dashboard#community');
                else location.reload();
            });
        };
    }
}

function renderCommunity(data) {
    const totals = byId('view-totals');
    totals.replaceChildren();
    for (const [days, label] of [[1,'Сегодня'],[7,'7 дней'],[30,'30 дней']]) {
        const tile = part(totals, 'div', label, 'social-tile');
        part(tile, 'strong', data.views.slice(-days).reduce((a,b) => a + b, 0));
    }
    const chart = byId('visits-chart');
    chart.replaceChildren();
    const max = Math.max(1, ...data.views);
    const captions = data.views.map((count, i) => {
        const bar = part(chart, 'span', '');
        bar.style.height = (count / max * 100) + '%';
        bar.title = new Date(Date.now() - (29-i)*86400000).toISOString().slice(0,10) + ' · ' + count;
        return bar.title;
    });
    chart.setAttribute('aria-label', captions.join(', '));
    const badges = byId('badge-options');
    badges.replaceChildren();
    byId('badge-result').textContent = '';
    for (const [key, [title, goal]] of Object.entries(awards)) {
        const label = part(badges, 'label', '', 'social-tile');
        const check = part(label, 'input', '');
        check.type = 'checkbox';
        check.value = key;
        check.disabled = !data.earned.includes(key);
        check.checked = !check.disabled && data.badges.includes(key);
        label.append(' ' + title);
        part(label, 'small', (check.disabled ? 'Цель · ' : 'Получено · ') + goal);
    }
    const list = byId('contacts');
    list.replaceChildren();
    if (!data.contacts.length) part(list, 'p', 'Здесь появятся друзья и заявки.', 'hint');
    for (const item of data.contacts) {
        const tile = part(list, 'div', '', 'social-tile');
        if (!item.accessible) tile.append('/' + item.username);
        else part(tile, 'a', '/' + item.username).href = '/' + item.username;
        const pair = item.duo && item.partner ? 'В паре' : item.duo ? 'Предложение отправлено' : item.partner ? 'Предлагает пару' : '';
        part(tile, 'small', pair || stateTitles[item.state]);
        contactButtons(part(tile, 'div', '', 'actions'), item);
    }
}

byId('friend-form').onsubmit = event => {
    event.preventDefault();
    const form = event.currentTarget;
    perform(form.querySelector('button'), () => syncCommunity(form.elements.username.value.trim(), 'request'));
};
byId('refresh-contacts').onclick = () => syncCommunity();
byId('badge-form').onsubmit = event => {
    event.preventDefault();
    const result = byId('badge-result');
    const badges = [...byId('badge-options').querySelectorAll('input:checked')].map(input => input.value);
    if (badges.length > 3) {
        result.textContent = 'Можно выбрать до трёх значков.';
        return;
    }
    perform(event.currentTarget.querySelector('button'), async () => {
        try {
            await api('me/badges', 'PUT', { badges });
            studio?.community({ badges });
            result.textContent = 'Значки сохранены.';
        } catch (error) { result.textContent = error.message; }
    });
};

function profileHome(member, preview, doc = document) {
    const byId = id => doc.getElementById(id);
    const draft = doc !== document;
    const home = member.home || {};
    const friend = home.friend || member.partner;
    const clock = doc.querySelector('time.time-value');
    if (home.enabled && clock) {
        if (clock.dataset.offset === '180') clock.closest('[data-widget]').querySelector('.music-eyebrow').textContent = 'Europe / Moscow';
        if (home.birthday) homeBuilder.birthday(clock, home.birthday);
        clock.dataset.home = '1';
        clock.nextElementSibling.removeAttribute('data-day');
        tick(clock);
    }
    const main = doc.querySelector('main');
    main.className = 'member-home';
    byId('glow').hidden = byId('flash').hidden = false;
    const hero = byId('page-intro');
    hero.className = 'section hero';
    byId('page-number').textContent = '01';
    const inner = part(hero, 'div', '', 'hero-inner');
    inner.append(byId('profile-avatar'));
    const inHero = member.appearance?.intro !== 'flow';
    byId('member-dock').hidden = false;
    const status = inHero && doc.querySelector('[data-widget=status]');
    let autoStatus;
    if (status || home.twitch) {
        const pill = part(inner, 'span', '', 'hero-status');
        if (status) pill.dataset.widget = 'status';
        else autoStatus = pill;
        part(pill, 'span', '', 'dot');
        pill.append(status ? member.widgets.status : 'Статус недоступен');
        status?.remove();
    }
    const handle = byId('handle');
    handle.className = 'hero-eyebrow';
    handle.textContent = 'profile · collections · live status';
    const name = byId('heading');
    const display = member.display_name;
    const letters = Array.from(display);
    const wide = /[^\x20-\x7e]/.test(display) || letters.length > 18;
    name.className = wide ? 'hero-name wide-name' : 'hero-name';
    const split = Math.max(1, Math.ceil(letters.length / 2));
    name.textContent = letters.slice(0, split).join('');
    part(name, 'span', letters.slice(split).join(''), 'grad');
    if (!wide && letters.length > 8) name.style.fontSize = 'clamp(44px,' + (132 / letters.length) + 'vw,152px)';
    inner.append(handle, name);
    const bio = byId('bio');
    if (inHero && !bio.hidden) {
        bio.className = 'hero-tagline';
        const words = bio.textContent.matchAll(/[\p{L}\p{N}_-]+/gu);
        const match = Array.from(words).find(word => word[0].toLowerCase() === member.username);
        if (match) {
            const text = bio.textContent;
            bio.textContent = text.slice(0, match.index);
            part(bio, 'em', match[0]);
            bio.append(text.slice(match.index + match[0].length));
        }
        inner.append(bio);
    }
    inner.append(byId('public-awards'));
    const actions = part(inner, 'div', '', 'hero-actions');
    inner.append(byId('profile-actions'));

    const menu = byId('member-links');
    const drawer = byId('mobile-nav');
    menu.hidden = drawer.hidden = byId('menu-toggle').hidden = false;
    const brand = doc.querySelector('.topnav .brand');
    brand.href = '#page-intro';
    const mid = Math.ceil(member.username.length / 2);
    brand.textContent = member.username.slice(0, mid);
    part(brand, 'em', member.username.slice(mid));
    function link(parent, text, href, cls) {
        const anchor = part(parent, 'a', text, cls);
        anchor.href = href;
        return anchor;
    }
    function nav(label, href) {
        const anchor = link(menu, label, href);
        if (href === '#page-intro') anchor.className = 'active';
        drawer.append(anchor.cloneNode(true));
    }
    nav('Главная', '#page-intro');
    const collections = byId('collections');
    const socials = byId('profile-social-links');
    if (!collections.hidden) {
        const templates = byId('home-cards').content;
        for (const anchor of [...collections.children]) {
            if (anchor.hidden) { anchor.remove(); continue; }
            const card = templates.querySelector('[data-section="' + anchor.dataset.section + '"]').cloneNode(true);
            card.href = anchor.href;
            nav(anchor.textContent, card.href);
            anchor.replaceWith(card);
        }
        homeBuilder.extras(collections, home);
        [...collections.children].forEach((card, i) => {
            card.querySelector('.num').textContent = String(i + 1).padStart(2, '0');
        });
        link(actions, 'Коллекции', '#library', 'btn-primary');
    }
    if (friend) link(actions, friend + ' ↗', '/' + friend, 'btn-ghost');
    if (!socials.hidden) {
        const telegram = socials.querySelector('[data-service="Telegram"]')?.closest('a');
        if (telegram) {
            const shortcut = link(actions, 'Telegram', telegram.href, 'btn-ghost');
            shortcut.target = '_blank';
            shortcut.rel = 'noopener noreferrer';
            const icon = telegram.querySelector('svg').cloneNode(true);
            icon.setAttribute('width', '15');
            icon.setAttribute('height', '15');
            icon.setAttribute('fill', 'currentColor');
            shortcut.prepend(icon);
        } else link(actions, 'Контакты', '#socials', actions.children.length ? 'btn-ghost' : 'btn-primary');
    }
    const back = byId('back');
    if (friend) nav(friend, '/' + friend);
    nav(preview ? 'В кабинет' : 'Профиль', '/dashboard');
    back.hidden = true;
    const container = byId('profile-blocks');
    const parts = [...container.children];
    let lastGroup;
    const sections = [];
    function section(id, label, title, gridClass) {
        const node = part(container, 'section', '', 'section');
        node.id = id;
        const ghost = part(node, 'div', '', 'ghost');
        ghost.setAttribute('aria-hidden', 'true');
        const header = part(node, 'div', '', 'reveal');
        const eyebrow = part(header, 'div', '', 'sec-eyebrow');
        part(header, 'h2', title);
        if (id === 'socials') {
            const telegram = [...socials.children].filter(a => a.querySelector('[data-service="Telegram"]'));
            part(header, 'p', telegram.length >= 2 && telegram.some(a => /канал/i.test(a.textContent))
                ? 'Личные сообщения, основной Telegram-канал и профили на площадках.'
                : 'Ссылки на профили и способы связаться со мной.', 'sub');
        } else if (id === 'library') {
            part(header, 'p', collections.querySelectorAll('[data-section]').length === 4
                ? 'Собственные списки просмотренного, пройденных игр, конфигурации ПК и покупок.'
                : 'Мои открытые списки и подборки.', 'sub');
        } else if (id === 'support') {
            part(header, 'p', 'Если хочешь поддержать — ниже все актуальные реквизиты и сервисы. Большое спасибо заранее.', 'sub');
        } else {
            part(header, 'p', '', 'sub');
        }
        const grid = part(node, 'div', '', gridClass);
        sections.push({ node, label, ghost, eyebrow, grid });
        return grid;
    }
    for (const block of parts) {
        if (block === collections || block === socials) {
            lastGroup = null;
            if (block.hidden) continue;
            const grid = block === collections
                ? section('library', 'личные списки', 'Коллекции и разделы', 'social-grid')
                : section('socials', 'на связи', 'Соцсети и контакты', 'social-grid');
            block.className = block === socials ? 'social-grid-4 reveal' : 'social-grid reveal';
            grid.replaceWith(block);
            sections.at(-1).grid = block;
        } else {
            if (block === byId('bio')) block.className = 'glass pad-card reveal hero-tagline';
            if (!lastGroup) lastGroup = section('live-' + sections.length, 'статус и время', 'Сейчас в сети', 'member-live grid-2-eq');
            lastGroup.append(block);
        }
    }
    if (!draft && (home.twitch || home.discord)) {
        let live = sections.find(s => s.grid.classList.contains('member-live'));
        if (!live) {
            section('live-0', 'статус и время', 'Сейчас в сети', 'member-live grid-2-eq');
            live = sections.pop();
            sections.unshift(live);
            container.prepend(live.node);
        }
        live.channels = part(live.node, 'div', '', 'grid-2-eq home-channels');
        for (const service of ['twitch', 'discord']) {
            if (home[service]) homeBuilder.channel(live.channels, service, home[service], autoStatus);
        }
    }
    const support = home.enabled && homeBuilder.support(home);
    if (support) {
        const grid = section('support', 'поддержка', 'Поддержать', 'grid-2-eq');
        grid.replaceWith(support);
        sections.at(-1).grid = support;
    }
    const rail = byId('profile-rail');
    const cue = part(hero, 'div', '', 'scroll-cue');
    part(cue, 'div', '', 'wheel');
    cue.append('листай');
    const observer = draft ? null : new IntersectionObserver(entries => {
        for (const entry of entries) if (entry.isIntersecting) {
            for (const a of rail.children) a.classList.toggle('active', a.hash === '#' + entry.target.id);
        }
    }, { rootMargin: '-40% 0px -40% 0px' });
    function updateRail() {
        observer?.disconnect();
        rail.replaceChildren();
        const stops = [[hero, 'начало']];
        for (const { node, label, ghost, eyebrow, grid, channels } of sections) {
            grid.hidden = ![...grid.children].some(child => !child.hidden);
            node.hidden = grid.hidden && !channels;
            if (node.hidden) continue;
            if (grid.classList.contains('member-live')) {
                const items = [...grid.children].filter(el => !el.hidden);
                const split = items[0]?.id === 'spotify-widget' && items[1]?.dataset.widget === 'clock';
                grid.classList.toggle('grid-2', split);
                grid.classList.toggle('grid-2-eq', !split);
                const labels = items.map(el => el.dataset.widget === 'clock' ? 'Локальное время' :
                    el.getAttribute('aria-label') || el.querySelector('.music-eyebrow')?.textContent).filter(Boolean);
                const sub = node.querySelector('.sub');
                if (channels) {
                    if (home.twitch) labels.push('Twitch');
                    if (home.discord) labels.push('Discord');
                }
                sub.textContent = home.liveText || labels.join(' · ');
                sub.hidden = !sub.textContent;
            }
            eyebrow.textContent = String(stops.length).padStart(2, '0') + ' / ' + label;
            ghost.textContent = String(stops.length + 1).padStart(2, '0');
            stops.push([node, node.id === 'socials' ? 'сети' : node.id === 'library' ? 'списки' : node.id === 'support' ? 'поддержка' : 'пульс']);
        }
        doc.querySelector('.rail-line').hidden = byId('rail-progress').hidden = rail.hidden = cue.hidden = stops.length === 1;
        for (const [node, label] of stops) {
            const anchor = link(rail, '', '#' + node.id);
            part(anchor, 'span', '', 'dot');
            part(anchor, 'span', label, 'lbl');
            observer?.observe(node);
        }
    }
    updateRail();
    if (!draft && window.KrafenUI?.observeReveals) window.KrafenUI.observeReveals(container);
    else container.querySelectorAll('.reveal').forEach(el => el.classList.add('visible'));
    const footer = part(doc.body, 'footer', '', 'site');
    main.after(footer);
    part(footer, 'div', member.username, 'foot-name');
    part(footer, 'div', 'личный сайт и коллекции');
    if (home.enabled) footer.append(byId('home-privacy').content.cloneNode(true));
    if (draft) return;
    const observerMusic = new MutationObserver(updateRail);
    for (const key of ['spotify-widget', 'statsfm-widget']) {
        observerMusic.observe(byId(key), { attributes:true, attributeFilter:['hidden'] });
    }
    window.KrafenUI?.initProfileScroll?.();
    const destination = doc.getElementById(location.hash.slice(1));
    if (destination && main.contains(destination)) destination.scrollIntoView();
}

function publicCommunity(member, preview) {
    const awardsBox = byId('public-awards');
    for (const key of member.badges) part(awardsBox, 'span', awards[key][0]);
    awardsBox.hidden = !awardsBox.children.length;
    if (member.relationship) {
        const buttons = byId('profile-actions');
        buttons.hidden = false;
        contactButtons(buttons, { username: member.username, state: member.relationship }, true);
    }
    if (!preview) {
        const record = () => {
            if (document.hidden) return;
            document.removeEventListener('visibilitychange', record);
            api('profile/' + member.username + '/view', 'POST', {}).catch(() => {});
        };
        if (document.hidden) document.addEventListener('visibilitychange', record);
        else record();
    }
}

function updateDashboardArt(appearance = {}) {
    const banner = byId('dash-banner');
    banner.hidden = !appearance.banner;
    if (appearance.banner) banner.src = appearance.banner;
    else banner.removeAttribute('src');
    for (const avatar of document.querySelectorAll('.dash-avatar')) {
        if (appearance.avatar) {
            const image = new Image();
            image.alt = '';
            image.src = appearance.avatar;
            avatar.replaceChildren(image);
        } else {
            avatar.textContent = avatar.dataset.initial;
        }
    }
}

function updateOverview(member) {
    byId("sample-name").textContent = member.display_name;
    byId("sample-bio").textContent = member.bio;
    const username = member.username || byId('delete-account').dataset.username;
    const name = member.display_name.trim() || username;
    byId('dash-name').textContent = name;
    byId('dash-name').title = name;
    byId('dash-username').textContent = username;
    byId('dash-user').hidden = false;
    byId('dash-open').href = '/' + username;
    byId('dash-open').hidden = false;
    for (const avatar of document.querySelectorAll('.dash-avatar')) {
        avatar.dataset.initial = Array.from(name)[0].toUpperCase();
        if (!avatar.firstElementChild) avatar.textContent = avatar.dataset.initial;
    }
    if (member.appearance) updateDashboardArt(member.appearance);

    byId('dashboard-public-status').textContent = member.public ? (member.friends_only ? 'Для друзей' : 'Открыт') : 'Закрыт';
    byId('dashboard-sections-count').textContent = (member.public && !member.layout.hidden.includes('collections') ? member.public_sections.length : 0) + ' из 4';
    byId('dashboard-links-count').textContent = String(member.social_links.length);
    showCollections(username, member.section_order, member.section_order);
    byId('profile-guide').hidden = false;
    const url = byId('profile-url');
    url.href = '/' + username;
    url.textContent = location.host + '/' + username;
    byId('copy-url').hidden = !member.public;
    byId('share-status').textContent = member.public && member.friends_only ? 'По ссылке страницу увидят только друзья.' : member.public
        ? 'По ссылке видны только открытые разделы.' : 'Страница закрыта. Ссылка доступна только тебе.';
    const steps = [
        [member.display_name?.trim(), 'Укажи имя для профиля.'],
        [member.bio?.trim(), 'Добавь пару строк о себе.'],
        [member.social_links.length, 'Добавь ссылку на любимый сервис.']
    ];
    const done = steps.filter(([filled]) => filled).length;
    byId('profile-progress').value = done;
    byId('profile-percent').textContent = Math.round(done / steps.length * 100) + '%';
    byId('profile-tip').textContent = steps.find(([filled]) => !filled)?.[1] || 'Профиль заполнен.';
    byId('guest-view').hidden = !member.public || Boolean(member.friends_only);
    byId('guest-view').href = '/' + username + '?view=guest';
}

async function load() {
    const showInvites = location.hash === '#invites';
    const slug = location.pathname.split('/')[1].toLowerCase();
    if (!['account', 'account.html', 'dashboard'].includes(slug)) {
        const preview = new URLSearchParams(location.search).get('view') === 'guest';
        const { member } = await api('profile/' + encodeURIComponent(slug) + (preview ? '?view=guest' : ''));
        showCollections(member.username, member.visible_sections || [], member.visible_sections || []);
        if (preview) {
            for (const link of byId('collections').querySelectorAll('a')) link.search = '?view=guest';
        }
        paintStyle(document.body, 'profile', member.appearance || {});
        byId('heading').textContent = member.display_name;
        document.title = member.display_name + ' · krafen';
        byId('handle').textContent = '/' + member.username;
        byId('bio').textContent = member.bio;
        byId('bio').hidden = !member.bio;
        arrangeProfile(member);
        publicCommunity(member, preview);
        renderSocialLinks(member.social_links);
        profileHome(member, preview);
        if (member.spotify_public) loadSpotifyWidget(slug);
        if (member.statsfm_public) loadStatsFmWidget(slug);
        notice('');
        return;
    }

    const { member } = await api('me');
    if (member) {
        document.body.classList.add('dashboard-mode');
        byId('dashboard-sidebar').hidden = false;
        showTitle('edit');
        setupAppearance(member);
        updateOverview(member);
        const form = byId('edit');
        form.elements.display_name.value = member.display_name;
        form.elements.bio.value = member.bio;
        form.elements.public.checked = Boolean(member.public);
        form.elements.friends_only.checked = Boolean(member.friends_only);
        form.elements.spotify_public.checked = Boolean(member.spotify_public);
        form.elements.statsfm_user_id.value = member.statsfm_user_id || '';
        form.elements.statsfm_public.checked = Boolean(member.statsfm_public);
        for (const section of ['watchlist', 'gamelist', 'wishlist', 'setup']) {
            form.elements['section_' + section].checked = (member.public_sections || []).includes(section);
        }
        homeBuilder.setup(member.layout.home);
        loadLayout(member.layout);
        renderSectionOrder(member.section_order || ['watchlist', 'gamelist', 'wishlist', 'setup']);
        byId('social-link-rows').replaceChildren();
        for (const link of member.social_links || []) addSocialLink(link);
        byId('delete-account').dataset.username = member.username;
        try {
            studio = createStudio(member);
        } catch (error) {
            console.error('Предпросмотр недоступен', error);
        }
        updateDraft();
        const requested = location.hash.slice(1);
        const panel = document.getElementById(requested);
        activateDashboard(requested === 'builder' || (panel?.hasAttribute('data-dashboard-panel') && requested !== 'invites')
            ? requested : 'edit');
        byId('dashboard-connections-count').textContent = '…';
        byId('disconnect-spotify').hidden = true;
        if (!studio) notice('Предпросмотр недоступен. Настройки профиля можно сохранить.', true);
        try {
            const { connections } = await api('me/connections');
            const spotify = connections.find(item => item.provider === 'spotify');
            byId('disconnect-spotify').hidden = !spotify;
            byId('connection-status').textContent = spotify ? `Spotify подключён: ${spotify.account_name}` : 'Spotify не подключён.';
            byId('dashboard-connections-count').textContent = String(connections.length);
        } catch {
            byId('connection-status').textContent = 'Не удалось загрузить подключения. Обнови страницу.';
            byId('dashboard-connections-count').textContent = '—';
        }
    } else {
        mode(location.hash === '#register');
        byId('auth').hidden = false;
    }
    const admin = await fetch('/api/admin', { cache: 'no-store' }).then(r => r.json()).catch(() => null);
    if (admin?.ok && admin.profile === 'krafen') {
        byId('signup-link').textContent = location.host + '/dashboard#register';
        dashboardAdminEnabled = true;
        byId('dashboard-sidebar-admin').hidden = false;
        await renderInvites();
        await renderMembers();
        await renderAlphaMetrics();
        if (showInvites) activateDashboard('invites');
    } else if (showInvites) {
        notice('Приглашения доступны владельцу сайта после входа в админку.');
    }
}

window.addEventListener('pageshow', event => {
    if (event.persisted) location.reload();
});
load().catch(error => notice(error.message, true));
