((fn) => {
    const start = () => (window.KrafenUI ? fn() : document.querySelector('script[data-krafen-app]')?.addEventListener('load', fn, { once: true }));
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
    else start();
})(() => {
    const { escapeHTML, toast, openModal, closeModal, bindModalDismiss, createAdminController, profileFetch, profilePath } = window.KrafenUI;

    const GROUPS = { pc: 'Системный блок', gear: 'Периферия' };
    const ICONS = {
        cpu: { label: 'CPU', svg: '<rect x="7" y="7" width="10" height="10" rx="1.6"/><rect x="10" y="10" width="4" height="4" rx="0.6"/><path d="M9.5 3.2v3.8M14.5 3.2v3.8M9.5 17v3.8M14.5 17v3.8M3.2 9.5H7M3.2 14.5H7M17 9.5h3.8M17 14.5h3.8"/>' },
        gpu: { label: 'GPU', svg: '<path d="M3 7v11"/><rect x="5" y="8" width="16" height="9" rx="2"/><circle cx="10" cy="12.5" r="2.3"/><circle cx="16.2" cy="12.5" r="2.3"/><path d="M8 17v2h4v-2"/>' },
        ram: { label: 'RAM', svg: '<rect x="3" y="8" width="18" height="7" rx="1.5"/><path d="M6.5 10.5v2M10 10.5v2M14 10.5v2M17.5 10.5v2M6 15v2.5M10 15v2.5M14 15v2.5M18 15v2.5"/>' },
        board: { label: 'Плата', svg: '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="7.5" y="7.5" width="5" height="5" rx="0.8"/><path d="M15.5 7.5v5M18 7.5v5M7.5 16h9"/>' },
        ssd: { label: 'SSD', svg: '<rect x="4" y="7" width="16" height="10" rx="2"/><path d="M7.5 12h5"/><circle cx="16.5" cy="12" r="1"/>' },
        hdd: { label: 'HDD', svg: '<rect x="5" y="3.5" width="14" height="17" rx="2"/><circle cx="12" cy="10.5" r="3.6"/><circle cx="12" cy="10.5" r="1"/><path d="M9 17h6"/>' },
        cooler: { label: 'Кулер', svg: '<rect x="4" y="4" width="16" height="16" rx="3"/><circle cx="12" cy="12" r="2"/><path d="M12 6.8c1.7 0 2.7 1.3 2.1 3M17.2 12c0 1.7-1.3 2.7-3 2.1M12 17.2c-1.7 0-2.7-1.3-2.1-3M6.8 12c0-1.7 1.3-2.7 3-2.1"/>' },
        psu: { label: 'БП', svg: '<rect x="3.5" y="6.5" width="17" height="11" rx="2"/><path d="M13 9.5l-2 3h2.4l-1.4 2.5"/><circle cx="7.5" cy="12" r="1.5"/>' },
        case: { label: 'Корпус', svg: '<rect x="6.5" y="3.5" width="11" height="17" rx="2"/><path d="M9.5 7h5"/><circle cx="12" cy="15.5" r="1.3"/>' },
        monitor: { label: 'Экран', svg: '<rect x="3" y="4.5" width="18" height="12" rx="2"/><path d="M9 20h6M12 16.5V20"/>' },
        mouse: { label: 'Мышь', svg: '<rect x="7.5" y="3.5" width="9" height="17" rx="4.5"/><path d="M12 7v3.2"/>' },
        keyboard: { label: 'Клава', svg: '<rect x="2.8" y="6.8" width="18.4" height="10.4" rx="2"/><path d="M6.5 10.2h.01M10 10.2h.01M14 10.2h.01M17.5 10.2h.01M7.5 13.8h9"/>' },
        audio: { label: 'IEM / Аудио', svg: '<path d="M6.5 9.5a3.5 3.5 0 1 1 5 3.1V18a2 2 0 0 1-2 2"/><path d="M17.5 9.5a3.5 3.5 0 1 0-5 3.1V18a2 2 0 0 0 2 2"/>' },
        headphones: { label: 'Гарнитура', svg: '<path d="M4.5 13a7.5 7.5 0 0 1 15 0"/><rect x="3.8" y="12.5" width="3.7" height="6.2" rx="1.6"/><rect x="16.5" y="12.5" width="3.7" height="6.2" rx="1.6"/>' },
        mic: { label: 'Микро', svg: '<rect x="9" y="3.8" width="6" height="10.2" rx="3"/><path d="M6.5 11.5a5.5 5.5 0 0 0 11 0M12 17v3.2M9 20.2h6"/>' },
        chair: { label: 'Кресло', svg: '<path d="M8.5 4.8h7l1 8.2h-9z"/><path d="M6.5 13h11M12 13v4.5M8.5 20h7"/>' },
        other: { label: 'Другое', svg: '<path d="M12 3.8l7 4v8.4l-7 4-7-4V7.8z"/><path d="M5 7.8l7 4 7-4M12 11.8V20"/>' },
    };

    let list = [];
    let listRevision = 0;
    let editingId = null;
    let currentGroup = 'pc';
    let currentIcon = 'cpu';

    const saveInd = document.getElementById('save-indicator');
    function setSaveIndicator(cls, text) {
        saveInd.className = `save-indicator ${cls}`.trim();
        saveInd.textContent = text;
    }

    const admin = createAdminController({
        onChange: (on) => {
            if (!on) setSaveIndicator('', '');
            render();
        }
    });

    function safeRevision(v) {
        const n = Number(v);
        return Number.isSafeInteger(n) && n >= 0 ? n : 0;
    }

    function safeUrl(v) {
        try {
            const u = new URL(String(v || '').trim());
            return u.protocol === 'https:' ? u.toString() : '';
        } catch {
            return '';
        }
    }

    function countText(count) {
        const mod10 = count % 10;
        const mod100 = count % 100;
        if (mod10 === 1 && mod100 !== 11) return `${count} позиция`;
        if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return `${count} позиции`;
        return `${count} позиций`;
    }

    function iconSVG(key) {
        const icon = ICONS[key] || ICONS.other;
        return `<svg viewBox="0 0 24 24" aria-hidden="true">${icon.svg}</svg>`;
    }

    async function fetchSetup() {
        try {
            const res = await profileFetch('/api/setup', { headers: { Accept: 'application/json' } });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || 'fetch_failed');
            listRevision = safeRevision(data.revision);
            if (!Array.isArray(data.items)) throw new Error('invalid_setup');
            list = data.items;
            saveToServer.loaded(list);
        } catch {
            list = [];
            listRevision = 0;
            document.getElementById('setup-warn').classList.remove('hidden');
            document.getElementById('retry-setup').onclick = () => location.reload();
        }
        render();
    }

    const saveToServer = window.KrafenUI.collectionSaver({
        admin, indicator: saveInd, status: setSaveIndicator,
        read: () => list,
        apply(items, revision) {
            listRevision = revision;
            if (items) { list = items; render(); }
        },
        send: items => profileFetch('/api/setup', {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ items, revision: listRevision }),
        }),
    });

    function sortedGroup(group) {
        return list
            .filter((i) => (i.group === 'gear' ? 'gear' : 'pc') === group)
            .sort((a, b) => Number(a.sort || 0) - Number(b.sort || 0) || String(a.category).localeCompare(String(b.category), 'ru'));
    }

    function cardHTML(item, idx) {
        const url = safeUrl(item.link);
        const interactive = admin.isAdmin() || Boolean(url);
        const tag = !admin.isAdmin() && url ? 'a' : 'article';
        const hrefAttr = !admin.isAdmin() && url ? `href="${escapeHTML(url)}" target="_blank" rel="noopener noreferrer"` : '';
        const arrow = admin.isAdmin() ? '<span class="hw-arrow">✎</span>' : url ? '<span class="hw-arrow">↗</span>' : '<span></span>';
        return `
            <${tag} class="setup-card kf-stagger-item ${interactive ? 'interactive' : ''}" style="--i:${Math.min(idx || 0, 12)}" data-id="${escapeHTML(item.id)}" ${hrefAttr}>
                <div class="hw-icon">${iconSVG(item.icon)}</div>
                <div class="col">
                    <div class="hw-cat">${escapeHTML(item.category || 'Устройство')}</div>
                    <h3 class="hw-name">${escapeHTML(item.name)}</h3>
                    ${item.note ? `<div class="hw-note">${escapeHTML(item.note)}</div>` : ''}
                </div>
                ${arrow}
            </${tag}>`;
    }

    function render() {
        const pc = sortedGroup('pc');
        const gear = sortedGroup('gear');
        document.getElementById('pc-count').textContent = countText(pc.length);
        document.getElementById('gear-count').textContent = countText(gear.length);
        const empty = admin.isAdmin()
            ? 'Пока здесь пусто. Нажми «+ Добавить позицию», чтобы внести первую вещь.'
            : 'В этом разделе сетапа пока нет оборудования.';
        document.getElementById('pc-grid').innerHTML = pc.map(cardHTML).join('') || (document.getElementById('setup-warn').classList.contains('hidden') ? `<p>${empty}</p>` : '');
        document.getElementById('gear-grid').innerHTML = gear.map(cardHTML).join('') || (document.getElementById('setup-warn').classList.contains('hidden') ? `<p>${empty}</p>` : '');
    }

    function renderGroupChoices() {
        document.getElementById('group-choices').innerHTML = Object.entries(GROUPS).map(([key, label]) => (
            `<button class="filter-pill ${currentGroup === key ? 'active' : ''}" type="button" data-group="${key}">${escapeHTML(label)}</button>`
        )).join('');
    }

    function renderIconChoices() {
        document.getElementById('icon-choices').innerHTML = Object.entries(ICONS).map(([key, icon]) => (
            `<button class="icon-choice ${currentIcon === key ? 'active' : ''}" type="button" data-icon="${key}">
                ${iconSVG(key)}
                <span>${escapeHTML(icon.label)}</span>
            </button>`
        )).join('');
    }

    function openAddModal() {
        if (!admin.isAdmin()) return;
        editingId = null;
        currentGroup = 'pc';
        currentIcon = 'cpu';
        document.getElementById('item-modal-title').textContent = 'Добавить позицию';
        document.getElementById('category-input').value = '';
        document.getElementById('name-input').value = '';
        document.getElementById('note-input').value = '';
        document.getElementById('link-input').value = '';
        document.getElementById('sort-input').value = String((sortedGroup('pc').length + 1) * 10);
        document.getElementById('delete-item-btn').classList.add('hidden');
        renderGroupChoices();
        renderIconChoices();
        openModal('modal-item');
        setTimeout(() => document.getElementById('category-input').focus(), 100);
    }

    function openEditModal(item) {
        if (!admin.isAdmin()) return;
        editingId = item.id;
        currentGroup = item.group === 'gear' ? 'gear' : 'pc';
        currentIcon = ICONS[item.icon] ? item.icon : 'other';
        document.getElementById('item-modal-title').textContent = 'Редактировать позицию';
        document.getElementById('category-input').value = item.category || '';
        document.getElementById('name-input').value = item.name || '';
        document.getElementById('note-input').value = item.note || '';
        document.getElementById('link-input').value = item.link || '';
        document.getElementById('sort-input').value = Number(item.sort || 0);
        document.getElementById('delete-item-btn').classList.remove('hidden');
        renderGroupChoices();
        renderIconChoices();
        openModal('modal-item');
    }

    function saveItem() {
        if (!admin.isAdmin()) return;
        const name = document.getElementById('name-input').value.trim();
        const category = document.getElementById('category-input').value.trim() || (ICONS[currentIcon]?.label || 'Устройство');
        const rawLink = document.getElementById('link-input').value.trim();
        const link = safeUrl(rawLink);
        if (!name) {
            toast('Укажите название модели', '#fca5a5');
            return;
        }
        if (rawLink && !link) {
            toast('Ссылка должна начинаться с https://', '#fca5a5');
            return;
        }
        const now = Date.now();
        const existing = list.find((i) => i.id === editingId);
        const item = {
            id: existing?.id || `setup-${now}-${Math.random().toString(36).slice(2, 7)}`,
            group: currentGroup,
            icon: currentIcon,
            category,
            name,
            note: document.getElementById('note-input').value.trim(),
            link,
            sort: Math.max(0, Math.min(999, Math.round(Number(document.getElementById('sort-input').value) || 0))),
            addedAt: existing?.addedAt || now,
            updatedAt: now,
        };
        const idx = list.findIndex((i) => i.id === item.id);
        if (idx >= 0) list[idx] = item;
        else list.push(item);
        render();
        saveToServer();
        closeModal('modal-item');
    }

    function deleteItem() {
        if (!admin.isAdmin()) return;
        const item = list.find((i) => i.id === editingId);
        if (!item) return;
        if (!confirm(`Удалить «${item.name}»?`)) return;
        list = list.filter((i) => i.id !== editingId);
        render();
        saveToServer();
        closeModal('modal-item');
    }

    bindModalDismiss();
    document.getElementById('add-btn').addEventListener('click', openAddModal);
    document.getElementById('save-item-btn').addEventListener('click', saveItem);
    document.getElementById('delete-item-btn').addEventListener('click', deleteItem);
    document.getElementById('group-choices').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-group]');
        if (!btn) return;
        currentGroup = btn.dataset.group;
        renderGroupChoices();
    });
    document.getElementById('icon-choices').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-icon]');
        if (!btn) return;
        currentIcon = btn.dataset.icon;
        renderIconChoices();
    });
    document.addEventListener('click', (e) => {
        const card = e.target.closest('.setup-card[data-id]');
        if (!card || !admin.isAdmin()) return;
        e.preventDefault();
        const item = list.find((i) => i.id === card.dataset.id);
        if (item) openEditModal(item);
    });

    admin.check();
    fetchSetup();
});
