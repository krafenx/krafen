((fn) => {
    const start = () => (window.KrafenUI ? fn() : document.querySelector('script[data-krafen-app]')?.addEventListener('load', fn, { once: true }));
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
    else start();
})(() => {
    const { escapeHTML, proxyImgUrl, toast, smoothSwap, openModal, closeModal, bindModalDismiss, createAdminController, addTag, collectTags, normalizeTags, exportCollection, sanitizeItems, TAG_LIMIT, TAG_MAX_LEN, profileFetch, profilePath } = window.KrafenUI;

    const STATUS_LABEL = { watched: 'Просмотрено', watching: 'Смотрю', planned: 'Планирую', dropped: 'Брошено' };
    const STATUS_BADGE = { watched: 'ok', watching: 'watching', planned: 'muted', dropped: 'crimson' };
    const TYPE_LABEL = { movie: 'Фильм', series: 'Сериал', anime: 'Аниме' };

    const REVIEW_LIMIT = 5000;

    let list = [];
    let listRevision = 0;
    let typeFilter = 'all';
    let statusFilter = 'all';
    let localQuery = '';
    let modalType = 'anime';
    let searchTimeout = null;
    let searchCache = [];
    let sortMode = 'added';
    let tagFilter = '';
    let favoriteOnly = false;
    let reviewTarget = null;
    let reviewDraft = { status: 'watched', rating: 0, review: '', tags: [], favorite: false };
    let selectedSearchItem = null;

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

    function itemRating(item) {
        return Math.max(0, Math.min(10, Number(item.rating) || 0));
    }

    function itemTags(item) {
        return Array.isArray(item.tags) ? item.tags.filter((t) => typeof t === 'string' && t.trim()) : [];
    }

    function shortDate(value) {
        const d = new Date(Number(value) || Date.now());
        return d.toLocaleDateString('ru-RU', { day: '2-digit', month: 'short', year: 'numeric' });
    }

    function visibleItems() {
        const q = localQuery.toLowerCase();
        const items = list
            .filter((i) => typeFilter === 'all' || i.type === typeFilter)
            .filter((i) => statusFilter === 'all' || i.status === statusFilter)
            .filter((i) => !favoriteOnly || i.favorite)
            .filter((i) => !tagFilter || itemTags(i).some((t) => t.toLowerCase() === tagFilter.toLowerCase()))
            .filter((i) => {
                if (!q) return true;
                const haystack = `${i.title || ''} ${i.titleRu || ''} ${i.year || ''} ${i.review || ''} ${itemTags(i).join(' ')}`;
                return haystack.toLowerCase().includes(q);
            });
        if (sortMode === 'rating') items.sort((a, b) => itemRating(b) - itemRating(a) || Number(b.updatedAt || 0) - Number(a.updatedAt || 0));
        else if (sortMode === 'title') items.sort((a, b) => String(a.titleRu || a.title).localeCompare(String(b.titleRu || b.title), 'ru'));
        else if (sortMode === 'year') items.sort((a, b) => Number(b.year || 0) - Number(a.year || 0));
        else if (sortMode === 'updated') items.sort((a, b) => Number(b.updatedAt || 0) - Number(a.updatedAt || 0));
        else items.sort((a, b) => Number(b.addedAt || 0) - Number(a.addedAt || 0));
        return items;
    }

    function exportList() {
        if (!admin.isAdmin() || !list.length) return;
        exportCollection('watchlist', list, listRevision);
    }

    async function fetchList() {
        try {
            const res = await profileFetch('/api/watchlist', { headers: { Accept: 'application/json' } });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || 'fetch_failed');
            list = sanitizeItems(data.items);
            listRevision = safeRevision(data.revision);
            saveToServer.loaded(list);
        } catch {
            list = [];
            listRevision = 0;
            document.getElementById('setup-warn').classList.remove('hidden');
            toast('Не удалось загрузить список', '#fca5a5');
        }
        document.getElementById('loading-state').classList.add('hidden');
        document.getElementById('cards-grid').classList.remove('hidden');
        setSortMode(sortMode);
        render();
    }

    const saveToServer = window.KrafenUI.collectionSaver({
        admin, indicator: saveInd, status: setSaveIndicator,
        read: () => list,
        apply(items, revision) {
            listRevision = revision;
            if (items) { list = sanitizeItems(items); render(); }
        },
        send: items => profileFetch('/api/watchlist', {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ items, revision: listRevision }),
        }),
    });

    function updateStats() {
        const total = list.length;
        const watched = list.filter((i) => i.status === 'watched').length;
        const watching = list.filter((i) => i.status === 'watching').length;
        const planned = list.filter((i) => i.status === 'planned').length;
        const dropped = list.filter((i) => i.status === 'dropped').length;
        const rated = list.filter((i) => itemRating(i) > 0);
        const avg = rated.length ? (rated.reduce((sum, i) => sum + itemRating(i), 0) / rated.length) : 0;
        const reviews = list.filter((i) => String(i.review || '').trim()).length;
        const favorites = list.filter((i) => i.favorite).length;
        document.getElementById('stats-row').innerHTML = `
            <span class="stat-chip"><strong>${total}</strong> всего</span>
            <span class="stat-chip watched"><strong>${watched}</strong> просмотрено</span>
            <span class="stat-chip watching"><strong>${watching}</strong> смотрю</span>
            <span class="stat-chip"><strong>${planned}</strong> планирую</span>
            <span class="stat-chip dropped"><strong>${dropped}</strong> брошено</span>
            <span class="stat-chip"><strong>★ ${avg ? avg.toFixed(1) : '—'}</strong> средний балл</span>
            <span class="stat-chip"><strong>${reviews}</strong> рецензий</span>
            ${favorites ? `<span class="stat-chip"><strong>★ ${favorites}</strong> в избранном</span>` : ''}
        `;
        const favBtn = document.getElementById('fav-toggle');
        if (favBtn) favBtn.classList.toggle('active', favoriteOnly);
        const favClear = document.getElementById('fav-clear');
        if (favClear) favClear.classList.toggle('hidden', !favoriteOnly);
        const tagLine = document.getElementById('tag-filter-line');
        const tagList = document.getElementById('tag-filter-list');
        if (tagLine && tagList) {
            const tags = collectTags(list);
            tagLine.classList.toggle('hidden', tags.length === 0);
            tagList.innerHTML = tags
                .map((tag) => `<button class="tag-chip ${tag.toLowerCase() === tagFilter.toLowerCase() && tagFilter ? 'tag-active' : ''}" type="button" data-tag-select="${escapeHTML(tag)}">#${escapeHTML(tag)}</button>`)
                .join('');
        }
        const selLine = document.getElementById('tag-selected-line');
        const tagChip = document.getElementById('tag-filter-chip');
        if (selLine && tagChip) {
            selLine.classList.toggle('hidden', !tagFilter);
            tagChip.textContent = `#${tagFilter || '—'} ×`;
        }
    }

    function cardHTML(item, idx) {
        const title = escapeHTML(item.titleRu || item.title);
        const id = escapeHTML(item.id);
        const typeL = escapeHTML(TYPE_LABEL[item.type] || item.type);
        const statL = escapeHTML(STATUS_LABEL[item.status] || item.status);
        const badgeCls = STATUS_BADGE[item.status] || 'muted';
        const posterSrc = proxyImgUrl(item.poster);
        const rating = itemRating(item);
        const tags = itemTags(item);
        const hasReview = Boolean(String(item.review || '').trim());
        return `
            <article class="media-card kf-stagger-item" style="--i:${Math.min(idx || 0, 12)}" data-id="${id}">
                <div class="poster-wrap">
                    ${posterSrc
                        ? `<img src="${escapeHTML(posterSrc)}" alt="${title}" loading="lazy" decoding="async" data-fallback-text="${typeL}">`
                        : `<div class="no-poster">${typeL}</div>`}
                    ${rating ? `<span class="card-rating" title="Моя оценка">${rating}</span>` : ''}
                    ${item.favorite ? '<span class="card-fav" title="В избранном">★</span>' : ''}
                    <div class="card-overlay">
                        <button class="ov-btn review" type="button" data-card-action="review" data-id="${id}">${hasReview ? 'Рецензия ✎' : 'Оценить ★'}</button>
                        <button class="ov-btn watched" type="button" data-card-action="status" data-id="${id}" data-status="watched">Просмотрено</button>
                        <button class="ov-btn watching" type="button" data-card-action="status" data-id="${id}" data-status="watching">Смотрю</button>
                        <button class="ov-btn planned" type="button" data-card-action="status" data-id="${id}" data-status="planned">Планирую</button>
                        <button class="ov-btn dropped" type="button" data-card-action="status" data-id="${id}" data-status="dropped">Брошено</button>
                        <button class="ov-btn remove" type="button" data-card-action="remove" data-id="${id}">Удалить</button>
                    </div>
                </div>
                <div class="card-info">
                    <h3 class="card-title">${title}</h3>
                    <div class="card-meta">
                        <span class="year">${escapeHTML(item.year || '—')}</span>
                        <span>${typeL}</span>
                    </div>
                    ${tags.length ? `<div class="tag-row">${tags.slice(0, 3).map((t) => `<button class="tag-chip" type="button" data-tag-select="${escapeHTML(t)}">#${escapeHTML(t)}</button>`).join('')}${tags.length > 3 ? `<span class="tag-chip">+${tags.length - 3}</span>` : ''}</div>` : ''}
                    <div class="card-foot">
                        <span class="status-badge ${badgeCls}"><span class="dot"></span>${statL}</span>
                        ${hasReview ? '<span class="review-flag">есть рецензия</span>' : ''}
                    </div>
                </div>
            </article>`;
    }

    function render() {
        updateStats();
        const filtered = visibleItems();

        const grid = document.getElementById('cards-grid');
        const empty = document.getElementById('empty-state');
        if (!filtered.length) {
            grid.innerHTML = '';
            empty.classList.remove('hidden');
            let hint = 'В этой выборке пока пусто.';
            if (admin.isAdmin()) {
                hint = tagFilter || favoriteOnly
                    ? 'Под текущие фильтры ничего не попало — сбрось тег или избранное.'
                    : 'Ничего не найдено — нажми «+ Добавить тайтл», чтобы пополнить коллекцию.';
            } else if (tagFilter || favoriteOnly) {
                hint = 'Под текущие фильтры ничего не попало.';
            }
            document.getElementById('empty-hint').textContent = hint;
            return;
        }
        empty.classList.add('hidden');
        grid.innerHTML = filtered.map(cardHTML).join('');
    }

    function addItem(item, status) {
        if (!admin.isAdmin()) return;
        const now = Date.now();
        const existing = list.find((i) => i.id === item.id);
        if (existing) {
            existing.status = status;
            existing.updatedAt = now;
        } else {
            list.unshift({
                ...item,
                status,
                rating: 0,
                review: '',
                tags: [],
                favorite: false,
                addedAt: now,
                updatedAt: now,
            });
        }
        render();
        saveToServer();
        toast(`${item.titleRu || item.title} → ${STATUS_LABEL[status]}`);
    }

    function changeStatus(id, status) {
        if (!admin.isAdmin()) return;
        const item = list.find((i) => i.id === id);
        if (!item) return;
        item.status = status;
        item.updatedAt = Date.now();
        render();
        saveToServer();
        toast(`${item.titleRu || item.title} → ${STATUS_LABEL[status]}`);
    }

    function removeItem(id) {
        if (!admin.isAdmin()) return;
        list = list.filter((i) => i.id !== id);
        render();
        saveToServer();
        toast('Удалено из списка');
    }

    /* ---------------- редактор рецензии и тегов ---------------- */

    function ratingLabel(value) {
        return value > 0 ? String(value) : '—';
    }

    function renderReviewStatusChoices() {
        document.getElementById('review-status-choices').innerHTML = Object.entries(STATUS_LABEL)
            .map(([key, label]) => `<button class="filter-pill ${reviewDraft.status === key ? 'active' : ''}" data-review-status="${key}" type="button">${escapeHTML(label)}</button>`)
            .join('');
    }

    function renderTagEditor() {
        document.getElementById('tag-edit-list').innerHTML = reviewDraft.tags
            .map((tag, idx) => `<span class="tag-edit-chip">#${escapeHTML(tag)}<button type="button" data-tag-remove="${idx}" aria-label="Убрать тег ${escapeHTML(tag)}">×</button></span>`)
            .join('');

        const used = new Set(reviewDraft.tags.map((t) => t.toLowerCase()));
        const suggestions = collectTags(list)
            .filter((tag) => !used.has(tag.toLowerCase()))
            .slice(0, 10);
        const box = document.getElementById('tag-suggestions');
        box.innerHTML = suggestions.length
            ? suggestions.map((tag) => `<button class="tag-chip" type="button" data-tag-suggest="${escapeHTML(tag)}">+ #${escapeHTML(tag)}</button>`).join('')
            : '';
        const input = document.getElementById('tag-input');
        input.disabled = reviewDraft.tags.length >= TAG_LIMIT;
        input.placeholder = input.disabled ? `максимум ${TAG_LIMIT} тегов` : 'Добавить тег и Enter…';
    }

    function updateReviewCounter() {
        const len = document.getElementById('review-text').value.length;
        document.getElementById('review-count').textContent = `${len} / ${REVIEW_LIMIT}`;
    }

    function syncFavButton() {
        const btn = document.getElementById('review-fav-btn');
        btn.classList.toggle('active', reviewDraft.favorite);
        btn.textContent = reviewDraft.favorite ? '★ В избранном' : '★ В избранное';
    }

    function openReviewEditor(item) {
        if (!admin.isAdmin()) return;
        reviewTarget = item;
        reviewDraft = {
            status: item.status,
            rating: itemRating(item),
            review: String(item.review || ''),
            tags: itemTags(item).slice(0, TAG_LIMIT),
            favorite: Boolean(item.favorite),
        };
        document.getElementById('review-modal-title').textContent = item.titleRu || item.title;
        document.getElementById('review-eyebrow').textContent = 'оценка, рецензия и теги';
        document.getElementById('review-poster').innerHTML = item.poster
            ? `<img src="${escapeHTML(proxyImgUrl(item.poster))}" alt="" loading="lazy" data-fallback-text="${escapeHTML(TYPE_LABEL[item.type] || '')}">`
            : `<div class="no-poster">${escapeHTML(TYPE_LABEL[item.type] || '—')}</div>`;
        document.getElementById('review-title').textContent = item.titleRu || item.title;
        document.getElementById('review-meta').textContent = `${TYPE_LABEL[item.type] || item.type} · ${item.year || '—'}`;
        document.getElementById('review-rating').value = reviewDraft.rating;
        document.getElementById('review-rating-value').textContent = ratingLabel(reviewDraft.rating);
        document.getElementById('review-text').value = reviewDraft.review;
        document.getElementById('tag-input').value = '';
        document.getElementById('review-remove-btn').classList.remove('hidden');
        updateReviewCounter();
        renderReviewStatusChoices();
        renderTagEditor();
        syncFavButton();
        openModal('modal-review');
    }

    function openReviewForNew(item) {
        if (!admin.isAdmin() || !item) return;
        selectedSearchItem = item;
        openReviewEditor({
            ...item,
            status: 'watched',
            rating: 0,
            review: '',
            tags: [],
            favorite: false,
        });
        document.getElementById('review-eyebrow').textContent = 'новый тайтл в коллекции';
        document.getElementById('review-remove-btn').classList.add('hidden');
    }

    function openReviewViewer(item) {
        const rating = itemRating(item);
        document.getElementById('rv-poster').innerHTML = item.poster
            ? `<img src="${escapeHTML(proxyImgUrl(item.poster))}" alt="" loading="lazy" data-fallback-text="${escapeHTML(TYPE_LABEL[item.type] || '')}">`
            : `<div class="no-poster">${escapeHTML(TYPE_LABEL[item.type] || '—')}</div>`;
        document.getElementById('rv-rating').textContent = rating ? `${rating} / 10` : 'без оценки';
        document.getElementById('rv-title').textContent = item.titleRu || item.title;
        const st = STATUS_LABEL[item.status] || item.status;
        document.getElementById('rv-meta').textContent = `${TYPE_LABEL[item.type] || item.type} · ${item.year || '—'} · ${st}`;
        document.getElementById('rv-tags').innerHTML = itemTags(item)
            .map((tag) => `<button class="tag-chip" type="button" data-tag-filter="${escapeHTML(tag)}">#${escapeHTML(tag)}</button>`)
            .join('');
        const reviewBox = document.getElementById('rv-review');
        if (String(item.review || '').trim()) {
            reviewBox.className = 'view-review';
            reviewBox.textContent = item.review;
        } else {
            reviewBox.className = 'view-empty';
            reviewBox.textContent = 'Рецензии пока нет.';
        }
        openModal('modal-review-view');
    }

    function commitReview() {
        if (!admin.isAdmin()) return;
        const isNew = !list.some((i) => i.id === (reviewTarget?.id || ''));
        const now = Date.now();
        const target = isNew ? selectedSearchItem : list.find((i) => i.id === reviewTarget?.id);
        if (!target) return;

        const next = {
            ...target,
            status: reviewDraft.status,
            rating: reviewDraft.rating,
            review: document.getElementById('review-text').value.trim().slice(0, REVIEW_LIMIT),
            tags: reviewDraft.tags.slice(0, TAG_LIMIT),
            favorite: reviewDraft.favorite,
            addedAt: target.addedAt || now,
            updatedAt: now,
        };
        const idx = list.findIndex((i) => i.id === target.id);
        if (idx >= 0) list[idx] = next;
        else list.unshift(next);
        selectedSearchItem = null;
        render();
        saveToServer();
        closeModal('modal-review');
        toast(`${next.titleRu || next.title} — сохранено`);
    }

    function removeFromEditor() {
        if (!reviewTarget) return;
        const item = list.find((i) => i.id === reviewTarget.id);
        if (!item) return;
        if (!confirm(`Удалить «${item.titleRu || item.title}» из коллекции?`)) return;
        list = list.filter((i) => i.id !== item.id);
        render();
        saveToServer();
        closeModal('modal-review');
        toast('Удалено из списка');
    }

    let searchAbort = null;
    async function performSearch(query) {
        const el = document.getElementById('search-results');
        el.innerHTML = '<div class="spinner"></div>';
        searchCache = [];
        if (searchAbort) searchAbort.abort();
        searchAbort = new AbortController();
        const { signal } = searchAbort;
        try {
            const url = `/api/search?type=${encodeURIComponent(modalType)}&q=${encodeURIComponent(query)}`;
            const res = await fetch(url, { headers: { Accept: 'application/json' }, signal });
            const data = await res.json().catch(() => ({}));
            if (signal.aborted) return;
            if (!res.ok) {
                if (data.error === 'tmdb_key_missing') {
                    el.innerHTML = '<div class="warn-box">Не задан ключ TMDB на сервере: укажите <code>TMDB_ACCESS_TOKEN</code> или <code>TMDB_API_KEY</code> в файле <code>.env</code>.</div>';
                    return;
                }
                throw new Error(data.error || 'search_failed');
            }
            if (!data.results?.length) {
                el.innerHTML = '<div class="notice-box" style="text-align:center;">Ничего не найдено</div>';
                return;
            }
            searchCache = data.results;
            el.innerHTML = data.results.map((item, idx) => {
                const title = escapeHTML(item.titleRu || item.title);
                const orig = item.titleRu && item.title ? escapeHTML(item.title) : '';
                const posterSrc = proxyImgUrl(item.poster);
                return `
                    <div class="search-item">
                        <div class="search-poster">
                            ${posterSrc ? `<img src="${escapeHTML(posterSrc)}" alt="${title}" loading="lazy" data-fallback-search="1">` : '—'}
                        </div>
                        <div class="col">
                            <div class="search-title">${title}</div>
                            <div class="search-sub">${orig ? `${orig} · ` : ''}${escapeHTML(item.year || '—')}</div>
                        </div>
                        <div class="search-actions">
                            <button class="add-mini watched" type="button" data-search-index="${idx}" data-status="watched">Смотрел + рецензия</button>
                            <button class="add-mini watching" type="button" data-search-index="${idx}" data-status="watching">Смотрю</button>
                            <button class="add-mini planned" type="button" data-search-index="${idx}" data-status="planned">Планирую</button>
                            <button class="add-mini dropped" type="button" data-search-index="${idx}" data-status="dropped">Брошено</button>
                        </div>
                    </div>`;
            }).join('');
        } catch (err) {
            if (err && err.name === 'AbortError') return;
            el.innerHTML = '<div class="warn-box">Ошибка поиска — попробуйте ещё раз.</div>';
        }
    }

    bindModalDismiss((id) => {
        if (id === 'modal-add') {
            document.getElementById('search-input').value = '';
            document.getElementById('search-results').innerHTML = '';
            searchCache = [];
        }
    });

    document.getElementById('add-btn').addEventListener('click', () => {
        if (!admin.isAdmin()) return;
        openModal('modal-add');
        setTimeout(() => document.getElementById('search-input').focus(), 100);
    });

    document.querySelectorAll('#type-filters .filter-pill').forEach((btn) => {
        btn.addEventListener('click', () => {
            if (typeFilter === btn.dataset.type) return;
            typeFilter = btn.dataset.type;
            document.querySelectorAll('#type-filters .filter-pill').forEach((b) => b.classList.remove('active'));
            btn.classList.add('active');
            smoothSwap(render);
        });
    });

    document.querySelectorAll('#status-filters .filter-pill').forEach((btn) => {
        btn.addEventListener('click', () => {
            if (statusFilter === btn.dataset.status) return;
            statusFilter = btn.dataset.status;
            document.querySelectorAll('#status-filters .filter-pill').forEach((b) => b.classList.remove('active'));
            btn.classList.add('active');
            smoothSwap(render);
        });
    });

    document.getElementById('local-search').addEventListener('input', (e) => {
        localQuery = e.target.value.trim();
        render();
    });

    document.querySelectorAll('[data-modal-type]').forEach((btn) => {
        btn.addEventListener('click', () => {
            modalType = btn.dataset.modalType;
            document.querySelectorAll('[data-modal-type]').forEach((b) => b.classList.remove('active'));
            btn.classList.add('active');
            const q = document.getElementById('search-input').value.trim();
            if (q.length >= 2) performSearch(q);
            else {
                document.getElementById('search-results').innerHTML = '';
                searchCache = [];
            }
        });
    });

    document.getElementById('search-input').addEventListener('input', (e) => {
        const q = e.target.value.trim();
        clearTimeout(searchTimeout);
        if (q.length < 2) {
            document.getElementById('search-results').innerHTML = '';
            searchCache = [];
            return;
        }
        searchTimeout = setTimeout(() => performSearch(q), 360);
    });

    document.getElementById('search-results').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-search-index]');
        if (!btn) return;
        const item = searchCache[Number(btn.dataset.searchIndex)];
        if (!item) return;
        if (btn.dataset.status === 'watched') {
            closeModal('modal-add');
            openReviewForNew(item);
            return;
        }
        addItem(item, btn.dataset.status);
    });

    document.getElementById('cards-grid').addEventListener('click', (e) => {
        const tagBtn = e.target.closest('[data-tag-select]');
        if (tagBtn) {
            setTagFilter(tagBtn.dataset.tagSelect);
            return;
        }
        const btn = e.target.closest('[data-card-action]');
        if (btn) {
            const id = btn.dataset.id;
            if (btn.dataset.cardAction === 'remove') removeItem(id);
            else if (btn.dataset.cardAction === 'status') changeStatus(id, btn.dataset.status);
            else if (btn.dataset.cardAction === 'review') {
                const item = list.find((i) => i.id === id);
                if (item) openReviewEditor(item);
            }
            return;
        }
        if (admin.isAdmin() && matchMedia('(pointer: coarse)').matches) {
            const card = e.target.closest('.media-card');
            if (card) {
                const already = card.classList.contains('touch-open');
                document.querySelectorAll('.media-card.touch-open').forEach((c) => c.classList.remove('touch-open'));
                if (!already) card.classList.add('touch-open');
            }
            return;
        }
        const card = e.target.closest('.media-card');
        if (card) {
            const item = list.find((i) => i.id === card.dataset.id);
            if (item) openReviewViewer(item);
        }
    });

    document.addEventListener('click', (e) => {
        if (!e.target.closest('.media-card')) {
            document.querySelectorAll('.media-card.touch-open').forEach((c) => c.classList.remove('touch-open'));
        }
    });

    document.addEventListener('error', (e) => {
        const img = e.target;
        if (!(img instanceof HTMLImageElement)) return;
        if (img.dataset.fallbackSearch) {
            img.replaceWith(document.createTextNode('—'));
            return;
        }
        if (!img.dataset.fallbackText) return;
        const fallback = document.createElement('div');
        fallback.className = 'no-poster';
        fallback.textContent = img.dataset.fallbackText;
        img.replaceWith(fallback);
    }, true);

    function setTagFilter(tag) {
        const next = tag || '';
        tagFilter = tagFilter.toLowerCase() === next.toLowerCase() ? '' : next;
        closeModal('modal-review-view');
        smoothSwap(render);
    }

    function setSortMode(mode) {
        sortMode = mode;
        render();
    }

    /* ---- обработчики рецензии ---- */
    document.getElementById('review-rating').addEventListener('input', (e) => {
        reviewDraft.rating = Number(e.target.value) || 0;
        document.getElementById('review-rating-value').textContent = ratingLabel(reviewDraft.rating);
    });
    document.getElementById('review-status-choices').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-review-status]');
        if (!btn) return;
        reviewDraft.status = btn.dataset.reviewStatus;
        renderReviewStatusChoices();
    });
    document.getElementById('review-text').addEventListener('input', updateReviewCounter);
    document.getElementById('review-fav-btn').addEventListener('click', () => {
        reviewDraft.favorite = !reviewDraft.favorite;
        syncFavButton();
    });
    document.getElementById('tag-input').addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ',') {
            e.preventDefault();
            reviewDraft.tags = addTag(reviewDraft.tags, e.target.value);
            e.target.value = '';
            renderTagEditor();
            return;
        }
        if (e.key === 'Backspace' && !e.target.value && reviewDraft.tags.length) {
            reviewDraft.tags = reviewDraft.tags.slice(0, -1);
            renderTagEditor();
        }
    });
    document.getElementById('tag-input').addEventListener('blur', (e) => {
        if (!e.target.value.trim()) return;
        reviewDraft.tags = addTag(reviewDraft.tags, e.target.value);
        e.target.value = '';
        renderTagEditor();
    });
    document.getElementById('tag-input').addEventListener('change', (e) => {
        if (!e.target.value.trim()) return;
        reviewDraft.tags = addTag(reviewDraft.tags, e.target.value);
        e.target.value = '';
        renderTagEditor();
    });
    document.getElementById('tag-editor').addEventListener('click', (e) => {
        const remove = e.target.closest('[data-tag-remove]');
        if (remove) {
            reviewDraft.tags = reviewDraft.tags.filter((_, i) => i !== Number(remove.dataset.tagRemove));
            renderTagEditor();
            return;
        }
        const suggest = e.target.closest('[data-tag-suggest]');
        if (suggest) {
            reviewDraft.tags = addTag(reviewDraft.tags, suggest.dataset.tagSuggest);
            renderTagEditor();
        }
    });
    document.getElementById('review-save-btn').addEventListener('click', commitReview);
    document.getElementById('review-remove-btn').addEventListener('click', removeFromEditor);

    /* ---- фильтры: сортировка, избранное, теги ---- */
    document.getElementById('sort-select').addEventListener('change', (e) => {
        smoothSwap(() => setSortMode(e.target.value));
    });
    document.getElementById('fav-toggle').addEventListener('click', () => {
        favoriteOnly = !favoriteOnly;
        smoothSwap(render);
    });
    document.getElementById('fav-clear').addEventListener('click', () => {
        favoriteOnly = false;
        smoothSwap(render);
    });
    document.getElementById('tag-filter-chip').addEventListener('click', () => setTagFilter(''));
    document.getElementById('tag-filter-list').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tag-select]');
        if (btn) setTagFilter(btn.dataset.tagSelect);
    });
    document.getElementById('rv-tags').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tag-filter]');
        if (btn) setTagFilter(btn.dataset.tagFilter);
    });
    document.getElementById('export-btn').addEventListener('click', exportList);
    document.getElementById('pick-random-btn')?.addEventListener('click', () => {
        const domIds = Array.from(document.querySelectorAll('#cards-grid .media-card[data-id]')).map((el) => el.dataset.id);
        const visible = list.filter((it) => domIds.includes(it.id));
        const planned = statusFilter === 'all' ? visible.filter((it) => it.status === 'planned') : [];
        const pool = planned.length ? planned : visible;
        if (!pool.length) {
            toast('Нет доступных карточек под текущим фильтром', '#fde68a');
            return;
        }
        const pick = pool[Math.floor(Math.random() * pool.length)];
        openReviewViewer(pick);
        toast(`Выпал тайтл: ${pick.titleRu || pick.title}`);
    });

    bindModalDismiss((id) => {
        if (id === 'modal-review') {
            reviewTarget = null;
            selectedSearchItem = null;
        }
    });

    admin.check();
    fetchList();
});
