'use strict';

// Loaded before account.js. The editor and public renderer use the same field names.
const homeBuilder = (() => {
    const coins = ['TON', 'BTC', 'ETH', 'TRX'];
    const fields = new Map();
    const enabled = document.getElementById('home-enabled');
    const panel = document.getElementById('home-fields');
    function setup(saved = {}) {
        function input(key, title, size, pattern, placeholder = '') {
            const label = part(panel, 'label', title, 'field');
            const control = part(label, 'input', '', 'kf-input');
            control.id = 'home-' + key;
            control.maxLength = size;
            control.placeholder = placeholder;
            control.value = saved[key] || '';
            if (pattern === 'url') {
                control.type = 'url';
                control.pattern = 'https://.+';
                control.placeholder = 'https://';
            } else if (pattern) control.pattern = pattern;
            fields.set(key, control);
            return control;
        }
        part(panel, 'h3', 'Сейчас в сети');
        input('twitch', 'Логин Twitch', 40, '[A-Za-z0-9_]+');
        input('discord', 'Код приглашения Discord', 40, '[A-Za-z0-9_\\-]+');
        const date = input('birthday', 'День рождения · месяц и день без года, для блока «Часы»', 5, '[0-9]{2}-[0-9]{2}', '01-13');
        date.oninput = () => {
            const day = new Date('2000-' + date.value);
            date.setCustomValidity(!date.value || (Number.isFinite(+day) && day.toISOString().slice(5,10) === date.value)
                ? '' : 'Укажи существующую дату в формате ММ-ДД.');
        };
        input('liveText', 'Подзаголовок секции', 180);
        part(panel, 'h3', 'Дополнительные карточки коллекций');
        input('friend', 'Имя профиля на сайте без /', 32, '[A-Za-z0-9_\\-]+');
        input('description', 'Подпись карточки профиля', 100);
        input('wrapped', 'Ссылка на твои итоги Wrapped', 500, 'url');
        part(panel, 'h3', 'Поддержать');
        part(panel, 'p', 'Только публичные адреса кошельков. Не вводи приватные ключи, пароли или номера карт.', 'hint');
        for (const coin of coins) input(coin, coin, 128);
        input('bot', 'Ссылка CryptoBot', 500, 'url');
        input('transfer', 'Текст над кнопками перевода', 240);
        for (let i = 0; i < 5; i++) {
            const name = input('label' + i, 'Название кнопки ' + (i + 1), 32);
            const url = input('url' + i, 'Ссылка ' + (i + 1), 500, 'url');
            name.oninput = url.oninput = () => {
                url.required = !!name.value.trim();
                name.required = !!url.value;
            };
            name.oninput();
        }
        enabled.onchange = () => { panel.disabled = panel.hidden = !enabled.checked; };
        enabled.checked = !!saved.enabled;
        enabled.onchange();
        byId('apply-home').onclick = () => {
            enabled.checked = true;
            enabled.onchange();
            if (!editors.has('clock')) {
                addWidget('clock', 180);
                byId('show-clock').checked = true;
            }
            const order = ['status','bio','spotify','clock','countdown','statsfm','collections','links'];
            blockList.prepend(...order.map(k => blockRows.get(k)).filter(Boolean));
            renderSectionOrder(['watchlist','gamelist','setup','wishlist']);
            refreshBlocks();
            fields.get('twitch').focus();
        };
    }

    function read() {
        const data = { enabled:enabled.checked };
        for (const [key, input] of fields) if (input.value.trim()) data[key] = input.value.trim();
        return data.enabled || Object.keys(data).length > 1 ? { home:data } : {};
    }

    function extras(grid, home) {
        for (const key of ['friend','wrapped']) {
            if (!home[key]) continue;
            const template = byId('home-extras').content.querySelector('[data-extra="' + key + '"]');
            const card = template.cloneNode(true);
            if (key === 'friend') {
                card.href = '/' + home.friend;
                card.querySelector('.name').textContent = home.friend;
                card.querySelector('.desc').textContent = home.description || 'Профиль, коллекции и ссылки';
            } else {
                card.href = home.wrapped;
                card.rel = 'noopener noreferrer';
            }
            grid.append(card);
        }
    }

    function support(home) {
        const grid = byId('home-support').content.firstElementChild.cloneNode(true);
        const [crypto, transfers] = grid.children;
        const wallets = crypto.querySelector('.crypto-list');
        for (const coin of coins) {
            if (!home[coin]) continue;
            const row = part(wallets, 'div', '', 'crypto-row');
            part(row, 'span', coin, 'crypto-tag');
            const address = part(row, 'span', home[coin], 'crypto-addr');
            const button = part(row, 'button', 'Копировать', 'copy-btn');
            button.type = 'button';
            button.onclick = async () => {
                try {
                    await navigator.clipboard.writeText(home[coin]);
                    button.textContent = 'Скопировано';
                } catch {
                    const range = document.createRange();
                    range.selectNodeContents(address);
                    const selection = getSelection();
                    selection.removeAllRanges();
                    selection.addRange(range);
                    button.textContent = 'Выделено';
                }
                setTimeout(() => { button.textContent = 'Копировать'; }, 1800);
            };
        }
        const bot = crypto.querySelector('[data-bot]');
        if (home.bot) bot.href = home.bot;
        else bot.parentElement.remove();
        if (!wallets.children.length && !home.bot) crypto.remove();
        const pills = transfers.querySelector('.donate-pills');
        if (home.transfer) transfers.querySelector('p').textContent = home.transfer;
        if (!wallets.children.length) transfers.lastElementChild.remove();
        for (let i = 0; i < 5; i++) {
            if (home['url' + i]) external(pills, home['label' + i] + ' ↗', home['url' + i]);
        }
        if (!pills.children.length) transfers.remove();
        if (grid.children.length === 1) grid.style.gridTemplateColumns = 'minmax(0,1fr)';
        return grid.children.length ? grid : null;
    }

    function external(parent, text, href) {
        const link = part(parent, 'a', text, 'btn-action');
        link.href = href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        return link;
    }

    function metric(value) {
        return Number.isFinite(Number(value)) ? Number(value).toLocaleString('ru-RU') : '--';
    }

    function notifyButton(actions, id) {
        const push = window.KrafenUI.streamPush;
        if (!push.isSupported()) return;
        const button = part(actions, 'button', '', 'btn-action');
        button.type = 'button';
        function label(on) {
            button.classList.toggle('active', on);
            button.textContent = on ? '\u{1F514} Уведомления вкл' : '\u{1F514} Уведомить о стриме';
        }
        label(false);
        push.isSubscribed(id).then(label).catch(() => {});
        button.onclick = async () => {
            button.disabled = true;
            try { label(await push.toggle(id)); }
            catch { window.KrafenUI.toast('Не удалось изменить статус уведомлений', '#fca5a5'); }
            finally { button.disabled = false; }
        };
    }

    async function channel(grid, service, id, pill) {
        const twitch = service === 'twitch';
        const card = part(grid, 'div', '', 'glass pad-card reveal');
        card.dataset.channel = service;
        const stack = part(card, 'div', '', 'stack channel-stack');
        const info = part(stack, 'div', '', 'stack');
        const url = (twitch ? 'https://twitch.tv/' : 'https://discord.gg/') + id;
        const actions = twitch ? part(stack, 'div', '', 'channel-actions') : stack;
        const action = external(actions, twitch ? 'Открыть канал ↗' : 'Вступить на сервер ↗', url);
        part(info, 'div', twitch ? 'Twitch' : 'Discord сообщество', 'music-eyebrow');
        part(info, 'div', twitch ? '@' + id : 'discord.gg/' + id, 'twitch-meta');
        let data;
        try {
            const response = await fetch('/api/' + service + (twitch ? '?login=' : '?code=') + encodeURIComponent(id),
                { signal:AbortSignal.timeout(12000) });
            data = await response.json();
            if (twitch && data?.pushChannel === id.toLowerCase()) notifyButton(actions, id.toLowerCase());
            if (!response.ok) return;
        } catch { return; } // Direct links remain usable during outages.
        if (!data || data.error) return;
        info.replaceChildren();
        const row = part(info, 'div', '', twitch ? 'row' : 'discord-heading');
        if (twitch) {
            const avatar = part(row, 'div', '', 'avatar');
            if (/^https:\/\//i.test(data.profileImage)) {
                const image = new Image();
                image.className = 'avatar';
                image.alt = '';
                image.onload = () => avatar.replaceWith(image);
                image.src = window.KrafenUI.proxyImgUrl(data.profileImage);
            }
            const col = part(row, 'div', '', 'col');
            const badge = part(col, 'span', '', 'status-badge ' + (data.live ? 'live' : 'idle'));
            part(badge, 'span', '', 'dot');
            badge.append(data.live ? 'в эфире' : 'офлайн');
            part(col, 'div', data.displayName || id, 'truncate channel-name');
            part(col, 'div', '@' + (data.login || id), 'twitch-meta truncate');
            const stream = data.stream || {};
            part(info, 'div', data.live ? stream.title || 'Прямой эфир' : data.description || 'Канал сейчас не в эфире.', 'twitch-title');
            part(info, 'div', data.live ? metric(stream.viewerCount) + ' зрителей' + (stream.gameName ? ' · ' + stream.gameName : '')
                : metric(data.viewCount) + ' просмотров канала', 'twitch-meta');
            if (data.live) action.textContent = 'Смотреть стрим ↗';
            if (pill) {
                pill.classList.toggle('live', !!data.live);
                pill.lastChild.textContent = data.live ? 'в эфире на twitch' : 'офлайн · на связи';
            }
        } else {
            const col = part(row, 'div', '', 'col');
            part(col, 'div', 'Discord сообщество', 'music-eyebrow');
            part(col, 'div', data.name || id, 'truncate discord-name');
            part(col, 'div', 'discord.gg/' + id, 'twitch-meta');
            const badge = part(row, 'span', '', 'status-badge live');
            part(badge, 'span', '', 'dot');
            badge.append('online');
            const stats = part(info, 'div', '', 'stat-pair');
            for (const [text, value] of [['Участников', data.memberCount], ['В сети', data.onlineCount]]) {
                const cell = part(stats, 'div', '', 'stat-cell');
                part(cell, 'span', text);
                part(cell, 'strong', metric(value));
            }
        }
    }

    function birthday(clock, day) {
        const box = part(clock.closest('[data-widget=clock]'), 'div', '', 'mini-grid');
        const date = part(box, 'div', '');
        part(date, 'span', 'День рождения');
        part(date, 'strong', new Date('2000-' + day).toLocaleDateString('ru-RU',{day:'2-digit',month:'long',timeZone:'UTC'}));
        const remain = part(box, 'div', '');
        part(remain, 'span', 'Осталось');
        part(remain, 'strong', '', 'mono');
        clock.dataset.birthday = day;
    }

    function tickBirthday(clock, local) {
        const [month, day] = clock.dataset.birthday.split('-').map(Number);
        let year = local.getUTCFullYear();
        let target;
        do {
            target = new Date(Date.UTC(year++, month - 1, day));
        } while (target <= local || target.getUTCMonth() !== month - 1);
        const s = Math.ceil((target - local) / 1000);
        clock.closest('[data-widget=clock]').querySelector('.mini-grid:last-child .mono').textContent =
            Math.floor(s/86400) + 'д ' + Math.floor(s/3600)%24 + 'ч ' + Math.floor(s/60)%60 + 'м ' + s%60 + 'с';
    }
    return { setup, read, extras, support, channel, birthday, tickBirthday };
})();
