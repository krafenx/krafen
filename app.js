/* ==========================================================================
   Krafen — единое клиентское ядро (атмосфера, инерционный скролл, утилиты,
   админ-сессия и сохранение коллекций с защитой от конфликта ревизий).
   ========================================================================== */
(() => {
    const ATMO_KEY = 'krafen-atmo';

    const PROXY_IMG_HOSTS = new Set([
        'cdn.discordapp.com',
        'media.discordapp.net',
        'shikimori.io', 'shikimori.one',
        'nyaa.shikimori.one',
        'desu.shikimori.one',
        'dere.shikimori.one',
        'kawai.shikimori.one',
        'image.tmdb.org',
        'images.igdb.com',
        'i.scdn.co',
        'lastfm.freetls.fastly.net',
        'lastfm-img2.akamaized.net',
        'static-cdn.jtvnw.net',
        'drive.google.com',
        'lh3.googleusercontent.com',
        'images.weserv.nl',
        'm.media-amazon.com',
    ]);

    /* ---------- профили (krafen / danonsha) ---------- */
    // Профиль берётся из адреса: /danonsha/* — личный профиль, всё остальное — основной.
    // Через заголовок X-Krafen-Profile сервер понимает, чью коллекцию читать и чью
    // сессию проверять; у каждого профиля своя cookie.
    const member = document.documentElement.dataset.member;
    const collectionPath = /^\/(watchlist|gamelist|wishlist|setup)$/;
    const PAGE_PROFILE = (location.pathname === '/danonsha' || location.pathname.startsWith('/danonsha/'))
        ? 'danonsha'
        : 'krafen';
    // На /admin профиль выбирается логином при входе, поэтому он изменяемый.
    const PROFILE_KEY = 'krafen-admin-profile';
    let activeProfile = PAGE_PROFILE;
    if (location.pathname === '/admin' || location.pathname === '/admin.html') {
        try {
            const saved = localStorage.getItem(PROFILE_KEY);
            if (saved === 'krafen' || saved === 'danonsha') activeProfile = saved;
        } catch {}
    }

    function getProfile() {
        return activeProfile;
    }

    function setProfile(name) {
        if (name !== 'krafen' && name !== 'danonsha') return;
        activeProfile = name;
        try { localStorage.setItem(PROFILE_KEY, name); } catch {}
    }

    function profileFetch(url, options = {}) {
        if (member && url.startsWith('/api/') && collectionPath.test(url.slice(4))) {
            const preview = new URLSearchParams(location.search).get('view') === 'guest';
            const suffix = preview ? '?view=guest' : '';
            return fetch('/api/members/' + member + '/collections' + url.slice(4) + suffix, {
                ...options, credentials: 'same-origin', cache: 'no-store'
            });
        }
        const headers = new Headers(options.headers || {});
        headers.set('X-Krafen-Profile', activeProfile);
        return fetch(url, { ...options, headers, credentials: 'same-origin' });
    }

    /** Ссылка с учётом профиля: profilePath('/watchlist') → '/danonsha/watchlist'. */
    function profilePath(path) {
        if (!path || !path.startsWith('/')) return path;
        if (path === '/' || path.startsWith('/api/') || path.startsWith('/#') || path.startsWith('/assets/')) return path;
        return (activeProfile === 'danonsha' ? '/danonsha' : '') + path;
    }

    function escapeHTML(value) {
        return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;',
        }[ch]));
    }

    function safeHttpUrl(value, fallback = '') {
        const raw = String(value ?? '').trim();
        if (!raw) return fallback;
        try {
            const parsed = new URL(raw, location.origin);
            if (parsed.protocol === 'https:' || (parsed.protocol === 'http:' && parsed.origin === location.origin)) {
                return parsed.href;
            }
        } catch {}
        return fallback;
    }

    function proxyImgUrl(value, fallback = '') {
        const safe = safeHttpUrl(value, '');
        if (!safe) return fallback;
        try {
            const parsed = new URL(safe, location.origin);
            if (parsed.origin === location.origin) return safe;
            if (parsed.protocol === 'https:' && PROXY_IMG_HOSTS.has(parsed.hostname.toLowerCase())) {
                return `/api/img?u=${encodeURIComponent(parsed.href)}`;
            }
        } catch {}
        return safe;
    }

    /* ---------- уведомления (toast) ---------- */
    let toastTimer = null;
    function toast(message, color) {
        let el = document.getElementById('toast');
        if (!el) {
            el = document.createElement('div');
            el.id = 'toast';
            el.className = 'toast';
            el.setAttribute('role', 'status');
            el.setAttribute('aria-live', 'polite');
            document.body.appendChild(el);
        }
        el.textContent = message;
        el.style.color = color || '';
        el.style.borderColor = color ? `${color}55` : '';
        clearTimeout(toastTimer);
        el.classList.add('show');
        toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
    }

    /* ---------- blur-in появление при скролле ---------- */
    let revealObserver = null;
    function observeReveals(root = document) {
        const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
        const nodes = root.querySelectorAll('.reveal:not(.visible)');
        if (!nodes.length) return;
        if (reduced || !('IntersectionObserver' in window)) {
            nodes.forEach((el) => el.classList.add('visible'));
            return;
        }
        if (!revealObserver) {
            // Двусторонний reveal: блок появляется при входе в экран и снова
            // скрывается при уходе из него, поэтому при прокрутке вверх анимация повторяется.
            revealObserver = new IntersectionObserver((entries) => {
                entries.forEach((entry) => {
                    entry.target.classList.toggle('visible', entry.isIntersecting);
                });
            }, { threshold: 0.08, rootMargin: '0px 0px -6% 0px' });
        }
        nodes.forEach((el) => revealObserver.observe(el));
    }

    /* ---------- лёгкая предгенерация зерна (без live SVG feTurbulence) ---------- */
    let cachedGrainDataUrl = '';
    function initGrain() {
        const grainEl = document.querySelector('.grain');
        if (!grainEl) return;
        if (!cachedGrainDataUrl) {
            try {
                const c = document.createElement('canvas');
                c.width = 128;
                c.height = 128;
                const gctx = c.getContext('2d');
                const img = gctx.createImageData(128, 128);
                const d = img.data;
                let seed = 0x5f3759df;
                for (let i = 0; i < d.length; i += 4) {
                    seed = (seed * 1664525 + 1013904223) >>> 0;
                    const v = (seed >>> 24) & 255;
                    d[i] = v;
                    d[i + 1] = v;
                    d[i + 2] = v;
                    d[i + 3] = 255;
                }
                gctx.putImageData(img, 0, 0);
                cachedGrainDataUrl = `url("${c.toDataURL('image/png')}")`;
            } catch {}
        }
        if (cachedGrainDataUrl) {
            grainEl.style.backgroundImage = cachedGrainDataUrl;
        }
    }

    /* ---------- мгновенный prefetch внутренних страниц при наведении ---------- */
    const prefetchedUrls = new Set();
    function initNavPrefetch() {
        const prefetchHref = (rawHref) => {
            if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('mailto:') || rawHref.startsWith('javascript:')) return;
            let url;
            try {
                url = new URL(rawHref, location.origin);
            } catch {
                return;
            }
            if (url.origin !== location.origin || url.pathname === location.pathname) return;
            if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/vods/')) return;
            const key = url.pathname + url.search;
            if (prefetchedUrls.has(key)) return;
            prefetchedUrls.add(key);
            const link = document.createElement('link');
            link.rel = 'prefetch';
            link.as = 'document';
            link.href = key;
            document.head.appendChild(link);
        };

        document.addEventListener('pointerover', (e) => {
            const a = e.target.closest && e.target.closest('a[href]');
            if (a && !a.target && !a.hasAttribute('download')) prefetchHref(a.getAttribute('href'));
        }, { passive: true });
        document.addEventListener('touchstart', (e) => {
            const a = e.target.closest && e.target.closest('a[href]');
            if (a && !a.target && !a.hasAttribute('download')) prefetchHref(a.getAttribute('href'));
        }, { passive: true });
    }

    /* ---------- плавная смена фильтров / списков ---------- */
    function smoothSwap(targetOrFn, maybeFn) {
        const fn = typeof targetOrFn === 'function' ? targetOrFn : maybeFn;
        if (typeof fn !== 'function') return;
        const explicitTarget = typeof targetOrFn === 'function' ? null : targetOrFn;
        const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (!reduced && typeof document.startViewTransition === 'function' && !document.hidden) {
            const targetEl = explicitTarget || document.querySelector('#cards-grid, #game-list, #wish-list, #categories-container');
            const root = document.documentElement;
            root.classList.add('kf-swapping');
            if (targetEl) targetEl.style.viewTransitionName = 'kf-swap-target';
            try {
                const vt = document.startViewTransition(() => { fn(); });
                // Resizing or superseding a transition can reject ready even when the DOM update succeeds.
                vt.ready?.catch(() => {});
                Promise.resolve(vt.finished).catch(() => {}).finally(() => {
                    root.classList.remove('kf-swapping');
                    if (targetEl) targetEl.style.viewTransitionName = '';
                });
                return;
            } catch {
                root.classList.remove('kf-swapping');
                if (targetEl) targetEl.style.viewTransitionName = '';
            }
        }
        fn();
    }

    /* ---------- атмосфера: дождь + молнии + туман ---------- */
    function setAtmo(on, save) {
        document.body.classList.toggle('calm', !on);
        document.dispatchEvent(new Event('atmochange'));
        const btn = document.getElementById('atmo');
        if (btn) btn.style.opacity = on ? '1' : '.6';
        if (save) {
            try { localStorage.setItem(ATMO_KEY, on ? '1' : '0'); } catch {}
        }
    }

    function initRain() {
        const cv = document.getElementById('rain');
        if (!cv) return;
        const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (reduced) return;
        const ctx = cv.getContext('2d', { alpha: true, desynchronized: true }) || cv.getContext('2d');
        if (!ctx) return;

        let W = 0, H = 0;
        const BUCKET_ALPHAS = [0.08, 0.14, 0.22];
        let buckets = [[], [], []];
        let rainRaf = null, lastTs = 0, resizeTimer = null;

        function spawn(any) {
            return {
                x: Math.random() * W,
                y: any ? Math.random() * H : -20 - Math.random() * 40,
                l: 10 + Math.random() * 18,
                v: 8.5 + Math.random() * 8.5,
            };
        }

        function rebuildDrops() {
            W = cv.width = window.innerWidth;
            H = cv.height = window.innerHeight;
            const total = Math.min(260, Math.max(48, Math.floor(W / 7)));
            buckets = [[], [], []];
            for (let i = 0; i < total; i++) {
                buckets[i % 3].push(spawn(true));
            }
        }

        window.addEventListener('resize', () => {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(rebuildDrops, 100);
        }, { passive: true });
        rebuildDrops();

        function loop(now) {
            if (document.hidden) {
                rainRaf = null;
                return;
            }
            const dtScale = lastTs ? Math.min(2.4, Math.max(0.2, (now - lastTs) / 16.6667)) : 1;
            lastTs = now;

            ctx.clearRect(0, 0, W, H);
            ctx.strokeStyle = '#9aa4b8';
            ctx.lineWidth = 1;

            const dx = 0.6 * dtScale;
            for (let b = 0; b < 3; b++) {
                const list = buckets[b];
                if (!list.length) continue;
                ctx.globalAlpha = BUCKET_ALPHAS[b];
                ctx.beginPath();
                for (let i = 0; i < list.length; i++) {
                    const d = list[i];
                    ctx.moveTo(d.x, d.y);
                    ctx.lineTo(d.x - 1.5, d.y + d.l);
                    d.y += d.v * dtScale;
                    d.x -= dx;
                    if (d.y > H) {
                        d.x = Math.random() * W;
                        d.y = -20 - Math.random() * 30;
                    }
                }
                ctx.stroke();
            }
            rainRaf = requestAnimationFrame(loop);
        }

        function startRain() {
            if (document.hidden || document.body.classList.contains('calm')) {
                cancelAnimationFrame(rainRaf);
                rainRaf = null;
                ctx.clearRect(0, 0, W, H);
                return;
            }
            if (!rainRaf && !document.hidden) {
                lastTs = 0;
                rainRaf = requestAnimationFrame(loop);
            }
        }
        document.addEventListener('atmochange', startRain);
        document.addEventListener('visibilitychange', startRain);
        startRain();

        const flash = document.getElementById('flash');
        function schedule() {
            setTimeout(lightning, 6000 + Math.random() * 14000);
        }
        function lightning() {
            if (!flash || document.hidden || document.body.classList.contains('calm')) return schedule();
            const bursts = 1 + Math.floor(Math.random() * 3);
            let n = 0;
            (function flick() {
                flash.style.transition = 'none';
                flash.style.opacity = String(0.18 + Math.random() * 0.3);
                requestAnimationFrame(() => requestAnimationFrame(() => {
                    flash.style.transition = 'opacity .6s ease-out';
                    flash.style.opacity = '0';
                }));
                if (++n < bursts) setTimeout(flick, 90 + Math.random() * 140);
            })();
            schedule();
        }
        if (flash) setTimeout(lightning, 2500);
    }

    function initDock() {
        try {
            const saved = localStorage.getItem(ATMO_KEY);
            if (saved !== null) setAtmo(saved === '1', false);
        } catch {}

        const atmo = document.getElementById('atmo');
        if (atmo) {
            atmo.addEventListener('click', () => {
                setAtmo(document.body.classList.contains('calm'), true);
            });
        }
    }

    /* ---------- мобильное меню ---------- */
    function initMobileNav() {
        const toggle = document.getElementById('menu-toggle');
        const drawer = document.getElementById('mobile-nav');
        if (!toggle || !drawer) return;
        const closeBtn = drawer.querySelector('.mobile-nav-close');

        const close = () => {
            drawer.classList.remove('open');
            toggle.focus({preventScroll:true});
            document.body.classList.remove('nav-open');
            toggle.setAttribute('aria-expanded', 'false');
        };
        const open = () => {
            drawer.classList.add('open');
            closeBtn?.focus();
            document.body.classList.add('nav-open');
            toggle.setAttribute('aria-expanded', 'true');
        };

        toggle.addEventListener('click', () => {
            if (drawer.classList.contains('open')) close();
            else open();
        });
        if (closeBtn) closeBtn.addEventListener('click', close);
        drawer.addEventListener('click', event => { if (event.target.closest('a')) close(); });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && drawer.classList.contains('open')) close();
        });
        window.addEventListener('resize', () => {
            if (window.innerWidth > 980 && drawer.classList.contains('open')) close();
        }, { passive: true });
    }

    /* ---------- плавный инерционный скролл (dt-независимый 60–360 Гц, без reflow) ---------- */
    const damp = (a, b, lambda, dt) => b + (a - b) * Math.exp(-lambda * dt);
    const smooth = { target: 0, current: 0, glow: 0, glowT: 0, hero: 0, heroT: 0, rail: 0, railT: 0 };

    function anyOverlayOpen() {
        return Boolean(document.querySelector('.modal.open, .mobile-nav.open, .kf-cmd-backdrop.open'));
    }

    function initSmooth(dynamicRail = false) {
        const isTouch = matchMedia('(pointer: coarse)').matches;
        const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
        const heroInner = document.querySelector('.hero-inner');
        const ghostNodes = Array.from(document.querySelectorAll('.ghost'));
        const railLinks = document.querySelectorAll('.rail a');
        const railProgress = document.getElementById('rail-progress');
        const glow = document.getElementById('glow');

        let vh = window.innerHeight || 1;
        let maxScroll = Math.max(0, document.documentElement.scrollHeight - vh);
        let ghostOffsets = [];
        let kickFn = null;

        function measureLayout() {
            vh = window.innerHeight || 1;
            maxScroll = Math.max(0, document.documentElement.scrollHeight - vh);
            const sy = window.scrollY;
            ghostOffsets = ghostNodes.map((el) => {
                const parent = el.parentElement;
                return parent ? parent.getBoundingClientRect().top + sy : 0;
            });
            let clamped = false;
            if (smooth.target > maxScroll) {
                smooth.target = maxScroll;
                clamped = true;
            }
            if (smooth.current > maxScroll) {
                smooth.current = maxScroll;
                clamped = true;
            }
            if (clamped && kickFn) kickFn();
        }

        if ('ResizeObserver' in window) {
            const ro = new ResizeObserver(() => measureLayout());
            ro.observe(document.documentElement);
            const mainEl = document.querySelector('main');
            if (mainEl) ro.observe(mainEl);
        }
        window.addEventListener('resize', measureLayout, { passive: true });
        measureLayout();

        if (railLinks.length && !dynamicRail) {
            const secObserver = new IntersectionObserver((entries) => {
                entries.forEach((entry) => {
                    if (!entry.isIntersecting) return;
                    railLinks.forEach((a) => a.classList.toggle('active', a.dataset.sec === entry.target.id));
                });
            }, { rootMargin: '-40% 0px -40% 0px' });
            document.querySelectorAll('.section[id]').forEach((s) => secObserver.observe(s));
        }

        if (reduced || isTouch) {
            let touchRaf = null;
            const upd = () => {
                touchRaf = null;
                const y = window.scrollY;
                const rH = Math.max(0, vh * 0.64 - 40);
                if (railProgress) railProgress.style.transform = `translate3d(0, ${rH * (maxScroll > 0 ? Math.min(1, y / maxScroll) : 0)}px, 0)`;
            };
            kickFn = upd;
            window.addEventListener('scroll', () => {
                if (!touchRaf) touchRaf = requestAnimationFrame(upd);
            }, { passive: true });
            upd();
            return;
        }

        let raf = null;
        let lastFrameTs = 0;
        let lastProgrammaticY = Math.round(window.scrollY);
        let programmaticUntil = 0;

        function animate(now) {
            const dt = lastFrameTs ? Math.min(0.05, Math.max(0.001, (now - lastFrameTs) / 1000)) : (1 / 60);
            lastFrameTs = now;

            if (smooth.target > maxScroll) smooth.target = maxScroll;

            smooth.current = damp(smooth.current, smooth.target, 9.6, dt);
            if (Math.abs(smooth.target - smooth.current) < 0.15) smooth.current = smooth.target;

            lastProgrammaticY = Math.round(smooth.current);
            programmaticUntil = now + 90;
            window.scrollTo(0, smooth.current);

            smooth.hero = damp(smooth.hero, smooth.heroT, 8.2, dt);
            smooth.glow = damp(smooth.glow, smooth.glowT, 4.6, dt);
            smooth.rail = damp(smooth.rail, smooth.railT, 11.0, dt);

            const y = smooth.current;
            if (heroInner) {
                heroInner.style.transform = `translate3d(0, ${y * 0.28}px, 0)`;
                heroInner.style.opacity = String(Math.max(0, 1 - y / 660));
            }
            const p = maxScroll > 0 ? smooth.glow / maxScroll : 0;
            if (glow) glow.style.transform = `translate3d(0, ${(p - 0.5) * 52}vh, 0)`;
            if (railProgress) {
                const rSpan = Math.max(0, vh * 0.64 - 40);
                railProgress.style.transform = `translate3d(0, ${smooth.rail * rSpan}px, 0)`;
            }
            for (let i = 0; i < ghostNodes.length; i++) {
                const relTop = ghostOffsets[i] - y;
                if (relTop > -vh * 1.5 && relTop < vh * 1.8) {
                    ghostNodes[i].style.transform = `translate3d(0, ${relTop * -0.1}px, 0)`;
                }
            }

            if (Math.abs(smooth.target - smooth.current) > 0.15 || Math.abs(smooth.glow - smooth.glowT) > 0.4) {
                raf = requestAnimationFrame(animate);
            } else {
                raf = null;
                lastFrameTs = 0;
            }
        }

        function kick() {
            if (smooth.target > maxScroll) smooth.target = maxScroll;
            smooth.heroT = smooth.target;
            smooth.glowT = smooth.target;
            smooth.railT = maxScroll > 0 ? smooth.target / maxScroll : 0;
            if (!raf) {
                lastFrameTs = 0;
                raf = requestAnimationFrame(animate);
            }
        }
        kickFn = kick;

        window.addEventListener('wheel', (e) => {
            if (e.ctrlKey || anyOverlayOpen()) return;
            const sc = e.target.closest && e.target.closest('.chat-body, .modal-box, [data-scroll]');
            if (sc && sc.scrollHeight > sc.clientHeight) return;
            e.preventDefault();
            const mult = e.deltaMode === 1 ? 28 : (e.deltaMode === 2 ? vh * 0.85 : 1);
            const delta = e.deltaY * mult;
            smooth.target = Math.max(0, Math.min(maxScroll, smooth.target + delta));
            kick();
        }, { passive: false });

        window.addEventListener('scroll', () => {
            const sy = window.scrollY;
            if (performance.now() < programmaticUntil && Math.abs(sy - lastProgrammaticY) <= 6) return;
            if (Math.abs(sy - smooth.current) > 4) {
                smooth.current = sy;
                smooth.target = sy;
                kick();
            }
        }, { passive: true });

        window.addEventListener('keydown', (e) => {
            if (anyOverlayOpen()) return;
            const tag = (e.target && e.target.tagName) || '';
            if (/^(INPUT|TEXTAREA|SELECT)$/.test(tag) || e.target?.isContentEditable) return;
            const step = {
                PageDown: vh * 0.88,
                PageUp: -vh * 0.88,
                ArrowDown: 100,
                ArrowUp: -100,
                Home: -1e9,
                End: 1e9,
            }[e.key];
            if (step !== undefined) {
                smooth.target = Math.max(0, Math.min(maxScroll, smooth.target + step));
                e.preventDefault();
                kick();
            }
        });

        document.querySelectorAll('a[href^="#"]').forEach((a) => {
            a.addEventListener('click', (e) => {
                const href = a.getAttribute('href');
                if (!href || !href.startsWith('#')) return;
                if (href === '#' || href === '#top') {
                    e.preventDefault();
                    smooth.target = 0;
                    kick();
                    return;
                }
                let targetEl = null;
                try {
                    targetEl = document.getElementById(decodeURIComponent(href.slice(1)));
                } catch {}
                if (!targetEl) {
                    try { targetEl = document.querySelector(href); } catch {}
                }
                if (!targetEl) return;
                e.preventDefault();
                measureLayout();
                smooth.target = Math.max(0, Math.min(maxScroll, targetEl.getBoundingClientRect().top + window.scrollY - 36));
                kick();
            });
        });

        smooth.current = smooth.target = window.scrollY;
        kick();
    }

    /* ---------- модальные окна ---------- */
    function trapTab(event, root) {
        if (event.key !== 'Tab' || !root) return;
        const items = [...root.querySelectorAll('a[href], button, input, select, textarea, [tabindex]')]
            .filter(el => el.tabIndex >= 0 && !el.disabled && el.getClientRects().length && getComputedStyle(el).visibility === 'visible');
        const edge = event.shiftKey ? items[0] : items.at(-1);
        if (!root.contains(document.activeElement) || document.activeElement === edge) {
            event.preventDefault();
            (event.shiftKey ? items.at(-1) : items[0])?.focus();
        }
    }

    const previousFocus = new WeakMap();
    document.addEventListener('keydown', event => {
        trapTab(event, document.querySelector('.modal.open') || document.querySelector('.mobile-nav.open'));
    });

    function openModal(id) {
        const el = document.getElementById(id);
        if (!el) return;
        if (!el.classList.contains('open')) previousFocus.set(el, document.activeElement);
        el.setAttribute('role', 'dialog');
        el.setAttribute('aria-modal', 'true');
        const title = el.querySelector('.modal-title');
        if (title) {
            title.id ||= id + '-title';
            el.setAttribute('aria-labelledby', title.id);
        }
        el.classList.add('open');
        el.querySelector('[data-close], button, input')?.focus({preventScroll:true});
        document.body.style.overflow = 'hidden';
    }

    function closeModal(id) {
        const el = document.getElementById(id);
        if (!el) return;
        if (!el.classList.contains('open')) return;
        el.classList.remove('open');
        previousFocus.get(el)?.focus({preventScroll:true});
        previousFocus.delete(el);
        if (!document.querySelector('.modal.open')) {
            document.body.style.overflow = '';
        }
    }

    // Обработчики закрытия модалок навешиваются один раз на документ (делегирование),
    // а колбэки страниц хранятся в списке. Повторный вызов не дублирует обработчики,
    // и динамически добавленные модалки тоже работают.
    let _modalDismissBound = false;
    const _modalCloseCallbacks = [];

    function bindModalDismiss(onClose) {
        if (typeof onClose === "function" && !_modalCloseCallbacks.includes(onClose)) {
            _modalCloseCallbacks.push(onClose);
        }
        if (_modalDismissBound) return;
        _modalDismissBound = true;

        const notify = (id) => _modalCloseCallbacks.forEach((cb) => cb(id));

        document.addEventListener("click", (e) => {
            const closeBtn = e.target.closest("[data-close]");
            if (closeBtn) {
                const id = closeBtn.dataset.close;
                closeModal(id);
                notify(id);
                return;
            }
            if (e.target.classList.contains("modal")) {
                closeModal(e.target.id);
                notify(e.target.id);
            }
        });

        document.addEventListener("keydown", (e) => {
            if (e.key !== "Escape") return;
            Array.from(document.querySelectorAll(".modal.open")).forEach((modal) => {
                closeModal(modal.id);
                notify(modal.id);
            });
        });
    }

    /* ---------- единый менеджер админ-сессии ---------- */
    function memberEditor(onChange) {
        let editing = false;
        const home = '/' + member;
        const guestView = new URLSearchParams(location.search).get('view') === 'guest' ? '?view=guest' : '';
        const visible = document.documentElement.dataset.sections.split(',');
        document.querySelectorAll('.topnav .links a, .mobile-nav a').forEach(link => {
            if (collectionPath.test(link.pathname)) {
                if (!visible.includes(link.pathname.slice(1))) link.remove();
                else link.href = home + link.pathname + guestView;
            } else if (link.pathname === '/') {
                link.href = home + guestView;
                link.textContent = 'Профиль';
            } else if (link.pathname === '/danonsha') {
                link.href = '/dashboard';
                link.textContent = 'Кабинет';
            }
        });
        document.querySelectorAll('#lock-btn, #modal-admin, a[href^="/api/card/"], a[href^="/suggest"]').forEach(el => el.remove());
        const bar = document.getElementById('admin-bar');
        const account = document.createElement('a');
        account.className = 'btn-action';
        account.href = '/dashboard';
        account.textContent = 'Мой кабинет';
        bar?.replaceChildren('Редактирование коллекции', account);
        const heading = document.querySelector('.page-header-row .sec-eyebrow');
        if (heading) heading.textContent = home + ' · ' + heading.textContent;
        const footer = document.querySelector('.foot-name');
        if (footer) footer.textContent = member;
        window.addEventListener('pageshow', event => {
            if (event.persisted) location.reload();
        });
        function setAdmin(value) {
            editing = value && document.documentElement.dataset.edit === 'true';
            document.body.classList.toggle('is-admin', editing);
            onChange?.(editing);
        }
        return {
            isAdmin: () => editing,
            setAdmin,
            check() {},
            collectionLoaded: () => setAdmin(true)
        };
    }

    function createAdminController({ onChange } = {}) {
        if (member) return memberEditor(onChange);
        let active = false;
        const lockBtn = document.getElementById('lock-btn');
        const logoutBtn = document.getElementById('admin-logout-btn');
        const loginBtn = document.getElementById('login-btn');
        const passInput = document.getElementById('admin-password-input');
        const loginInput = document.getElementById('admin-login-input');
        const errBox = document.getElementById('admin-login-error');

        // Логин по умолчанию — профиль текущей страницы: /danonsha/* → danonsha.
        if (loginInput && !loginInput.value) loginInput.value = activeProfile;
        const adminBar = document.getElementById('admin-bar');

        const dashPath = '/admin';
        if (adminBar && !adminBar.querySelector('a[href="' + dashPath + '"]') && location.pathname !== dashPath) {
            const dashLink = document.createElement('a');
            dashLink.href = dashPath;
            dashLink.className = 'btn-action';
            dashLink.textContent = 'панель управления ↗';
            const firstAction = adminBar.querySelector('a.btn-action, button.btn-action');
            if (firstAction) adminBar.insertBefore(dashLink, firstAction);
            else adminBar.appendChild(dashLink);
        }

        function apply(next) {
            const wasActive = active;
            active = Boolean(next);
            document.body.classList.toggle('is-admin', active);
            if (!active && wasActive) {
                ['modal-add', 'modal-game', 'modal-item', 'modal-wish'].forEach((id) => closeModal(id));
            }
            if (lockBtn) {
                lockBtn.classList.toggle('is-admin-active', active);
                const label = active ? 'Выйти из режима администратора' : 'Войти в режим администратора';
                lockBtn.title = label;
                lockBtn.setAttribute('aria-label', label);
            }
            if (onChange) onChange(active);
        }

        async function check() {
            try {
                const res = await profileFetch('/api/admin', {
                    headers: { Accept: 'application/json' },
                });
                const data = await res.json().catch(() => ({}));
                apply(Boolean(res.ok && data.ok));
            } catch {
                apply(false);
            }
        }

        async function login() {
            if (!passInput) return;
            const password = passInput.value.trim();
            if (!password) return;
            const loginName = (loginInput?.value || activeProfile).trim().toLowerCase();
            if (loginBtn) {
                loginBtn.disabled = true;
                loginBtn.textContent = 'Проверка...';
            }
            if (errBox) errBox.classList.add('hidden');
            try {
                const res = await profileFetch('/api/admin', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ password, login: loginName }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                    if (errBox) {
                        if (data.error === 'admin_password_missing') {
                            const envName = data.profile === 'danonsha' ? 'ADMIN_PASSWORD_DANONSHA' : 'ADMIN_PASSWORD';
                            errBox.textContent = `На сервере не задан ${envName} (укажите его в .env).`;
                        } else if (data.error === 'invalid_password') {
                            errBox.textContent = `Неверный логин или пароль для профиля «${data.profile || loginName}».`;
                        } else {
                            errBox.textContent = 'Неверный пароль или сервер недоступен.';
                        }
                        errBox.classList.remove('hidden');
                    }
                } else {
                    if (data.profile) setProfile(data.profile);
                    apply(true);
                    closeModal('modal-admin');
                    passInput.value = '';
                    toast(`Режим администратора включён: ${getProfile()}`);
                }
            } catch {
                if (errBox) {
                    errBox.textContent = 'Ошибка соединения с сервером.';
                    errBox.classList.remove('hidden');
                }
            } finally {
                if (loginBtn) {
                    loginBtn.disabled = false;
                    loginBtn.textContent = 'Войти';
                }
            }
        }

        async function logout() {
            await profileFetch('/api/admin', {
                method: 'DELETE',
            }).catch(() => {});
            apply(false);
            toast('Вы вышли из режима администратора');
        }

        if (lockBtn) {
            lockBtn.addEventListener('click', () => {
                if (active) {
                    if (confirm('Выйти из режима администратора?')) logout();
                    return;
                }
                if (errBox) errBox.classList.add('hidden');
                openModal('modal-admin');
                setTimeout(() => passInput?.focus(), 100);
            });
        }
        if (logoutBtn) logoutBtn.addEventListener('click', logout);
        if (loginBtn) loginBtn.addEventListener('click', login);
        if (passInput) {
            passInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') login();
            });
        }

        return {
            isAdmin: () => active,
            setAdmin: apply,
            check,
            logout,
        };
    }

    function onReady(fn) {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', fn, { once: true });
        } else {
            fn();
        }
    }

    /* ---------- коллекции: теги, избранное и экспорт ---------- */
    const TAG_LIMIT = 12;
    const TAG_MAX_LEN = 28;

    /** Оставляем только объекты с непустым строковым id — остальное отбрасываем,
     *  чтобы битый ответ API не ломал рендер (sort/filter по null). */
    function sanitizeItems(value) {
        if (!Array.isArray(value)) return [];
        return value.filter((item) => item && typeof item === "object" && typeof item.id === "string" && item.id);
    }

    function normalizeTag(raw, maxLen = TAG_MAX_LEN) {
        return String(raw || '').replace(/\s+/g, ' ').trim().slice(0, maxLen);
    }

    function normalizeTags(value, limit = TAG_LIMIT) {
        if (!Array.isArray(value)) return [];
        const out = [];
        const seen = new Set();
        for (const raw of value) {
            const tag = normalizeTag(raw);
            const key = tag.toLowerCase();
            if (!tag || seen.has(key)) continue;
            seen.add(key);
            out.push(tag);
            if (out.length >= limit) break;
        }
        return out;
    }

    function addTag(tags, raw, limit = TAG_LIMIT) {
        const list = Array.isArray(tags) ? tags.slice() : [];
        const tag = normalizeTag(raw);
        if (!tag || list.length >= limit) return list;
        if (list.some((t) => String(t).toLowerCase() === tag.toLowerCase())) return list;
        list.push(tag);
        return list;
    }

    function collectTags(items) {
        const map = new Map();
        (Array.isArray(items) ? items : []).forEach((item) => {
            (Array.isArray(item?.tags) ? item.tags : []).forEach((tag) => {
                const key = String(tag).toLowerCase();
                if (!map.has(key)) map.set(key, String(tag));
            });
        });
        return [...map.values()].sort((a, b) => a.localeCompare(b, 'ru'));
    }

    function matchesTags(item, selected) {
        const wanted = (Array.isArray(selected) ? selected : []).map((t) => String(t).toLowerCase());
        if (!wanted.length) return true;
        const own = (Array.isArray(item?.tags) ? item.tags : []).map((t) => String(t).toLowerCase());
        return wanted.every((tag) => own.includes(tag));
    }

    function downloadJson(filename, payload) {
        try {
            const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 4000);
            return true;
        } catch {
            return false;
        }
    }

    function exportCollection(collection, items, revision) {
        const stamp = new Date().toISOString().slice(0, 10);
        const ok = downloadJson(`krafen-${collection}-${stamp}.json`, {
            format: 'krafen.collection.v1',
            collection,
            exportedAt: new Date().toISOString(),
            revision: Number(revision) || 0,
            items: Array.isArray(items) ? items : [],
        });
        if (ok) toast(`Экспортировано записей: ${Array.isArray(items) ? items.length : 0}`);
        else toast('Не удалось создать файл экспорта', '#fca5a5');
        return ok;
    }

    function initServiceWorker() {
        if (!('serviceWorker' in navigator)) return;
        const canSw = window.isSecureContext || location.protocol === 'https:' || location.hostname === 'localhost' || location.hostname === '127.0.0.1';
        if (!canSw) return;
        const reg = () => navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
        if (document.readyState === 'complete') reg();
        else window.addEventListener('load', reg, { once: true });
    }

    function initCommandPalette() {
        if (window.__kfCmdkLoaded || document.querySelector('script[src="/cmdk.js?v=19"]')) return;
        const s = document.createElement('script');
        s.setAttribute('data-cfasync', 'false');
        s.src = '/cmdk.js?v=19';
        s.defer = true;
        const nonceEl = document.querySelector('script[nonce]');
        if (nonceEl && nonceEl.nonce) s.nonce = nonceEl.nonce;
        document.head.appendChild(s);
    }

    function initSearchFromUrl() {
        const q = new URLSearchParams(location.search).get('q');
        if (!q || !q.trim()) return;
        setTimeout(() => {
            const inp = document.querySelector('#local-search, #list-search, #wish-search, input[type="search"]');
            if (!inp || inp.id === 'kf-cmd-input' || inp.value) return;
            inp.value = q.trim();
            inp.dispatchEvent(new Event('input', { bubbles: true }));
        }, 0);
    }

    function urlB64ToUint8Array(base64String) {
        const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
        const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
        const raw = atob(base64);
        const out = new Uint8Array(raw.length);
        for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
        return out;
    }

    const streamPush = {
        isSupported() {
            return (
                'Notification' in window
                && 'serviceWorker' in navigator
                && 'PushManager' in window
                && (window.isSecureContext || location.protocol === 'https:' || location.hostname === 'localhost' || location.hostname === '127.0.0.1')
            );
        },
        async ensureSwReady() {
            let reg = await navigator.serviceWorker.getRegistration('/');
            if (!reg) {
                reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
            }
            return await Promise.race([
                navigator.serviceWorker.ready,
                new Promise((_, reject) => setTimeout(() => reject(new Error('sw_timeout')), 8000)),
            ]);
        },
        async getSubscription() {
            if (!this.isSupported()) return null;
            try {
                const reg = await navigator.serviceWorker.getRegistration('/');
                if (!reg || !reg.active) return null;
                return await reg.pushManager.getSubscription();
            } catch {
                return null;
            }
        },
        async isSubscribed(channel) {
            const sub = await this.getSubscription();
            if (!sub) return false;
            if (!channel) return true;
            try {
                const res = await fetch('/api/push/status', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                    credentials: 'same-origin',
                    body: JSON.stringify({ endpoint: sub.endpoint, channel }),
                });
                if (!res.ok) return false;
                const data = await res.json();
                return Boolean(data.subscribed);
            } catch {
                return false;
            }
        },
        async toggle(channel) {
            if (!('Notification' in window) || !('serviceWorker' in navigator) || !('PushManager' in window)) {
                toast('Ваш браузер не поддерживает Web Push уведомления', '#fca5a5');
                return false;
            }
            if (!(window.isSecureContext || location.protocol === 'https:' || location.hostname === 'localhost' || location.hostname === '127.0.0.1')) {
                toast('Web Push работает только по HTTPS или localhost', '#fca5a5');
                return false;
            }
            if (Notification.permission === 'denied') {
                toast('Уведомления заблокированы — разрешите их в настройках сайта', '#fca5a5');
                return false;
            }

            try {
                // Запрашиваем разрешение сразу в том же user-gesture тике, пока браузер не сбросил активацию.
                if (Notification.permission === 'default') {
                    const perm = await Notification.requestPermission();
                    if (perm !== 'granted') {
                        toast('Разрешение на уведомления не выдано', '#fca5a5');
                        return false;
                    }
                }

                const reg = await this.ensureSwReady();
                let sub = await reg.pushManager.getSubscription();
                const currentlyOn = sub ? await this.isSubscribed(channel) : false;

                if (currentlyOn && sub) {
                    await fetch('/api/push/unsubscribe', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        credentials: 'same-origin',
                        body: JSON.stringify({ endpoint: sub.endpoint, channel }),
                    }).catch(() => {});
                    if (!channel) {
                        await sub.unsubscribe().catch(() => {});
                    }
                    toast('Уведомления о стриме отключены');
                    return false;
                }

                if (!sub) {
                    const keyRes = await fetch('/api/push/vapid-key', { headers: { Accept: 'application/json' } });
                    const keyData = await keyRes.json().catch(() => ({}));
                    if (!keyRes.ok || !keyData.publicKey) {
                        toast('Web Push на сервере пока не активен (проверьте pywebpush)', '#fca5a5');
                        return false;
                    }
                    sub = await reg.pushManager.subscribe({
                        userVisibleOnly: true,
                        applicationServerKey: urlB64ToUint8Array(keyData.publicKey),
                    });
                }

                const subRes = await fetch('/api/push/subscribe', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    credentials: 'same-origin',
                    body: JSON.stringify({ subscription: sub.toJSON(), channel: channel || 'krafen' }),
                });
                if (!subRes.ok) {
                    toast('Не удалось сохранить подписку на сервере', '#fca5a5');
                    return false;
                }
                toast('Уведомления о начале стрима включены', '#86efac');
                return true;
            } catch (err) {
                const msg = err && err.message === 'sw_timeout'
                    ? 'Service Worker не ответил вовремя — обновите страницу'
                    : 'Не удалось настроить уведомления в этом браузере';
                toast(msg, '#fca5a5');
                return false;
            }
        },
    };

    // Member pages share the visual layer without collection or admin handlers.
    if (document.currentScript?.hasAttribute('data-atmosphere-only')) {
        window.KrafenUI = { observeReveals, streamPush, proxyImgUrl, toast, initProfileScroll: () => initSmooth(true) };
        onReady(() => {
            initDock();
            initMobileNav();
            initGrain();
            initRain();
        });
        return;
    }

    onReady(() => {
        initGrain();
        observeReveals();
        document.documentElement.classList.add("motion-ready");
        initRain();
        initDock();
        initMobileNav();
        initSmooth();
        initNavPrefetch();
        initServiceWorker();
        initCommandPalette();
        initSearchFromUrl();
    });

    async function mergeCollection(base, local, remote, choose) {
        const byId = rows => new Map(rows.map(row => [row.id, row]));
        const original = byId(base), draft = byId(local), merged = byId(remote);
        const equal = (a, b) => a === b || (a && b &&
            Object.keys(a).length === Object.keys(b).length &&
            Object.keys(a).every(k => JSON.stringify(a[k]) === JSON.stringify(b[k])));
        for (const id of new Set([...original.keys(), ...draft.keys()])) {
            const before = original.get(id), mine = draft.get(id), theirs = merged.get(id);
            if (equal(mine, before) || equal(mine, theirs)) continue;
            if (!equal(theirs, before)) {
                const decision = await choose(mine, theirs, before);
                if (!decision) return null;
                if (decision === 'remote') continue;
            }
            if (mine) merged.set(id, mine);
            else merged.delete(id);
        }
        // Preserve the editor’s insertion order while retaining remote additions.
        const additions = local.filter(row => !original.has(row.id) && merged.get(row.id) === row);
        for (const row of additions) merged.delete(row.id);
        return [...additions, ...merged.values()];
    }

    function chooseVersion(mine, theirs, before) {
        const dialog = document.createElement('dialog');
        dialog.className = 'version-choice';
        const title = document.createElement('h2');
        const item = before || mine || theirs;
        title.textContent = 'Две версии записи «' + (item.title || item.name || item.id) + '»';
        dialog.append(title);
        const keys = [...new Set([...Object.keys(mine || {}), ...Object.keys(theirs || {})])]
            .filter(k => JSON.stringify(mine?.[k]) !== JSON.stringify(theirs?.[k]));
        for (const [row, value, label] of [[mine, 'local', 'Моя версия'], [theirs, 'remote', 'Версия с сервера']]) {
            const details = document.createElement('pre');
            details.textContent = row ? keys.map(k => k + ': ' + (row[k] ?? '—')).join('\n') : 'Запись удалена';
            const button = document.createElement('button');
            button.textContent = label;
            button.onclick = () => dialog.close(value);
            dialog.append(details, button);
        }
        const cancel = document.createElement('button');
        cancel.textContent = 'Отложить';
        cancel.onclick = () => dialog.close('');
        dialog.append(cancel);
        document.body.append(dialog);
        return new Promise(resolve => {
            dialog.onclose = () => { dialog.remove(); resolve(dialog.returnValue); };
            dialog.showModal();
        });
    }

    function collectionSaver({ read, apply, send, admin, indicator, status }) {
        let base = [], busy = false, pending = false, timer, dirty = false;
        const retry = document.createElement('button');
        retry.textContent = 'Повторить';
        retry.hidden = true;
        retry.onclick = async () => {
            if (retry.disabled || busy) return;
            if (member && dirty && !admin.isAdmin()) {
                retry.disabled = true;
                try {
                    const response = await fetch('/api/members/me', { cache: 'no-store', credentials: 'same-origin' });
                    if (!response.ok) throw Error('session');
                    const session = await response.json();
                    if (session.member?.username !== member) {
                        status('error', 'Войдите как /' + member + ' в другой вкладке');
                        return;
                    }
                    admin.setAdmin(true);
                } catch {
                    status('error', 'Не удалось проверить вход. Повторите попытку');
                    return;
                } finally {
                    retry.disabled = false;
                }
            }
            await save();
        };
        indicator.after(retry);
        indicator.setAttribute('role', 'status');
        window.addEventListener('beforeunload', event => {
            if (dirty) { event.preventDefault(); event.returnValue = true; }
        });
        async function save() {
            if (!admin.isAdmin()) return;
            dirty = pending = true;
            if (busy) return;
            busy = true;
            clearTimeout(timer);
            retry.hidden = true;
            let conflicts = 0;
            try {
                while (pending && admin.isAdmin()) {
                    pending = false;
                    const snapshot = structuredClone(read());
                    status('saving', 'сохранение…');
                    const res = await send(snapshot);
                    if (res.status === 401) { admin.setAdmin(false); throw Error('login'); }
                    const data = await res.json();
                    if (!Number.isInteger(data.revision)) throw Error('revision');
                    if (res.status === 409 && Array.isArray(data.items)) {
                        if (++conflicts > 3) throw Error("conflict");
                        const merged = await mergeCollection(base, read(), data.items, chooseVersion);
                        if (!merged) throw Error('paused');
                        base = structuredClone(data.items);
                        apply(merged, data.revision);
                        pending = true;
                        continue;
                    }
                    if (!res.ok) throw Error('save');
                    if (!Array.isArray(data.items)) throw Error('missing items');
                    const stored = new Set(data.items.map(item => item.id));
                    if (snapshot.some(item => !stored.has(item.id))) {
                        throw Error('rejected');
                    }
                    const next = pending
                        ? await mergeCollection(snapshot, read(), data.items, () => 'local')
                        : data.items;
                    base = structuredClone(data.items);
                    apply(next, data.revision);
                    window.dispatchEvent(new Event('collections-changed'));
                    dirty = pending;
                }
                if (dirty) throw Error('login');
                status('saved', 'сохранено');
                toast('Сохранено');
                timer = setTimeout(() => status('', ''), 1800);
            } catch (error) {
                const message = error.message === 'rejected' ? 'Часть записей не принята. Проверьте список' : 'Не сохранено';
                const loginHint = member ? 'Войдите как /' + member + ' в другой вкладке и повторите' : 'Войдите снова и повторите';
                status('error', error.message === 'login' ? loginHint : message);
                retry.hidden = false;
            } finally {
                busy = false;
            }
        }
        save.loaded = rows => {
            base = structuredClone(rows);
            admin.collectionLoaded?.();
        };
        return save;
    }

    window.KrafenUI = {
        collectionSaver,
        onReady,
        getProfile,
        setProfile,
        // обратная совместимость: PROFILE — профиль страницы
        PROFILE: PAGE_PROFILE,
        profileFetch,
        profilePath,
        escapeHTML,
        safeHttpUrl,
        proxyImgUrl,
        toast,
        observeReveals,
        smoothSwap,
        openModal,
        closeModal,
        bindModalDismiss,
        createAdminController,
        sanitizeItems,
        normalizeTag,
        normalizeTags,
        addTag,
        collectTags,
        matchesTags,
        downloadJson,
        exportCollection,
        streamPush,
        TAG_LIMIT,
        TAG_MAX_LEN,
    };
})();
