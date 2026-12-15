'use strict';

// Render an unpublished profile in a separate viewport. No profile request, view
// counter, player polling or third-party channel lookup belongs in the editor.
function createStudio(member) {
    const form = byId('edit');
    const panel = byId('studio');
    const frame = byId('studio-page');
    const launch = byId('studio-launch');
    const stage = byId('studio-stage');
    const device = byId('studio-device');
    const sections = byId('studio-section');
    const narrow = matchMedia('(max-width: 1039px)');
    const doc = frame.contentDocument;
    const win = frame.contentWindow;
    const id = key => doc.getElementById(key);
    const details = { badges:[], ...member.preview };
    let appearance = member.appearance || {};
    let saved = JSON.stringify(readProfile(form));
    let styleChanged = false;
    let wide = false;
    let expanded = false;
    let editing = false;
    let returnFocus;
    let timer;
    let clock;

    // Only copy the public shell. Forms, session controls and scripts stay outside.
    doc.documentElement.lang = 'ru';
    doc.documentElement.style.scrollbarWidth = 'none';
    for (const source of document.querySelectorAll('link[rel=stylesheet], head style')) {
        if (source.href?.includes('dashboard.css')) continue;
        const copy = source.cloneNode(true);
        if (source.nonce) copy.nonce = source.nonce;
        doc.head.append(copy);
    }
    const shell = doc.createElement('body');
    for (const key of ['glow','flash','mobile-nav','rail-progress','profile-rail','member-dock','home-cards','home-privacy']) {
        shell.append(byId(key).cloneNode(true));
    }
    for (const selector of ['.fog','.vignette','.grain','.rail-line']) {
        shell.append(document.querySelector(selector).cloneNode(true));
    }
    const nav = part(shell, 'nav', '', 'topnav');
    nav.append(document.querySelector('.brand').cloneNode(true));
    for (const key of ['member-links','menu-toggle','back']) nav.append(byId(key).cloneNode(true));
    const main = part(shell, 'main', '');
    for (const key of ['page-intro','collections','profile-blocks','bio','profile-social-links','spotify-widget','statsfm-widget']) {
        main.append(byId(key).cloneNode(true));
    }
    main.querySelector('#dash-open').remove();
    shell.querySelector('#member-dock').inert = true;

    function draftProfile(body) {
        const { layout } = body;
        const hidden = new Set(layout.hidden);
        // Remote integrations are not available until the owner publishes.
        hidden.add('spotify');
        hidden.add('statsfm');
        if (!layout.widgets.countdown?.date) hidden.add('countdown');
        const home = layout.home?.enabled ? { ...layout.home } : {};
        for (const key of ['wrapped','bot','url0','url1','url2','url3','url4']) {
            if (!/^https:\/\//i.test(home[key])) delete home[key];
        }
        if (!/^\d{2}-\d{2}$/.test(home.birthday)) delete home.birthday;
        return {
            partner:details.partner, username:member.username, display_name:body.display_name.trim() || member.username,
            bio:hidden.has('bio') ? '' : body.bio.trim(), appearance, home,
            widgets:layout.widgets, block_order:layout.order.filter(key => !hidden.has(key)),
            visible_sections:hidden.has('collections') ? [] : body.section_order.filter(key => body.public_sections.includes(key)),
            social_links:hidden.has('links') ? [] : body.social_links.filter(link => {
                if (link.hidden || !/^https:\/\//i.test(link.url)) return false;
                try { return Boolean(new URL(link.url).hostname); } catch { return false; }
            })
        };
    }

    function render(body) {
        const profile = draftProfile(body);
        const y = win.scrollY;
        doc.body.replaceWith(shell.cloneNode(true));
        showCollections(profile.username, profile.visible_sections, profile.visible_sections, doc);
        paintStyle(doc.body, 'profile', appearance);
        id('bio').textContent = profile.bio;
        id('bio').hidden = !profile.bio;
        const badges = id('public-awards');
        for (const key of details.badges) {
            if (key === 'author' && !body.bio.trim()) continue;
            if (key === 'artist' && !(appearance.avatar && appearance.banner && appearance.background)) continue;
            if (key === 'designer' && Object.keys(profile.widgets).length < 3) continue;
            if (awards[key]) part(badges, 'span', awards[key][0]);
        }
        badges.hidden = !badges.children.length;
        arrangeProfile(profile, doc);
        renderSocialLinks(profile.social_links, doc);
        profileHome(profile, true, doc);
        // A link in a draft must never navigate the frame or execute an action.
        for (const link of [...doc.links]) {
            const href = link.getAttribute('href');
            if (href?.startsWith('#')) link.dataset.jump = href.slice(1);
            link.removeAttribute('href');
            link.removeAttribute('target');
        }
        for (const button of doc.querySelectorAll('button')) button.disabled = true;
        for (const node of doc.querySelectorAll('.reveal')) {
            node.style.transition = 'none';
            node.style.animation = 'none';
            node.classList.add('visible');
        }
        const current = sections.value;
        sections.replaceChildren(new Option('Начало', 'page-intro'));
        for (const node of id('profile-blocks').querySelectorAll('section.section:not([hidden])')) {
            sections.add(new Option(node.querySelector('h2').textContent, node.id));
        }
        if (current && [...sections.options].some(option => option.value === current)) sections.value = current;
        win.scrollTo(0, y);
        clearInterval(clock);
        if (doc.querySelector('time[data-offset],time[data-deadline]')) {
            clock = setInterval(() => {
                if (!document.hidden) doc.querySelectorAll('time[data-offset],time[data-deadline]').forEach(tick);
            }, 1000);
        }
    }

    function update() {
        clearTimeout(timer);
        timer = setTimeout(() => {
            const body = readProfile(form);
            const dirty = saved !== JSON.stringify(body);
            const name = body.display_name.trim() || member.username;
            byId('name-count').textContent = body.display_name.length + ' / 60';
            byId('bio-count').textContent = body.bio.length + ' / 500';
            byId('dash-name').textContent = byId('dash-name').title = name;
            byId('sample-name').textContent = name;
            byId('sample-bio').textContent = body.bio;
            updateDashboardArt(appearance);
            for (const avatar of document.querySelectorAll('.dash-avatar:not(:has(img))')) {
                avatar.textContent = Array.from(name)[0].toUpperCase();
            }
            byId('edit-state').textContent = dirty ? 'Есть изменения' : 'Сохранено';
            byId('studio-state').textContent = dirty || styleChanged ? 'Черновик' : 'Сохранено';
            for (const tab of byId('dashboard-sidebar').querySelectorAll('a')) {
                tab.classList.toggle('unsaved', tab.hash === '#appearance' ? styleChanged : tab.hash === '#edit' && dirty);
            }
            if (panel.hidden) return;
            try {
                render(body);
                byId('studio-error').textContent = 'Музыка и каналы доступны на самой странице';
                byId('studio-error').hidden = !(body.spotify_public || body.statsfm_public ||
                    (body.layout.home?.enabled && (body.layout.home.twitch || body.layout.home.discord)));
            } catch (error) {
                byId('studio-error').hidden = false;
                byId('studio-error').textContent = 'Не удалось обновить предпросмотр. Проверь поля.';
                console.error(error);
            }
        }, 85);
    }

    function size() {
        if (panel.hidden || !stage.clientWidth) return;
        const width = wide ? 1366 : 390;
        const height = wide ? 850 : 800;
        const scale = Math.min(1, (stage.clientWidth - 28) / width, (stage.clientHeight - 28) / height);
        if (scale <= 0) return;
        device.style.width = width * scale + 'px';
        device.style.height = height * scale + 'px';
        frame.width = width;
        frame.height = height;
        frame.style.transform = 'scale(' + scale + ')';
    }
    function show() {
        panel.hidden = !editing || (narrow.matches && !expanded);
        launch.hidden = !editing || !narrow.matches;
        document.body.classList.toggle('with-studio', editing);
        if (panel.hidden) clearInterval(clock);
        size();
        update();
    }
    function expand(value) {
        if (expanded === value) return;
        expanded = value;
        document.body.classList.toggle('studio-full', value);
        launch.setAttribute('aria-expanded', String(value));
        document.querySelector('.topnav').inert = value;
        for (const node of panel.parentElement.children) {
            if (node !== panel && node.tagName !== 'TEMPLATE') node.inert = value;
        }
        if (value) returnFocus = narrow.matches ? launch : byId('studio-expand');
        show();
        if (value) byId('studio-close').focus();
        else returnFocus?.focus({preventScroll:true});
    }
    function format(desktop) {
        wide = desktop;
        byId('studio-phone').setAttribute('aria-pressed', String(!wide));
        byId('studio-wide').setAttribute('aria-pressed', String(wide));
        panel.classList.toggle('wide', wide);
        size();
        id(sections.value)?.scrollIntoView();
    }
    function escape(event) {
        if (event.key === 'Escape' && expanded) expand(false);
    }
    byId('studio-phone').onclick = () => format(false);
    byId('studio-wide').onclick = () => format(true);
    byId('studio-close').onclick = () => expand(false);
    byId('studio-expand').onclick = launch.onclick = () => expand(true);
    sections.onchange = () => id(sections.value)?.scrollIntoView();
    doc.addEventListener('click', event => {
        const link = event.target.closest('[data-jump]');
        if (link) {
            sections.value = link.dataset.jump;
            sections.onchange();
        }
    });
    doc.addEventListener('keydown', escape);
    document.addEventListener('keydown', escape);
    new ResizeObserver(size).observe(stage);
    narrow.addEventListener('change', show);
    form.addEventListener('change', update);
    return {
        community(data) { Object.assign(details, data); update(); },
        select(target) { editing = ['edit','builder','appearance'].includes(target); show(); },
        style(value, dirty) { appearance = value; styleChanged = dirty; update(); },
        saved(body) { saved = JSON.stringify(body); update(); },
        update
    };
}
