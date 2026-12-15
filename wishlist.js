((fn) => {
    const start = () => (window.KrafenUI ? fn() : document.querySelector('script[data-krafen-app]')?.addEventListener('load', fn, { once: true }));
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
    else start();
})(() => {
    const { escapeHTML, toast, smoothSwap, openModal, closeModal, bindModalDismiss, createAdminController, addTag, collectTags, exportCollection, sanitizeItems, TAG_LIMIT, profileFetch, profilePath } = window.KrafenUI;

    const CATEGORIES = {
        all: { label: 'Все', short: 'WL' },
        hardware: { label: 'Железо', short: 'PC' },
        peripheral: { label: 'Периферия', short: 'IO' },
        other: { label: 'Другое', short: 'WL' },
    };
    const CATEGORY_ORDER = ['all', 'hardware', 'peripheral', 'other'];

    const STATUS = {
        all: { label: 'Все статусы', badge: 'muted' },
        want: { label: 'Хочу', badge: 'crimson' },
        saving: { label: 'Коплю', badge: 'amber' },
        bought: { label: 'Куплено', badge: 'ok' },
    };
    const STATUS_ORDER = ['all', 'want', 'saving', 'bought'];

    const PRIORITY = {
        1: { label: 'Очень хочу', cls: 'prio-1' },
        2: { label: 'Хочу', cls: 'prio-2' },
        3: { label: 'Не к спеху', cls: '' },
    };
    const CURRENCY_SYMBOL = { RUB: '₽', USD: '$', EUR: '€' };

    let list = [];
    let listRevision = 0;
    let categoryFilter = 'all';
    let statusFilter = 'all';
    let sortMode = 'priority';
    let searchQuery = '';
    let editingId = null;
    let currentCategory = 'hardware';
    let currentStatus = 'want';
    let currentPriority = 2;
    let tagFilter = '';
    let favoriteOnly = false;
    let draftTags = [];
    let draftFavorite = false;

    const saveInd = document.getElementById('save-indicator');
    function setSaveIndicator(cls, text) {
        saveInd.className = `save-indicator ${cls}`.trim();
        saveInd.textContent = text;
    }

    const admin = createAdminController({
        onChange: (on) => {
            if (!on) {
                setSaveIndicator('', '');
                favoriteOnly = false;
                tagFilter = '';
            }
            const exportBtn = document.getElementById('export-btn');
            if (exportBtn) exportBtn.hidden = !on;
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

    function formatPrice(price, currency = 'RUB') {
        const n = Number(price);
        if (!Number.isFinite(n) || n <= 0) return '—';
        const rounded = Math.round(n * 100) / 100;
        const formatted = Number.isInteger(rounded)
            ? rounded.toLocaleString('ru-RU')
            : rounded.toLocaleString('ru-RU', { minimumFractionDigits: 0, maximumFractionDigits: 2 });
        const symbol = CURRENCY_SYMBOL[currency] || '₽';
        return currency === 'RUB' ? `${formatted} ${symbol}` : `${symbol}${formatted}`;
    }

    function formatDate(value) {
        const d = new Date(Number(value) || Date.now());
        return d.toLocaleDateString('ru-RU', { day: '2-digit', month: 'short', year: 'numeric' });
    }

    function photoHTML(item) {
        const img = safeUrl(item.image);
        const short = CATEGORIES[item.category]?.short || 'WL';
        return img
            ? `<img class="wish-photo" src="${escapeHTML(img)}" alt="${escapeHTML(item.title)}" loading="lazy" decoding="async" data-fallback-short="${escapeHTML(short)}">`
            : `<div class="wish-photo-empty">${escapeHTML(short)}</div>`;
    }

    function itemTags(item) {
        return Array.isArray(item.tags) ? item.tags.filter((t) => typeof t === 'string' && t.trim()) : [];
    }

    function exportList() {
        if (!admin.isAdmin() || !list.length) return;
        exportCollection('wishlist', list, listRevision);
    }

    async function fetchList() {
        try {
            const res = await profileFetch('/api/wishlist', { headers: { Accept: 'application/json' } });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || 'fetch_failed');
            list = sanitizeItems(data.items);
            listRevision = safeRevision(data.revision);
            saveToServer.loaded(list);
        } catch {
            list = [];
            listRevision = 0;
            document.getElementById('setup-warn').classList.remove('hidden');
        }
        render();
    }

    const saveToServer = window.KrafenUI.collectionSaver({
        admin, indicator: saveInd, status: setSaveIndicator,
        read: () => list,
        apply(items, revision) {
            listRevision = revision;
            if (items) { list = sanitizeItems(items); render(); }
        },
        send: items => profileFetch('/api/wishlist', {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ items, revision: listRevision }),
        }),
    });

    function renderTabs() {
        document.getElementById('category-tabs').innerHTML = CATEGORY_ORDER.map((key) => {
            const count = key === 'all' ? list.length : list.filter((i) => i.category === key).length;
            return `<button class="filter-pill ${categoryFilter === key ? 'active' : ''}" type="button" data-category="${key}">
                ${escapeHTML(CATEGORIES[key].label)} <strong>${count}</strong>
            </button>`;
        }).join('');

        document.getElementById('status-tabs').innerHTML = STATUS_ORDER.map((key) => {
            const count = key === 'all' ? list.length : list.filter((i) => i.status === key).length;
            return `<button class="filter-pill ${statusFilter === key ? 'active' : ''}" type="button" data-status-filter="${key}">
                ${escapeHTML(STATUS[key].label)} <strong>${count}</strong>
            </button>`;
        }).join('');

        const totals = {};
        list
            .filter((i) => i.status !== 'bought')
            .filter((i) => categoryFilter === 'all' || i.category === categoryFilter)
            .forEach((i) => {
                const n = Number(i.price);
                const c = CURRENCY_SYMBOL[i.currency] ? i.currency : 'RUB';
                if (Number.isFinite(n) && n > 0) totals[c] = (totals[c] || 0) + n;
            });
        const parts = Object.entries(totals).map(([cur, val]) => formatPrice(val, cur));
        document.getElementById('total-pill').innerHTML = `в планах: <strong>${parts.length ? escapeHTML(parts.join(' + ')) : '—'}</strong>`;
    }

    function getVisibleItems() {
        const q = searchQuery.toLowerCase();
        return list
            .filter((i) => categoryFilter === 'all' || i.category === categoryFilter)
            .filter((i) => statusFilter === 'all' || i.status === statusFilter)
            .filter((i) => !favoriteOnly || i.favorite)
            .filter((i) => !tagFilter || itemTags(i).some((t) => t.toLowerCase() === tagFilter.toLowerCase()))
            .filter((i) => {
                const cat = CATEGORIES[i.category]?.label || '';
                return !q || `${i.title} ${cat} ${i.note || ''} ${itemTags(i).join(' ')}`.toLowerCase().includes(q);
            })
            .sort((a, b) => {
                if (a.status === 'bought' && b.status !== 'bought') return 1;
                if (b.status === 'bought' && a.status !== 'bought') return -1;
                if (sortMode === 'title') return String(a.title).localeCompare(String(b.title), 'ru');
                if (sortMode === 'updated') return Number(b.updatedAt || 0) - Number(a.updatedAt || 0);
                if (sortMode === 'price-desc') return Number(b.price || 0) - Number(a.price || 0);
                if (sortMode === 'price-asc') return (Number(a.price) || Infinity) - (Number(b.price) || Infinity);
                const pr = (Number(a.priority) || 2) - (Number(b.priority) || 2);
                return pr || Number(b.updatedAt || 0) - Number(a.updatedAt || 0);
            });
    }

    function renderTagFilter() {
        const tags = collectTags(list);
        const line = document.getElementById('tag-filter-line');
        line.classList.toggle('hidden', tags.length === 0);
        line.innerHTML = tags.map((tag) => `<button class="tag-chip ${tagFilter && tag.toLowerCase() === tagFilter.toLowerCase() ? 'tag-active' : ''}" type="button" data-tag-select="${escapeHTML(tag)}">#${escapeHTML(tag)}</button>`).join('');
        document.getElementById('fav-toggle').classList.toggle('active', favoriteOnly);
        document.getElementById('fav-clear').classList.toggle('hidden', !favoriteOnly);
        document.getElementById('tag-clear').classList.toggle('hidden', !tagFilter);
    }

    function render() {
        renderTabs();
        renderTagFilter();
        const items = getVisibleItems();
        const el = document.getElementById('wish-list');
        el.hidden = items.length === 0;
        document.getElementById('empty-state').classList.toggle('hidden', items.length > 0);
        document.getElementById('empty-hint').textContent = admin.isAdmin()
            ? 'Список желаний пока пуст. Нажми «+ Добавить покупку», чтобы добавить первую запись.'
            : 'В этой коллекции желаний пока нет записей.';
        el.innerHTML = items.map((item, idx) => {
            const pr = PRIORITY[item.priority] || PRIORITY[2];
            const cat = CATEGORIES[item.category]?.label || CATEGORIES.other.label;
            const st = STATUS[item.status] || STATUS.want;
            const link = safeUrl(item.link);
            return `
                <article class="wish-row kf-stagger-item ${item.status === 'bought' ? 'bought' : ''}" style="--i:${Math.min(idx, 12)}" data-id="${escapeHTML(item.id)}">
                    ${photoHTML(item)}
                    <div class="col">
                        <div class="wish-tags">
                            <span class="cat-tag">${escapeHTML(cat)}</span>
                            <span class="prio-tag ${pr.cls}">${escapeHTML(pr.label)}</span>
                        </div>
                        <h2 class="wish-title wish-title-row">${escapeHTML(item.title)}${item.favorite ? '<span class="card-fav" title="В избранном">★</span>' : ''}</h2>
                        ${itemTags(item).length ? `<div class="tag-row">${itemTags(item).map((t) => `<button class="tag-chip ${t.toLowerCase() === tagFilter.toLowerCase() && tagFilter ? 'tag-active' : ''}" type="button" data-tag-select="${escapeHTML(t)}">#${escapeHTML(t)}</button>`).join('')}</div>` : ''}
                        ${item.note ? `<div class="wish-note">${escapeHTML(item.note)}</div>` : ''}
                        <div class="wish-meta">обновлено ${formatDate(item.updatedAt)}</div>
                    </div>
                    <div class="price-col">
                        <div class="price-value">${escapeHTML(formatPrice(item.price, item.currency))}</div>
                        <span class="status-badge ${st.badge}"><span class="dot"></span>${escapeHTML(st.label)}</span>
                        ${link ? `<a class="wish-link-inline" href="${escapeHTML(link)}" target="_blank" rel="noopener noreferrer" data-external-link>магазин ↗</a>` : ''}
                    </div>
                </article>`;
        }).join('');
    }

    function renderEditorChoices() {
        document.getElementById('category-choices').innerHTML = CATEGORY_ORDER.filter((k) => k !== 'all').map((key) => (
            `<button class="filter-pill ${currentCategory === key ? 'active' : ''}" data-edit-category="${key}" type="button">${escapeHTML(CATEGORIES[key].label)}</button>`
        )).join('');

        document.getElementById('priority-choices').innerHTML = [1, 2, 3].map((key) => (
            `<button class="filter-pill ${currentPriority === key ? 'active' : ''}" data-edit-priority="${key}" type="button">${escapeHTML(PRIORITY[key].label)}</button>`
        )).join('');

        document.getElementById('status-choices').innerHTML = STATUS_ORDER.filter((k) => k !== 'all').map((key) => (
            `<button class="filter-pill ${currentStatus === key ? 'active' : ''}" data-edit-status="${key}" type="button">${escapeHTML(STATUS[key].label)}</button>`
        )).join('');
    }

    function updateNoteCount() {
        document.getElementById('note-count').textContent = `${document.getElementById('note-input').value.length} / 2000`;
    }

    function renderTagEditor() {
        document.getElementById('tag-edit-list').innerHTML = draftTags
            .map((tag, idx) => `<span class="tag-edit-chip">#${escapeHTML(tag)}<button type="button" data-tag-remove="${idx}" aria-label="Убрать тег">×</button></span>`)
            .join('');
        const used = new Set(draftTags.map((t) => t.toLowerCase()));
        const suggestions = collectTags(list).filter((t) => !used.has(t.toLowerCase())).slice(0, 10);
        document.getElementById('tag-suggestions').innerHTML = suggestions
            .map((tag) => `<button class="tag-chip" type="button" data-tag-suggest="${escapeHTML(tag)}">+ #${escapeHTML(tag)}</button>`)
            .join('');
        const input = document.getElementById('tag-input');
        input.disabled = draftTags.length >= TAG_LIMIT;
        input.placeholder = input.disabled ? `максимум ${TAG_LIMIT} тегов` : 'Добавить тег и Enter…';
        const favBtn = document.getElementById('wish-fav-btn');
        favBtn.classList.toggle('active', draftFavorite);
        favBtn.textContent = draftFavorite ? '★ В избранном' : '★ В избранное';
    }

    function openAddModal() {
        if (!admin.isAdmin()) return;
        editingId = null;
        draftTags = [];
        draftFavorite = false;
        document.getElementById('tag-input').value = '';
        currentCategory = categoryFilter === 'all' ? 'hardware' : categoryFilter;
        currentPriority = 2;
        currentStatus = 'want';
        document.getElementById('wish-modal-title').textContent = 'Добавить покупку';
        document.getElementById('title-input').value = '';
        document.getElementById('price-input').value = '';
        document.getElementById('currency-input').value = 'RUB';
        document.getElementById('link-input').value = '';
        document.getElementById('image-input').value = '';
        document.getElementById('note-input').value = '';
        document.getElementById('delete-wish-btn').classList.add('hidden');
        updateNoteCount();
        renderEditorChoices();
        renderTagEditor();
        openModal('modal-wish');
        setTimeout(() => document.getElementById('title-input').focus(), 100);
    }

    function openEditModal(item) {
        editingId = item.id;
        currentCategory = CATEGORIES[item.category] && item.category !== 'all' ? item.category : 'other';
        currentPriority = PRIORITY[item.priority] ? Number(item.priority) : 2;
        currentStatus = STATUS[item.status] && item.status !== 'all' ? item.status : 'want';
        document.getElementById('wish-modal-title').textContent = 'Редактировать покупку';
        document.getElementById('title-input').value = item.title || '';
        document.getElementById('price-input').value = Number(item.price) > 0 ? Math.round(Number(item.price) * 100) / 100 : '';
        document.getElementById('currency-input').value = CURRENCY_SYMBOL[item.currency] ? item.currency : 'RUB';
        document.getElementById('link-input').value = item.link || '';
        document.getElementById('image-input').value = item.image || '';
        document.getElementById('note-input').value = item.note || '';
        draftTags = Array.isArray(item.tags) ? item.tags.slice(0, TAG_LIMIT) : [];
        draftFavorite = Boolean(item.favorite);
        document.getElementById('tag-input').value = '';
        document.getElementById('delete-wish-btn').classList.remove('hidden');
        updateNoteCount();
        renderEditorChoices();
        renderTagEditor();
        openModal('modal-wish');
    }

    function openViewModal(item) {
        const cat = CATEGORIES[item.category]?.label || CATEGORIES.other.label;
        const pr = PRIORITY[item.priority]?.label || PRIORITY[2].label;
        const st = STATUS[item.status]?.label || STATUS.want.label;
        const link = safeUrl(item.link);
        document.getElementById('view-photo').innerHTML = photoHTML(item);
        document.getElementById('view-price').textContent = formatPrice(item.price, item.currency);
        document.getElementById('view-title').textContent = item.title;
        document.getElementById('view-meta').textContent = `${cat} · ${pr} · ${st}`;
        document.getElementById('view-note').textContent = item.note || 'Заметки пока нет.';
        const viewTags = document.getElementById('view-tags');
        const tags = itemTags(item);
        viewTags.innerHTML = tags.map((t) => `<button class="tag-chip" type="button" data-tag-select="${escapeHTML(t)}">#${escapeHTML(t)}</button>`).join('');
        viewTags.classList.toggle('hidden', tags.length === 0);
        document.getElementById('view-actions').innerHTML = link
            ? `<a class="btn-primary sm" href="${escapeHTML(link)}" target="_blank" rel="noopener noreferrer">Открыть страницу товара ↗</a>`
            : '';
        openModal('modal-view');
    }

    function saveEditor() {
        if (!admin.isAdmin()) return;
        const title = document.getElementById('title-input').value.trim();
        if (!title) {
            toast('Введите название', '#fca5a5');
            document.getElementById('title-input').focus();
            return;
        }
        const rawLink = document.getElementById('link-input').value.trim();
        const rawImage = document.getElementById('image-input').value.trim();
        const link = safeUrl(rawLink);
        const image = safeUrl(rawImage);
        if (rawLink && !link) {
            toast('Ссылка на магазин должна начинаться с https://', '#fca5a5');
            return;
        }
        if (rawImage && !image) {
            toast('Ссылка на фото должна начинаться с https://', '#fca5a5');
            return;
        }
        const now = Date.now();
        const rawPrice = Number(document.getElementById('price-input').value);
        const existing = list.find((i) => i.id === editingId);
        const item = {
            id: existing?.id || `wish-${now}-${Math.random().toString(36).slice(2, 7)}`,
            title,
            category: currentCategory,
            status: currentStatus,
            priority: currentPriority,
            price: Number.isFinite(rawPrice) && rawPrice > 0 ? Math.round(rawPrice * 100) / 100 : 0,
            currency: document.getElementById('currency-input').value,
            link,
            image,
            note: document.getElementById('note-input').value.trim(),
            tags: draftTags.slice(0, TAG_LIMIT),
            favorite: draftFavorite,
            addedAt: existing?.addedAt || now,
            updatedAt: now,
        };
        const idx = list.findIndex((i) => i.id === item.id);
        if (idx >= 0) list[idx] = item;
        else list.unshift(item);
        render();
        saveToServer();
        closeModal('modal-wish');
    }

    function deleteCurrentItem() {
        if (!admin.isAdmin()) return;
        const item = list.find((i) => i.id === editingId);
        if (!item) return;
        if (!confirm(`Удалить «${item.title}»?`)) return;
        list = list.filter((i) => i.id !== editingId);
        render();
        saveToServer();
        closeModal('modal-wish');
    }

    bindModalDismiss();
    document.getElementById('category-tabs').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-category]');
        if (!btn || categoryFilter === btn.dataset.category) return;
        categoryFilter = btn.dataset.category;
        smoothSwap(render);
    });
    document.getElementById('status-tabs').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-status-filter]');
        if (!btn || statusFilter === btn.dataset.statusFilter) return;
        statusFilter = btn.dataset.statusFilter;
        smoothSwap(render);
    });
    document.getElementById('list-search').addEventListener('input', (e) => {
        searchQuery = e.target.value.trim();
        render();
    });
    document.getElementById('sort-select').addEventListener('change', (e) => {
        sortMode = e.target.value;
        smoothSwap(render);
    });
    document.getElementById('add-btn').addEventListener('click', openAddModal);
    document.getElementById('category-choices').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-edit-category]');
        if (!btn) return;
        currentCategory = btn.dataset.editCategory;
        renderEditorChoices();
    });
    document.getElementById('priority-choices').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-edit-priority]');
        if (!btn) return;
        currentPriority = Number(btn.dataset.editPriority);
        renderEditorChoices();
    });
    document.getElementById('status-choices').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-edit-status]');
        if (!btn) return;
        currentStatus = btn.dataset.editStatus;
        renderEditorChoices();
    });
    document.getElementById('tag-input').addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ',') {
            e.preventDefault();
            draftTags = addTag(draftTags, e.target.value, TAG_LIMIT);
            e.target.value = '';
            renderTagEditor();
            return;
        }
        if (e.key === 'Backspace' && !e.target.value && draftTags.length) {
            draftTags = draftTags.slice(0, -1);
            renderTagEditor();
        }
    });
    document.getElementById('tag-input').addEventListener('blur', (e) => {
        if (!e.target.value.trim()) return;
        draftTags = addTag(draftTags, e.target.value, TAG_LIMIT);
        e.target.value = '';
        renderTagEditor();
    });
    document.getElementById('tag-editor').addEventListener('click', (e) => {
        const remove = e.target.closest('[data-tag-remove]');
        if (remove) {
            draftTags = draftTags.filter((_, i) => i !== Number(remove.dataset.tagRemove));
            renderTagEditor();
            return;
        }
        const suggest = e.target.closest('[data-tag-suggest]');
        if (suggest) {
            draftTags = addTag(draftTags, suggest.dataset.tagSuggest, TAG_LIMIT);
            renderTagEditor();
        }
    });
    document.getElementById('tag-suggestions').addEventListener('click', (e) => {
        const suggest = e.target.closest('[data-tag-suggest]');
        if (!suggest) return;
        draftTags = addTag(draftTags, suggest.dataset.tagSuggest, TAG_LIMIT);
        renderTagEditor();
    });
    document.getElementById('wish-fav-btn').addEventListener('click', () => {
        draftFavorite = !draftFavorite;
        renderTagEditor();
    });
    function setTagFilter(tag) {
        const next = String(tag || '');
        tagFilter = tagFilter.toLowerCase() === next.toLowerCase() ? '' : next;
        smoothSwap(render);
    }
    document.getElementById('fav-toggle').addEventListener('click', () => {
        favoriteOnly = !favoriteOnly;
        smoothSwap(render);
    });
    document.getElementById('fav-clear').addEventListener('click', () => {
        favoriteOnly = false;
        smoothSwap(render);
    });
    document.getElementById('tag-clear').addEventListener('click', () => {
        tagFilter = '';
        smoothSwap(render);
    });
    document.getElementById('tag-filter-line').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tag-select]');
        if (btn) setTagFilter(btn.dataset.tagSelect);
    });
    document.getElementById('view-tags').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tag-select]');
        if (!btn) return;
        closeModal('modal-view');
        setTagFilter(btn.dataset.tagSelect);
    });
    document.getElementById('export-btn').addEventListener('click', exportList);
    document.getElementById('note-input').addEventListener('input', updateNoteCount);
    document.getElementById('save-wish-btn').addEventListener('click', saveEditor);
    document.getElementById('delete-wish-btn').addEventListener('click', deleteCurrentItem);
    document.getElementById('wish-list').addEventListener('click', (e) => {
        const tagBtn = e.target.closest('[data-tag-select]');
        if (tagBtn) {
            setTagFilter(tagBtn.dataset.tagSelect);
            return;
        }
        if (e.target.closest('[data-external-link]')) return;
        const row = e.target.closest('[data-id]');
        if (!row) return;
        const item = list.find((i) => i.id === row.dataset.id);
        if (!item) return;
        if (admin.isAdmin()) openEditModal(item);
        else openViewModal(item);
    });
    document.addEventListener('error', (e) => {
        const img = e.target;
        if (!(img instanceof HTMLImageElement) || !img.dataset.fallbackShort) return;
        const fallback = document.createElement('div');
        fallback.className = 'wish-photo-empty';
        fallback.textContent = img.dataset.fallbackShort;
        img.replaceWith(fallback);
    }, true);

    admin.check();
    fetchList();
});
