const { chromium } = require(process.env.PW_MODULE || 'playwright');
const assert = require('node:assert/strict');


(async () => {
    const browser = await chromium.launch({executablePath: process.env.CHROME_PATH, timeout: 8000});
    try {
        const page = await browser.newPage({serviceWorkers:'block'});
        page.setDefaultTimeout(4000);
        const errors = [];
        page.on('pageerror', e => errors.push(e.message));
        await page.route('**/*', route => {
            const url = new URL(route.request().url());
            if (url.origin !== 'https://site.test') return route.abort();
            const file = url.pathname.slice(1);
            if (/^(danonsha\/)?(index|setup|wishlist|gamelist|watchlist|wrapped|danonsha|tasks|admin)\.html$|^(app|cmdk|setup|wishlist|gamelist|watchlist)\.js$|^(style|fonts)\.css$|^fonts\/[\w-]+\.woff2$/.test(file))
                return route.fulfill({path:file});
            return route.fulfill({json:{items:[], revision:1}});
        });
        // Artwork should survive repeated polling and late events from old tracks.
        const metrics = [];
        await page.route('**/api/music-art/metrics', r => {
            metrics.push(r.request().postDataJSON());
            return r.fulfill({status:204});
        });
        let restricted = true;
        await page.route('**/api/music-art/test?yandex=true', r => r.fulfill(restricted
            ? {status:204, headers:{'X-Yandex-Art':'http-451','Cache-Control':'no-store'}}
            : {path:'icon-192.png'}));
        let song = {name:'One',yandexArt:'/api/music-art/test?yandex=true',url:'https://open.spotify.com/track/' + 'A'.repeat(22)};
        await page.route('**/api/spotify', r => r.fulfill({json:{
            track:song, recent:[{name:'Broken',image:'https://site.test/missing-cover'}]
        }}));
        await page.route('**/api/music-cover/*', r => r.fulfill({path:'icon-192.png'}));
        await page.route('**/missing-cover', r => r.fulfill({status:404}));
        await page.goto('https://site.test/index.html');
        await page.waitForFunction(() => document.querySelector('#music-art-container img')?.naturalWidth > 0);
        await page.click('#music-history-toggle');
        await page.waitForFunction(() => document.querySelector('.music-history-art')?.textContent === '♪');
        const oldArt = await page.locator('#music-art-container img').elementHandle();
        const repoll = () => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
        await Promise.all([page.waitForResponse('**/api/spotify'), repoll()]);
        await page.evaluate(() => new Promise(requestAnimationFrame));
        assert(await oldArt.evaluate(img => img.isConnected));
        delete song.yandexArt;
        await Promise.all([page.waitForResponse('**/api/spotify'), repoll()]);
        await page.waitForFunction(() => !document.querySelector('#music-art-container').dataset.imgSrc.includes('yandex'));
        assert(await oldArt.evaluate(img => img.isConnected), 'cooldown should retain the loaded fallback');
        assert.equal(metrics.length, 1);
        // Retry after cooldown without clearing or reporting the same fallback twice.
        song.yandexArt = '/api/music-art/test?yandex=true';
        await Promise.all([page.waitForResponse('**/api/music-art/test?yandex=true'), repoll()]);
        await page.evaluate(() => new Promise(requestAnimationFrame));
        assert(await oldArt.evaluate(img => img.isConnected && img.naturalWidth > 0));
        delete song.yandexArt;
        await repoll();
        await page.waitForFunction(() => !document.querySelector('#music-art-container').dataset.imgSrc.includes('yandex'));
        restricted = false;
        song.yandexArt = '/api/music-art/test?yandex=true';
        await repoll();
        await page.waitForFunction(() => document.querySelector('#music-blur').style.backgroundImage.includes('yandex'));
        assert.equal(metrics.length, 1);
        song = {name:'Two',url:'https://open.spotify.com/track/' + 'B'.repeat(22)};
        await repoll();
        await page.waitForFunction(() => document.querySelector('#music-blur').style.backgroundImage.includes('BBBB'));
        await oldArt.evaluate(img => img.dispatchEvent(new Event('error')));
        assert(await page.locator('#music-art-container img').evaluate(img => img.naturalWidth > 0));
        await page.unroute('**/api/spotify');
        assert.equal(metrics[0].fallback, true);
        assert.equal(metrics[0].source, 'spotify');
        assert.deepEqual(Object.keys(metrics[0]).sort(), ['fallback','ms','source']);
        await page.route('**/api/admin', r => r.fulfill({json:{ok:true}}));
        await page.route('**/api/admin/overview?*', r => r.fulfill({json:{
            ok:true, span_days:14, kpis:{period:{legacy_5xx:6857,status_2xx:19890,status_4xx:6109,artwork:{
                shown:3, shown_catalog:1, shown_direct:2, missing:1, fallback:1, load_ms:750, yandex_lookups:2, yandex_errors:0, yandex_451:2
            }}}
        }}));
        await page.setViewportSize({width:320,height:568});
        await page.goto('https://site.test/admin.html');
        await page.waitForFunction(() => document.querySelector('#artwork-rate').textContent === '75.0%');
        await page.locator('#artwork-details summary').click();
        await page.waitForFunction(() => {
            const panel = document.querySelector('#artwork-details').getBoundingClientRect();
            return panel.top >= document.querySelector('.topnav').getBoundingClientRect().bottom
                && panel.bottom <= document.querySelector('.dock').getBoundingClientRect().top;
        });
        const stats = await page.locator('#artwork-stats').innerText();
        assert.match(stats, /250 мс/);
        assert.match(stats, /Технические ошибки Яндекса\s+0/);
        assert.match(stats, /Правовые ограничения\s+Яндекс · HTTP 451\s+2/);
        await page.evaluate(() => document.fonts.ready);
        for (const [width,height] of [[320,760],[390,844],[1440,900]]) {
            await page.setViewportSize({width,height});
            const card = await page.locator('.http-card').evaluate(el => {
                el.scrollIntoView({block:'center',behavior:'instant'});
                const rect = el.getBoundingClientRect();
                return {
                    overflow: el.scrollWidth - el.clientWidth,
                    top: rect.top - document.querySelector('.topnav').getBoundingClientRect().bottom,
                    bottom: document.querySelector('.dock').getBoundingClientRect().top - rect.bottom
                };
            });
            assert(card.overflow <= 1, 'Horizontal overflow at ' + width);
            if (width <= 680) assert(card.top >= 0 && card.bottom >= 0, width + ' ' + JSON.stringify(card));
        }
        await page.unroute('**/api/admin');
        await page.unroute('**/api/admin/overview?*');
        await page.unroute('**/api/music-art/metrics');
        await page.unroute('**/api/music-art/test?yandex=true');
        console.log('Passed artwork telemetry and responsive admin panel');
        console.log('Passed music covers and history fallback');
        // A delayed font must not resize the brand after the first frame.
        await page.setViewportSize({width:390,height:844});
        await page.route('**/*.woff2', async route => {
            await new Promise(resolve => setTimeout(resolve, 900));
            await route.fallback();
        });
        await page.goto('https://site.test/wrapped.html', {waitUntil:'domcontentloaded'});
        const brand = page.locator('.brand').first();
        const initialWidth = await brand.evaluate(el => el.offsetWidth);
        await page.evaluate(() => document.fonts.ready);
        assert.equal(await brand.evaluate(el => el.offsetWidth), initialWidth);
        assert(await page.evaluate(() => [...document.fonts].some(face =>
            face.family.includes('Medula One') && face.status === 'loaded')));
        // A downloaded optional face can remain unused until the next visit.
        await page.goto('https://site.test/index.html', {waitUntil:'domcontentloaded'});
        await page.evaluate(() => document.fonts.ready);
        const cdp = await page.context().newCDPSession(page);
        await cdp.send('DOM.enable');
        await cdp.send('CSS.enable');
        const {root} = await cdp.send('DOM.getDocument');
        for (const [selector, family] of [['.hero-tagline','Cormorant Infant'],['.hero-eyebrow','Manrope']]) {
            const {nodeId} = await cdp.send('DOM.querySelector', {nodeId:root.nodeId, selector});
            const {fonts} = await cdp.send('CSS.getPlatformFontsForNode', {nodeId});
            assert(fonts.some(f => f.isCustomFont && f.familyName.includes(family)), selector);
        }
        await cdp.detach();
        await page.unroute('**/*.woff2');
        console.log('Passed delayed fonts');
        for (const width of [320,375,390,768,1024,1440,1920,2560,3440,3840]) {
            await page.setViewportSize({width,height:800});
            await page.goto('https://site.test/index.html');
            assert.equal(await page.locator('.copy-btn').count(), 4);
            assert(await page.locator('.copy-btn').evaluateAll(nodes => nodes.every(node => {
                const rect = node.getBoundingClientRect();
                return rect.width && rect.left >= 0 && rect.right <= innerWidth;
            })), 'copy at ' + width);
        }
        await page.setViewportSize({width:375,height:800});
        for (const file of ['index','danonsha']) {
            await page.goto('https://site.test/' + file + '.html');
            await page.click('#menu-toggle');
            await page.keyboard.press('Shift+Tab');
            assert(await page.evaluate(() => !!document.activeElement.closest('.mobile-nav')));
            await page.keyboard.press('Escape');
            assert.equal(await page.evaluate(() => document.activeElement.id), 'menu-toggle');
        }
        const counters = {watchlist:'#stats-row strong', gamelist:'#stats-tabs strong',
            wishlist:'#category-tabs strong', setup:'#pc-count'};
        for (const prefix of ['', 'danonsha/']) {
            for (const [name, selector] of Object.entries(counters)) {
                const url = '**/api/' + name;
                let attempts = 0;
                await page.route(url, route => {
                    if (++attempts === 1) return route.fulfill({status:503});
                    if (attempts === 2) return route.fulfill({json:{}});
                    const items = prefix ? [] : [{id:'test',title:'Example',status:'planned'}];
                    return route.fulfill({json:{items,revision:1}});
                });
                await page.goto('https://site.test/' + prefix + name + '.html');
                const retry = page.getByRole('button',{name:'Повторить',exact:true});
                await retry.waitFor();
                assert((await retry.boundingBox()).height >= 44);
                assert(await page.getByRole('button',{name:'Атмосфера'}).count());
                assert(await page.getByRole('link',{name:'Наверх'}).count());
                const count = page.locator(selector).first();
                assert.equal(await count.textContent(), '—');
                assert(!await page.locator('#empty-state').isVisible());
                if (name === 'watchlist') await page.fill('#local-search','Example');
                await Promise.all([page.waitForResponse(url), retry.click()]);
                assert.equal(await count.textContent(), '—');
                await retry.click();
                await page.locator('#setup-warn').waitFor({state:'hidden'});
                assert.equal(attempts,3);
                assert.equal(parseInt(await count.textContent()),prefix ? 0 : 1);
                if (name === 'watchlist') {
                    assert.equal(await page.inputValue('#local-search'),'Example');
                    assert.equal(await page.locator('#cards-grid .media-card').count(),prefix ? 0 : 1);
                }
                await page.unroute(url);
            }
        }
        console.log('Passed collection retry, invalid data, counts, filters and dock labels');
        await page.route('**/api/gamelist*', route => route.fulfill({
            json: {items:[{id:'sample',title:'Example',rating:5}],revision:1}
        }));
        await page.goto('https://site.test/gamelist.html');
        const game = page.locator('.game-name button').first();
        await game.press('Enter');
        await page.waitForSelector('#modal-view.open');
        for (const key of ['Shift+Tab','Tab']) {
            await page.keyboard.press(key);
            assert(await page.evaluate(() => !!document.activeElement.closest('#modal-view')));
        }
        await page.keyboard.press('Escape');
        assert(await game.evaluate(el => el === document.activeElement));
        await page.unroute('**/api/gamelist*');
        await page.goto('https://site.test/tasks.html');
        const task = page.locator('[data-task-id]').first();
        const pressed = await task.getAttribute('aria-pressed');
        await task.press('Space');
        assert.notEqual(await task.getAttribute('aria-pressed'), pressed);
        assert(await task.evaluate(el => el === document.activeElement));
        await page.route('**/api/wrapped*', async route => {
            const second = route.request().headers()['x-krafen-profile'] === 'danonsha';
            if (!second) await new Promise(resolve => setTimeout(resolve, 600));
            await route.fulfill({json:{summary:{total_watched:second ? 42 : 1}}}).catch(() => {});
        });
        await page.goto('https://site.test/wrapped.html');
        await page.click('[data-prof="danonsha"]');
        await page.waitForFunction(() => document.querySelector('#kpi-watched').textContent === '42');
        await page.waitForTimeout(700);
        assert.equal(await page.textContent('#kpi-watched'), '42');
        console.log('Passed copy controls, menus, tasks and Wrapped race');
        for (const width of [360,1440]) {
            await page.setViewportSize({width,height:800});
            for (const prefix of ['', 'danonsha/']) {
                for (const name of ['index','setup','wishlist','gamelist','watchlist']) {
                    const path = prefix + name + '.html';
                    await page.goto('https://site.test/' + path);
                    assert.deepEqual(errors, [], path + JSON.stringify(errors));
                    await page.waitForFunction(() => window.KrafenUI?.collectionSaver);
                    if (name !== 'index') {
                        await page.waitForSelector('#save-indicator[role=status]', {state:'attached'});
                        continue;
                    }
                    await page.waitForFunction(() => window.__kfCmdkLoaded);
                    await page.evaluate(() => {
                        const b = document.createElement('button');
                        b.id = 'origin'; document.body.append(b); b.focus();
                    });
                    await page.keyboard.press('Control+k');
                    await page.waitForSelector('#kf-cmd-input:focus');
                    await page.keyboard.type('zzzzz12345');
                    for (const key of ['Shift+Tab','Tab','Tab','Tab']) {
                        await page.keyboard.press(key);
                        assert(await page.evaluate(() => !!document.activeElement.closest('.kf-cmd-backdrop')));
                    }
                    await page.keyboard.press('Escape');
                    assert.equal(await page.evaluate(() => document.activeElement.id), 'origin');
                }
            }
            console.log('Passed width',width);
        }
        await page.goto('https://site.test/index.html');
        const counts = await page.evaluate(async () => {
            const timers = new Map();
            let id = 0, calls = 0;
            const schedule = window.setTimeout;
            window.setTimeout = (fn, delay, ...args) => {
                if (delay !== 5000) return schedule(fn, delay, ...args);
                timers.set(--id, fn);
                return id;
            };
            const cancel = window.clearTimeout;
            window.clearTimeout = key => { timers.delete(key); cancel(key); };
            const request = window.fetch;
            window.fetch = (url, opts) => {
                if (url === '/api/spotify') calls++;
                return request(url, opts);
            };
            async function change(hidden) {
                Object.defineProperty(document, 'hidden', {configurable:true, value:hidden});
                document.dispatchEvent(new Event('visibilitychange'));
                await new Promise(resolve => schedule(resolve, 100));
            }
            await change(true);
            calls = 0;
            for (let i=0; i<10; i++) {
                await change(false);
                await change(true);
                if (timers.size) throw Error('Music timer still active');
            }
            await change(false);
            return [calls, timers.size];
        });
        assert.deepEqual(counts, [11,1]);
        console.log('Passed ten visibility cycles');
        await page.goto('https://site.test/gamelist.html');
        const result = await page.evaluate(async () => {
            let rows = [{id:'a', title:'old'}], revision = 1, attempts = 0;
            const indicator = document.createElement('span');
            document.body.append(indicator);
            const save = window.KrafenUI.collectionSaver({
                admin: {isAdmin: () => true}, indicator,
                status: (_, message) => indicator.textContent = message,
                read: () => rows,
                apply(items, rev) { if (items) rows = items; revision = rev; },
                async send(items) {
                    attempts++;
                    if (attempts === 1) {
                        await new Promise(resolve => setTimeout(resolve, 20));
                        return Response.json({revision:2, items:[{id:'a',title:'old'}, {id:'b'}]}, {status:409});
                    }
                    if (attempts === 2) {
                        return Response.json({revision:3, items:[{id:'a',title:'remote'}, {id:'b'}]}, {status:409});
                    }
                    if (attempts === 3) throw Error('offline');
                    return Response.json({items,revision:revision+1});
                }
            });
            save.loaded(rows);
            rows[0].title = 'mine';
            const first = save();
            rows.push({id:'c'});
            save();
            const observer = new MutationObserver(() => {
                const button = document.querySelector('.version-choice button');
                if (button) { observer.disconnect(); button.click(); }
            });
            observer.observe(document.body, {childList:true});
            await first;
            const error = indicator.textContent;
            indicator.nextElementSibling.click();
            await new Promise(resolve => setTimeout(resolve, 30));
            return {rows, revision, attempts, error, status:indicator.textContent};
        });
        assert.deepEqual(result, {rows:[{id:'c'},{id:'a',title:'mine'},{id:'b'}],
            revision:4, attempts:4, error:'Не сохранено', status:'сохранено'});
        console.log('Passed concurrent edits, repeated conflict, offline retry');
        assert.deepEqual(errors, []);
    } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
