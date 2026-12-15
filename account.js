'use strict';

const byId = id => document.getElementById(id);
const messages = {
    invalid_appearance: 'Проверь размер и формат изображений и выбранный цвет.',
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

let dashboardAdminEnabled = false;
function activateDashboard(target) {
    const selected = document.getElementById(target === 'builder' ? 'edit' : target);
    if (!selected || !selected.hasAttribute('data-dashboard-panel')) return;
    if (selected.id === 'invites' && !dashboardAdminEnabled) return;
    for (const panel of document.querySelectorAll('[data-dashboard-panel]')) {
        panel.hidden = panel !== selected;
    }
    for (const link of document.querySelectorAll('[data-dashboard-target]')) {
        link.classList.toggle('active', link.dataset.dashboardTarget === target);
    }
    if (target === 'builder') byId('builder').scrollIntoView({ block: 'start' });
    else if (target === 'edit') selected.scrollIntoView({ block: 'start' });
    history.replaceState(null, '', target === 'dashboard-overview-panel' ? '/dashboard' : '/dashboard#' + target);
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
        activateDashboard(target || 'dashboard-overview-panel');
    } else if (!byId('auth').hidden) {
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

byId('edit').onsubmit = event => {
    event.preventDefault();
    const form = event.currentTarget;
    const body = Object.fromEntries(new FormData(form));
    body.layout = readLayout();
    body.public = form.elements.public.checked;
    body.spotify_public = form.elements.spotify_public.checked;
    body.statsfm_public = form.elements.statsfm_public.checked;
    body.statsfm_user_id = form.elements.statsfm_user_id.value.trim();
    body.public_sections = ['watchlist', 'gamelist', 'wishlist', 'setup'].filter(name => form.elements['section_' + name].checked);
    body.section_order = [...byId('section-order-list').children].map(item => item.dataset.section);
    body.social_links = [...byId('social-link-rows').querySelectorAll('.social-link-row')].map(row => ({
        service: row.querySelector('select').value, url: row.querySelector('input').value.trim()
    })).filter(link => link.url);
    perform(form.querySelector('button[type="submit"]'), async () => {
        await api('me', 'PUT', body);
        updateOverview(body);
        notice(body.public ? 'Профиль и выбранные разделы доступны по ссылке.' : 'Профиль и коллекции видны только тебе.');
    });
};

byId('disconnect-spotify').onclick = () => perform(byId('disconnect-spotify'), async () => {
    await api('me/connections/spotify', 'DELETE');
    byId('connection-status').textContent = 'Spotify отключён.';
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

const SOCIAL_SERVICES = ['Discord', 'YouTube', 'GitHub', 'X', 'TikTok', 'Pinterest', 'Telegram', 'Bluesky', 'Kick', 'Spotify', 'Apple Music', 'SoundCloud', 'stats.fm', 'Last.fm'];
function addSocialLink(link = {}) {
    const row = document.createElement('div');
    row.className = 'social-link-row actions';
    const select = document.createElement('select');
    select.className = 'kf-input';
    for (const service of SOCIAL_SERVICES) {
        const option = document.createElement('option'); option.value = service; option.textContent = service;
        select.append(option);
    }
    if (SOCIAL_SERVICES.includes(link.service)) select.value = link.service;
    const input = document.createElement('input'); input.className = 'kf-input'; input.type = 'url'; input.placeholder = 'https://…'; input.maxLength = 500; input.value = link.url || '';
    const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'btn-action'; remove.textContent = 'Убрать';
    remove.onclick = () => row.remove();
    row.append(select, input, remove); byId('social-link-rows').append(row);
}
byId('add-social-link').onclick = () => {
    if (byId('social-link-rows').children.length >= 9) return notice('Без Premium можно добавить не более 9 ссылок.', true);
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
            const item = document.createElement('div'); item.className = 'glass no-lift';
            const number = document.createElement('strong'); number.textContent = value;
            const caption = document.createElement('small'); caption.textContent = label;
            item.append(number, document.createElement('br'), caption); summary.append(item);
        }
        const list = byId('statsfm-top-tracks'); list.replaceChildren();
        (data.top_tracks || []).slice(0, 5).forEach((track, index) => {
            const row = document.createElement('li'); row.className = 'actions';
            if (track.image && /^https:\/\//i.test(track.image)) {
                const image = document.createElement('img'); image.src = track.image; image.alt = ''; image.width = 36; image.height = 36; image.loading = 'lazy';
                image.style.cssText = 'width:36px;height:36px;object-fit:cover;border-radius:5px'; row.append(image);
            }
            const text = document.createElement('span'); text.textContent = `${index + 1}. ${track.name} — ${track.artist}`;
            row.append(text); list.append(row);
        });
        box.hidden = false;
    } catch { /* stats.fm widget is optional; keep the rest of the profile available */ }
}

async function loadSpotifyWidget(username) {
    const box = byId('spotify-widget');
    try {
        const response = await fetch(`/api/members/${encodeURIComponent(username)}/spotify${new URLSearchParams(location.search).get('view') === 'guest' ? '?view=guest' : ''}`, { cache: 'no-store' });
        if (!response.ok) return;
        const data = await response.json();
        if (!data.connected || !data.track) return;
        const renderTrack = (item, compact = false) => {
            const card = document.createElement('div'); card.className = 'actions';
            if (item.image && /^https:\/\//i.test(item.image)) {
                const image = document.createElement('img'); image.src = item.image; image.alt = ''; image.loading = 'lazy';
                image.width = compact ? 40 : 64; image.height = compact ? 40 : 64; card.append(image);
            }
            const details = document.createElement('span');
            details.textContent = `${item.is_playing ? 'Сейчас играет · ' : ''}${item.name} — ${item.artist}`;
            card.append(details);
            if (/^https:\/\/open\.spotify\.com\//i.test(item.url)) {
                const link = document.createElement('a'); link.href = item.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; link.textContent = 'Spotify ↗'; card.append(link);
            }
            return card;
        };
        byId('spotify-now-playing').replaceChildren(renderTrack(data.track));
        const recent = byId('spotify-recent'); recent.replaceChildren();
        for (const item of data.recent || []) recent.append(renderTrack(item, true));
        box.hidden = false;
    } catch { /* profile is still usable if the music provider is unavailable */ }
}

function renderSocialLinks(links) {
    const nav = byId('profile-social-links'); nav.replaceChildren();
    for (const link of links || []) {
        if (!SOCIAL_SERVICES.includes(link.service) || !/^https:\/\//i.test(link.url)) continue;
        const anchor = document.createElement('a'); anchor.className = 'btn-action'; anchor.href = link.url;
        anchor.target = '_blank'; anchor.rel = 'noopener noreferrer'; anchor.textContent = link.service;
        nav.append(anchor);
    }
    nav.hidden = !nav.children.length;
}

const blockList = byId('block-list');
const defaultBlocks = [...blockList.children];
const blockRows = new Map(defaultBlocks.map(row => [row.dataset.block, row]));

function readLayout() {
    return {
        order: [...blockList.children].map(row => row.dataset.block),
        hidden: ['collections', 'bio', 'links'].filter(key => !byId('show-' + key).checked)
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
    for (const key of layout.order) blockList.append(blockRows.get(key));
    for (const key of ['collections', 'bio', 'links']) byId('show-' + key).checked = !layout.hidden.includes(key);
    refreshBlocks();
}

byId('reset-order').onclick = () => {
    blockList.append(...defaultBlocks);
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

function arrangeProfile(member) {
    const blocks = { collections: 'collections', bio: 'bio', links: 'profile-social-links',
        spotify: 'spotify-widget', statsfm: 'statsfm-widget' };
    const container = byId('profile-blocks');
    for (const key of member.block_order) container.append(byId(blocks[key]));
    if (!member.block_order.includes('collections')) byId('collections').hidden = true;
}

const SECTION_LABELS = { watchlist: 'Watchlist', gamelist: 'Gamelist', wishlist: 'Wishlist', setup: 'Setup' };
function updateDraft() {
    if (byId('draft-card').hidden) return;
    const fields = byId('edit').elements;
    const sections = [...byId('section-order-list').children]
        .map(row => row.dataset.section)
        .filter(key => fields['section_' + key].checked)
        .map(key => SECTION_LABELS[key]);
    byId('draft-name').textContent = fields.display_name.value.trim();
    byId('draft-bio').textContent = byId('show-bio').checked ? fields.bio.value.trim() : '';
    byId('draft-visibility').textContent = fields.public.checked ? 'Открытый профиль' : 'Закрытый профиль · только для тебя';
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

function showCollections(username, visibleSections = ['watchlist', 'gamelist', 'wishlist', 'setup'], sectionOrder = visibleSections) {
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
        byId('share-status').textContent = 'Ссылка скопирована.';
    } catch {
        byId('share-status').textContent = 'Скопируй адрес вручную через меню ссылки.';
    }
};

const defaultAccent = '#bcaaff';

function paintStyle(root, prefix, style) {
    root.classList.add('styled-profile');
    root.style.setProperty('--accent', style.accent || defaultAccent);
    root.style.backgroundImage = style.background
        ? 'linear-gradient(#05050999,#050509db),url("' + style.background + '")' : '';
    for (const key of ['avatar', 'banner']) {
        const image = byId(prefix + '-' + key);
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

    function preview() {
        paintStyle(byId('style-preview'), 'sample', { ...saved, ...changes });
        submit.disabled = busy || !Object.keys(changes).length;
    }
    function reset() {
        changes = {};
        resets.forEach(clear => clear());
        accent.value = saved.accent || defaultAccent;
        status.textContent = '';
        preview();
    }
    accent.oninput = () => {
        changes.accent = accent.value;
        status.textContent = '';
        preview();
    };
    for (const color of [defaultAccent, '#79e0cb', '#ff96ae', '#ffbc68', '#8dc9ff', '#dedede']) {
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

function updateOverview(member) {
    byId("sample-name").textContent = member.display_name;
    byId("sample-bio").textContent = member.bio;
    byId('dashboard-welcome').textContent = 'С возвращением, ' + member.display_name + '.';
    document.title = 'Панель · ' + member.display_name;
    byId('dashboard-public-status').textContent = member.public ? 'Открыта' : 'Закрыта';
    byId('dashboard-sections-count').textContent = (member.public && !member.layout.hidden.includes('collections') ? member.public_sections.length : 0) + ' из 4';
    byId('dashboard-links-count').textContent = String(member.social_links.length);
    const username = member.username || byId('delete-account').dataset.username;
    showCollections(username, member.section_order, member.section_order);
    byId('profile-guide').hidden = false;
    const url = byId('profile-url');
    url.href = '/' + username;
    url.textContent = location.host + '/' + username;
    byId('copy-url').hidden = !member.public;
    byId('share-status').textContent = member.public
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
    byId('guest-view').hidden = !member.public;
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
        renderSocialLinks(member.social_links);
        if (member.spotify_public) loadSpotifyWidget(slug);
        if (member.statsfm_public) loadStatsFmWidget(slug);
        byId('back').href = '/dashboard';
        byId('back').textContent = preview ? 'Вернуться в кабинет' : 'Мой профиль';
        notice('');
        return;
    }

    const { member } = await api('me');
    if (member) {
        document.body.classList.add('dashboard-mode');
        byId('dashboard-sidebar').hidden = false;
        byId('dashboard-overview-cards').hidden = false;
        byId('dashboard-nav').hidden = false;
        byId('heading').textContent = 'Панель';
        byId('dashboard-welcome').hidden = false;
        byId('dashboard-sidebar-user').textContent = '/' + member.username;
        setupAppearance(member);
        updateOverview(member);
        const form = byId('edit');
        form.elements.display_name.value = member.display_name;
        form.elements.bio.value = member.bio;
        form.elements.public.checked = Boolean(member.public);
        form.elements.spotify_public.checked = Boolean(member.spotify_public);
        form.elements.statsfm_user_id.value = member.statsfm_user_id || '';
        form.elements.statsfm_public.checked = Boolean(member.statsfm_public);
        for (const section of ['watchlist', 'gamelist', 'wishlist', 'setup']) {
            form.elements['section_' + section].checked = (member.public_sections || []).includes(section);
        }
        loadLayout(member.layout);
        renderSectionOrder(member.section_order || ['watchlist', 'gamelist', 'wishlist', 'setup']);
        byId('social-link-rows').replaceChildren();
        for (const link of member.social_links || []) addSocialLink(link);
        const connections = await api('me/connections');
        const spotifyConnection = connections.connections.find(item => item.provider === 'spotify');
        byId('connection-status').textContent = spotifyConnection ? `Spotify подключён: ${spotifyConnection.account_name}` : 'Spotify не подключён.';
        byId('dashboard-connections-count').textContent = String(connections.connections.length);
        byId('delete-account').dataset.username = member.username;
        byId('handle').textContent = '/' + member.username;
        byId('preview').href = '/' + member.username;
        const requested = location.hash.slice(1);
        const panel = document.getElementById(requested);
        activateDashboard(requested === 'builder' || (panel?.hasAttribute('data-dashboard-panel') && requested !== 'invites')
            ? requested : 'dashboard-overview-panel');
        notice('');
    } else {
        mode(location.hash === '#register');
        byId('auth').hidden = false;
    }
    const admin = await fetch('/api/admin', { cache: 'no-store' }).then(r => r.json()).catch(() => null);
    if (admin?.ok && admin.profile === 'krafen') {
        byId('signup-link').textContent = location.host + '/dashboard#register';
        dashboardAdminEnabled = true;
        byId('dashboard-admin-link').hidden = false;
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
