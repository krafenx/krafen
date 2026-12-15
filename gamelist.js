((fn) => {
    const start = () => (window.KrafenUI ? fn() : document.querySelector('script[data-krafen-app]')?.addEventListener('load', fn, { once: true }));
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
    else start();
})(() => {
    const { escapeHTML, proxyImgUrl, toast, smoothSwap, openModal, closeModal, bindModalDismiss, createAdminController, addTag, collectTags, exportCollection, sanitizeItems, TAG_LIMIT, profileFetch, profilePath } = window.KrafenUI;

    const STATUS = {
        all: { label: 'Все', badge: 'muted' },
        completed: { label: 'Пройдено', badge: 'ok' },
        playing: { label: 'Играю', badge: 'crimson' },
        paused: { label: 'На паузе', badge: 'sky' },
        wishlist: { label: 'Хочу', badge: 'amber' },
        dropped: { label: 'Брошено', badge: 'muted' },
    };
    const STATUS_ORDER = ['all', 'completed', 'playing', 'paused', 'wishlist', 'dropped'];

    let list = [];
    let listRevision = 0;
    let filter = 'all';
    let sortMode = 'rating';
    let searchQuery = '';
    let searchTimer = null;
    let selectedGame = null;
    let editingId = null;
    let currentStatus = 'playing';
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

    function formatDate(value) {
        const d = new Date(Number(value) || Date.now());
        return d.toLocaleDateString('ru-RU', { day: '2-digit', month: 'short', year: 'numeric' });
    }

    function coverHTML(item, cls = 'cover') {
        const title = escapeHTML(item.title);
        const fbCls = cls === 'cover' ? 'cover-empty' : 'search-cover';
        const coverSrc = proxyImgUrl(item.cover);
        return coverSrc
            ? `<img class="${cls}" src="${escapeHTML(coverSrc)}" alt="${title}" loading="lazy" decoding="async" data-fallback-cover="${fbCls}">`
            : `<div class="${fbCls}">GL</div>`;
    }

    function metaText(item) {
        const parts = [];
        if (item.genres?.length) parts.push(item.genres.join(', '));
        if (item.year && item.year !== '-') parts.push(item.year);
        if (item.platforms?.length) parts.push(item.platforms.slice(0, 3).join(', '));
        return parts.join(' · ') || 'Игра';
    }

    function itemTags(item) {
        return Array.isArray(item.tags) ? item.tags.filter((t) => typeof t === 'string' && t.trim()) : [];
    }

    function exportList() {
        if (!admin.isAdmin() || !list.length) return;
        exportCollection('gamelist', list, listRevision);
    }

    async function fetchList() {
        try {
            const res = await profileFetch('/api/gamelist', { headers: { Accept: 'application/json' } });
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
        send: items => profileFetch('/api/gamelist', {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ items, revision: listRevision }),
        }),
    });

    function renderStats() {
        document.getElementById('stats-tabs').innerHTML = STATUS_ORDER.map((key) => {
            const count = key === 'all' ? list.length : list.filter((i) => i.status === key).length;
            return `<button class="filter-pill ${filter === key ? 'active' : ''}" type="button" data-filter="${key}">
                ${escapeHTML(STATUS[key].label)} <strong>${count}</strong>
            </button>`;
        }).join('');
    }

    function getVisibleItems() {
        const q = searchQuery.toLowerCase();
        return list
            .filter((item) => filter === 'all' || item.status === filter)
            .filter((item) => !favoriteOnly || item.favorite)
            .filter((item) => !tagFilter || itemTags(item).some((t) => t.toLowerCase() === tagFilter.toLowerCase()))
            .filter((item) => !q || `${item.title} ${item.review || ''} ${metaText(item)} ${itemTags(item).join(' ')}`.toLowerCase().includes(q))
            .sort((a, b) => {
                if (sortMode === 'title') return String(a.title).localeCompare(String(b.title), 'ru');
                if (sortMode === 'year') return Number(b.year || 0) - Number(a.year || 0);
                if (sortMode === 'updated') return Number(b.updatedAt || 0) - Number(a.updatedAt || 0);
                return Number(b.rating || 0) - Number(a.rating || 0);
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
        renderStats();
        renderTagFilter();
        const items = getVisibleItems();
        const grid = document.getElementById('game-list');
        grid.hidden = items.length === 0;
        document.getElementById('empty-state').classList.toggle('hidden', items.length > 0);
        document.getElementById('empty-hint').textContent = admin.isAdmin()
            ? 'Пока нет игр. Нажми «+ Добавить игру», чтобы добавить первую.'
            : 'В этой игровой коллекции пока пусто.';
        grid.innerHTML = items.map((item, idx) => {
            const st = STATUS[item.status] || STATUS.playing;
            return `
                <article class="game-row kf-stagger-item" style="--i:${Math.min(idx, 12)}" data-id="${escapeHTML(item.id)}">
                    ${coverHTML(item)}
                    <div class="col">
                        <div class="row-head">
                            <span class="rank">#${String(idx + 1).padStart(2, '0')}</span>
                            <div class="game-name-row">
                                <h2 class="game-name"><button type="button">${escapeHTML(item.title)}</button></h2>
                                ${item.favorite ? '<span class="card-fav" title="В избранном">★</span>' : ''}
                            </div>
                        </div>
                        <div class="game-meta">${escapeHTML(metaText(item))}</div>
                        <div class="game-date">обновлено ${formatDate(item.updatedAt)}</div>
                        ${itemTags(item).length ? `<div class="tag-row">${itemTags(item).map((t) => `<button class="tag-chip ${t.toLowerCase() === tagFilter.toLowerCase() && tagFilter ? 'tag-active' : ''}" type="button" data-tag-select="${escapeHTML(t)}">#${escapeHTML(t)}</button>`).join('')}</div>` : ''}
                        ${item.review ? `<div class="review-preview">${escapeHTML(item.review)}</div>` : ''}
                    </div>
                    <div class="score-col">
                        <div class="score-value">${Number(item.rating || 0).toFixed(1)}</div>
                        <span class="status-badge ${st.badge}"><span class="dot"></span>${escapeHTML(st.label)}</span>
                    </div>
                </article>`;
        }).join('');
    }

    function renderStatusChoices() {
        document.getElementById('status-choices').innerHTML = STATUS_ORDER.filter((k) => k !== 'all').map((key) => (
            `<button class="filter-pill ${currentStatus === key ? 'active' : ''}" data-status="${key}" type="button">${escapeHTML(STATUS[key].label)}</button>`
        )).join('');
    }

    function updateReviewCount() {
        const len = document.getElementById('review-input').value.length;
        document.getElementById('review-count').textContent = `${len} / 5000`;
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
        const favBtn = document.getElementById('game-fav-btn');
        favBtn.classList.toggle('active', draftFavorite);
        favBtn.textContent = draftFavorite ? '★ В избранном' : '★ В избранное';
    }

    function resetEditor() {
        selectedGame = null;
        editingId = null;
        currentStatus = 'playing';
        draftTags = [];
        draftFavorite = false;
        document.getElementById('igdb-search-block').classList.remove('hidden');
        document.getElementById('igdb-search-input').value = '';
        document.getElementById('igdb-results').innerHTML = '';
        document.getElementById('editor-block').classList.add('hidden');
        document.getElementById('delete-game-btn').classList.add('hidden');
        document.getElementById('game-modal-title').textContent = 'Добавить игру';
    }

    function populateEditor(item) {
        document.getElementById('editor-block').classList.remove('hidden');
        document.getElementById('editor-cover').innerHTML = coverHTML(item);
        document.getElementById('editor-title').textContent = item.title;
        document.getElementById('editor-meta').textContent = metaText(item);
        document.getElementById('rating-input').value = Number(item.rating || 0);
        document.getElementById('rating-value').textContent = Number(item.rating || 0).toFixed(1);
        document.getElementById('review-input').value = item.review || '';
        draftTags = Array.isArray(item.tags) ? item.tags.slice(0, TAG_LIMIT) : [];
        draftFavorite = Boolean(item.favorite);
        document.getElementById('tag-input').value = '';
        updateReviewCount();
        renderStatusChoices();
        renderTagEditor();
    }

    function openAddModal() {
        if (!admin.isAdmin()) return;
        resetEditor();
        openModal('modal-game');
        setTimeout(() => document.getElementById('igdb-search-input').focus(), 100);
    }

    function openEditModal(item) {
        resetEditor();
        selectedGame = { ...item };
        editingId = item.id;
        currentStatus = item.status;
        document.getElementById('igdb-search-block').classList.add('hidden');
        document.getElementById('delete-game-btn').classList.remove('hidden');
        document.getElementById('game-modal-title').textContent = 'Редактировать игру';
        populateEditor(item);
        openModal('modal-game');
    }

    function openViewModal(item) {
        document.getElementById('view-cover').innerHTML = coverHTML(item);
        document.getElementById('view-rating').textContent = Number(item.rating || 0).toFixed(1);
        document.getElementById('view-title').textContent = item.title;
        document.getElementById('view-meta').textContent = metaText(item);
        document.getElementById('view-review').textContent = item.review || 'Отзыва пока нет.';
        const tagBox = document.getElementById('view-tags');
        if (tagBox) {
            const tags = itemTags(item);
            tagBox.innerHTML = tags.map((t) => `<button class="tag-chip" type="button" data-tag-select="${escapeHTML(t)}">#${escapeHTML(t)}</button>`).join('');
            tagBox.classList.toggle('hidden', tags.length === 0);
        }
        openModal('modal-view');
    }

    let igdbAbort = null;
    async function performIgdbSearch(query) {
        const el = document.getElementById('igdb-results');
        el.innerHTML = '<div class="spinner"></div>';
        if (igdbAbort) igdbAbort.abort();
        igdbAbort = new AbortController();
        const { signal } = igdbAbort;
        try {
            const res = await fetch(`/api/game-search?q=${encodeURIComponent(query)}`, { headers: { Accept: 'application/json' }, signal });
            const data = await res.json().catch(() => ({}));
            if (signal.aborted) return;
            if (!res.ok) {
                if (data.error === 'igdb_key_missing') {
                    el.innerHTML = '<div class="warn-box">IGDB не настроен на сервере: укажите <code>TWITCH_CLIENT_ID</code> и <code>TWITCH_CLIENT_SECRET</code> в файле <code>.env</code>.</div>';
                    return;
                }
                throw new Error(data.error || 'search_failed');
            }
            if (!data.results?.length) {
                el.innerHTML = '<div class="notice-box" style="text-align:center;">Ничего не найдено</div>';
                return;
            }
            window.__igdbResults = data.results;
            el.innerHTML = data.results.map((item, idx) => {
                const coverSrc = proxyImgUrl(item.cover);
                return `
                <div class="search-result">
                    ${coverSrc ? `<img class="search-cover" src="${escapeHTML(coverSrc)}" alt="${escapeHTML(item.title)}" loading="lazy" data-fallback-cover="search-cover">` : '<div class="search-cover"></div>'}
                    <div class="col">
                        <div style="font-family:var(--font-heading);font-size:18px;color:#fff;" class="truncate">${escapeHTML(item.title)}</div>
                        <div class="game-meta">${escapeHTML(metaText(item))}</div>
                    </div>
                    <button class="btn-action" type="button" data-result="${idx}">Выбрать</button>
                </div>`;
            }).join('');
        } catch (err) {
            if (err && err.name === 'AbortError') return;
            el.innerHTML = '<div class="warn-box">Ошибка при обращении к IGDB.</div>';
        }
    }

    function selectSearchResult(idx) {
        const item = window.__igdbResults?.[idx];
        if (!item) return;
        const existing = list.find((g) => g.id === item.id);
        selectedGame = {
            ...(existing || item),
            status: existing?.status || currentStatus,
            rating: existing?.rating || 0,
            review: existing?.review || '',
            tags: existing?.tags || [],
            favorite: existing?.favorite || false,
            addedAt: existing?.addedAt || Date.now(),
            updatedAt: Date.now(),
        };
        editingId = existing?.id || null;
        currentStatus = selectedGame.status;
        document.getElementById('delete-game-btn').classList.toggle('hidden', !editingId);
        populateEditor(selectedGame);
    }

    function saveEditor() {
        if (!admin.isAdmin() || !selectedGame) return;
        const now = Date.now();
        const item = {
            ...selectedGame,
            status: currentStatus,
            rating: Number(document.getElementById('rating-input').value) || 0,
            review: document.getElementById('review-input').value.trim(),
            tags: draftTags.slice(0, TAG_LIMIT),
            favorite: draftFavorite,
            updatedAt: now,
            addedAt: selectedGame.addedAt || now,
        };
        const idx = list.findIndex((g) => g.id === item.id);
        if (idx >= 0) list[idx] = item;
        else list.unshift(item);
        render();
        saveToServer();
        closeModal('modal-game');
    }

    function deleteCurrentGame() {
        if (!admin.isAdmin() || !selectedGame || !editingId) return;
        if (!confirm(`Удалить «${selectedGame.title}»?`)) return;
        list = list.filter((g) => g.id !== selectedGame.id);
        render();
        saveToServer();
        closeModal('modal-game');
    }

    bindModalDismiss();
    document.addEventListener('error', (e) => {
        const img = e.target;
        if (!(img instanceof HTMLImageElement) || !img.dataset.fallbackCover) return;
        const fb = document.createElement('div');
        fb.className = img.dataset.fallbackCover;
        if (img.dataset.fallbackCover === 'cover-empty') fb.textContent = 'GL';
        img.replaceWith(fb);
    }, true);

    document.getElementById('stats-tabs').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-filter]');
        if (!btn || filter === btn.dataset.filter) return;
        filter = btn.dataset.filter;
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
    document.getElementById('igdb-search-input').addEventListener('input', (e) => {
        const q = e.target.value.trim();
        clearTimeout(searchTimer);
        if (q.length < 2) {
            document.getElementById('igdb-results').innerHTML = '';
            return;
        }
        searchTimer = setTimeout(() => performIgdbSearch(q), 380);
    });
    document.getElementById('igdb-results').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-result]');
        if (btn) selectSearchResult(Number(btn.dataset.result));
    });
    document.getElementById('status-choices').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-status]');
        if (!btn) return;
        currentStatus = btn.dataset.status;
        renderStatusChoices();
    });
    document.getElementById('rating-input').addEventListener('input', (e) => {
        document.getElementById('rating-value').textContent = Number(e.target.value).toFixed(1);
    });
    document.getElementById('review-input').addEventListener('input', updateReviewCount);
    document.getElementById('save-game-btn').addEventListener('click', saveEditor);
    document.getElementById('delete-game-btn').addEventListener('click', deleteCurrentGame);
    /* ---- теги: редактор ---- */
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
    document.getElementById('game-fav-btn').addEventListener('click', () => {
        draftFavorite = !draftFavorite;
        renderTagEditor();
    });

    /* ---- фильтры: избранное, теги, экспорт ---- */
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
    document.getElementById('pick-random-btn')?.addEventListener('click', () => {
        const domIds = Array.from(document.querySelectorAll('#game-list [data-id]')).map((el) => el.dataset.id);
        const visible = list.filter((g) => domIds.includes(g.id));
        const backlog = filter === 'all'
            ? visible.filter((g) => g.status === 'wishlist' || g.status === 'playing' || g.status === 'paused')
            : [];
        const pool = backlog.length ? backlog : visible;
        if (!pool.length) {
            toast('Нет подходящих игр под текущим фильтром', '#fde68a');
            return;
        }
        const pick = pool[Math.floor(Math.random() * pool.length)];
        openViewModal(pick);
        toast(`Случайный выбор: ${pick.title}`);
    });

    document.getElementById('game-list').addEventListener('click', (e) => {
        const tagBtn = e.target.closest('[data-tag-select]');
        if (tagBtn) {
            setTagFilter(tagBtn.dataset.tagSelect);
            return;
        }
        const row = e.target.closest('[data-id]');
        if (!row) return;
        const item = list.find((g) => g.id === row.dataset.id);
        if (!item) return;
        if (admin.isAdmin()) openEditModal(item);
        else openViewModal(item);
    });

    admin.check();
    fetchList();
});
