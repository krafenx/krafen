// Runs only against a disposable local server with its own DATA_DIR.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { randomBytes } = require('node:crypto');

async function signIn(tab, username, password) {
    await tab.goto('/dashboard');
    await tab.fill('#auth [name=username]', username);
    await tab.fill('#auth [name=password]', password);
    await tab.click('#enter');
    await tab.waitForSelector('#dashboard-overview-cards');
    assert.equal(await tab.getAttribute('#profile-url', 'href'), '/' + username);
}

async function verifyStudio(tab, username) {
    await tab.setViewportSize({width:1440, height:900});
    const writes = [];
    const record = request => {
        if (request.method() !== 'GET' && request.url().includes('/api/members/')) writes.push(request.url());
    };
    tab.on('request', record);
    const frame = tab.frameLocator('#studio-page');
    const check = async (selector, expected) => tab.waitForFunction(([selector, expected]) => {
        const doc = document.querySelector('#studio-page').contentDocument;
        return doc.querySelector(selector)?.textContent === expected;
    }, [selector, expected]);
    await tab.fill('#edit [name=display_name]', 'Новый профиль');
    await tab.fill('#edit [name=bio]', 'Черновик без публикации');
    await check('#heading', 'Новый профиль');
    await check('#bio', 'Черновик без публикации');
    await tab.click('#add-social-link');
    await tab.fill('.social-link-row [type=url]', 'https://t.me/example');
    await frame.locator('#socials [data-service=Telegram]').waitFor();
    await tab.uncheck('.social-link-row [type=checkbox]');
    await frame.locator('#socials').waitFor({state:'detached'});
    await tab.click('.dashboard-nav-link[href="#builder"]');
    await tab.uncheck('#show-bio');
    await check('#bio', '');
    await tab.uncheck('#show-collections');
    await frame.locator('#library').waitFor({state:'detached'});
    await tab.check('#show-collections');
    await tab.click('#apply-home');
    await frame.locator('time.time-value').waitFor();
    await tab.selectOption('#studio-section', 'library');
    await tab.waitForFunction(() => document.querySelector('#studio-page').contentWindow.scrollY > 0);
    await tab.click('.dashboard-nav-link[href="#appearance"]');
    await tab.click('[aria-label="Цвет #79e0cb"]');
    await tab.waitForFunction(() => document.querySelector('#studio-page').contentDocument.body.style.getPropertyValue('--accent') === '#79e0cb');
    await tab.click('#studio-wide');
    assert.equal(await tab.getAttribute('#studio-page', 'width'), '1366');
    await tab.click('#studio-expand');
    await tab.click('#studio-phone');
    assert.equal(await tab.getAttribute('#studio-page', 'width'), '390');
    await tab.keyboard.press('Escape');
    await tab.setViewportSize({width:320, height:720});
    await tab.click('#studio-launch');
    assert.equal(await tab.isVisible('body > .topnav'), false);
    assert.ok(await tab.isVisible('#studio-close'));
    await check('#heading', 'Новый профиль');
    await tab.click('#studio-close');
    await tab.click('.dashboard-nav-link[href="#edit"]');
    assert.equal(await tab.inputValue('#edit [name=bio]'), 'Черновик без публикации');
    assert.equal(await tab.isChecked('#public-profile'), false);
    assert.deepEqual(writes, []);
    tab.off('request', record);
    await tab.reload();
    await tab.waitForSelector('#dashboard-overview-cards');
    assert.equal(await tab.inputValue('#edit [name=display_name]'), username);
}

async function verifyConcurrentEdits({ member, username, password }, errors, visitors) {
    const second = await member.context().newPage();
    second.setDefaultTimeout(7500);
    second.on('pageerror', error => errors.push(error.message));
    const cases = [
        ['watchlist', { title: 'Title', type: 'movie', status: 'watched' }, '#review-text', '#review-save-btn', 'review'],
        ['gamelist', { title: 'Title', status: 'completed' }, '#review-input', '#save-game-btn', 'review'],
        ['wishlist', { title: 'Title', category: 'hardware', status: 'want' }, '#note-input', '#save-wish-btn', 'note'],
        ['setup', { name: 'Title', group: 'pc', category: 'CPU' }, '#note-input', '#save-item-btn', 'note']
    ];
    for (const [name, seed, field, submit, key] of cases) {
        const path = '/' + username + '/' + name;
        const api = '/api/members/' + username + '/collections/' + name;
        const read = async () => (await member.request.get(api)).json();
        const original = await read();
        assert.equal(original.items.length, 0);
        const result = await member.request.put(api, {
            headers: { Origin: new URL(member.url()).origin },
            data: { revision: original.revision, items: [{ id: 'editor-test', ...seed }] }
        });
        assert.equal(result.status(), 200, name);
        const row = 'body.is-admin article[data-id="editor-test"],body.is-admin .setup-card[data-id="editor-test"]';
        async function open(tab) {
            await tab.waitForSelector(row);
            if (name === 'watchlist') {
                await tab.hover('article[data-id="editor-test"]');
                await tab.click('[data-card-action=review][data-id="editor-test"]');
            } else await tab.locator(row).first().click();
            await tab.waitForSelector(field);
        }
        await Promise.all([member, second].map(async tab => { await tab.goto(path); await open(tab); }));
        await member.fill(field, 'first');
        await member.click(submit);
        await member.waitForSelector('#save-indicator.saved');
        assert.equal((await read()).items[0][key], 'first', name);
        await second.fill(field, 'second');
        await second.click(submit);
        await second.waitForSelector('.version-choice');
        await second.route('**' + api, route => route.abort('failed'), { times: 1 });
        await second.getByRole('button', { name: 'Моя версия', exact: true }).click();
        await second.waitForSelector('#save-indicator.error');
        assert.equal(await second.isVisible('#save-indicator.saved'), false);
        assert.equal((await read()).items[0][key], 'first', name);
        await second.click('#save-indicator + button');
        await second.waitForSelector('#save-indicator.saved');
        assert.equal((await read()).items[0][key], 'second', name);
        await member.reload();
        await open(member);
        assert.equal(await member.inputValue(field), 'second', name);
        if (name === 'watchlist') {
            await second.goto('/dashboard#edit');
            await second.click('#logout');
            await second.waitForSelector('#auth');
            await member.fill(field, 'after login');
            await member.click(submit);
            await member.waitForSelector('#save-indicator.error');
            await signIn(second, username, password);
            await member.click('#save-indicator + button');
            await member.waitForSelector('#save-indicator.saved');
            assert.equal((await read()).items[0][key], 'after login');
        }
        const profile = (await (await member.request.get('/api/members/me')).json()).member;
        for (const published of [false, true, false]) {
            const response = await member.request.put('/api/members/me', {
                headers: { Origin: new URL(member.url()).origin },
                data: { display_name: profile.display_name, public: published, public_sections: [name] }
            });
            assert.equal(response.status(), 200);
            for (const visitor of visitors) {
                const page = await visitor.goto(path);
                assert.equal(page.status(), published ? 200 : 404);
                if (published) {
                    await visitor.waitForSelector('[data-id="editor-test"]');
                    assert.equal(await visitor.isVisible('#add-btn'), false);
                    await visitor.reload();
                    await visitor.waitForSelector('[data-id="editor-test"]');
                }
                assert.equal((await visitor.request.get(api)).status(), published ? 200 : 404);
            }
        }
        const remove = { watchlist: '#review-remove-btn', gamelist: '#delete-game-btn', wishlist: '#delete-wish-btn', setup: '#delete-item-btn' };
        if (name === 'watchlist') await open(member);
        const deleted = member.waitForResponse(r => r.url().endsWith(api) && r.request().method() === 'PUT');
        member.once('dialog', dialog => dialog.accept());
        await member.click(remove[name]);
        assert.equal((await deleted).status(), 200);
        await member.waitForSelector('#save-indicator.saved');
        await member.reload();
        await member.waitForSelector('body.is-admin');
        assert.equal((await read()).items.length, 0);
        assert.equal(await member.locator(row).count(), 0);
        console.log('Concurrent edit, visibility and delete passed', name);
    }
    await second.close();
}

async function run() {
    const base = new URL(process.env.KF_BASE).origin;
    assert.equal(new URL(base).hostname, '127.0.0.1');
    const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH });
    const errors = [];
    async function page(width) {
        const context = await browser.newContext({ baseURL: base, viewport: { width, height: 900 } });
        const tab = await context.newPage();
        tab.setDefaultTimeout(6500);
        tab.on('pageerror', error => errors.push(error.message));
        return tab;
    }
    try {
        const owner = await page(1440);
        const login = await owner.request.post('/api/admin', {
            headers: { Origin: base }, data: { login: 'krafen', password: process.env.KF_PASSWORD }
        });
        assert.equal(login.status(), 200);
        await owner.goto('/dashboard#invites');
        const guest = await page(375);
        const users = [];
        for (const width of [375, 1440]) {
            const member = await page(width);
            const username = 'alpha_' + randomBytes(5).toString('hex');
            const prior = await owner.textContent('#code');
            await owner.click('#issue');
            await owner.waitForFunction(old => document.querySelector('#code').textContent !== old, prior);
            await member.goto('/dashboard#register');
            await member.fill('[name=code]', await owner.textContent('#code'));
            await member.fill('#auth [name=username]', username);
            const password = randomBytes(18).toString('hex');
            await member.fill('#auth [name=password]', password);
            await member.press('#auth [name=password]', 'Enter');
            await member.waitForSelector('#dashboard-overview-cards');
            assert.equal((await guest.request.get('/' + username)).status(), 404);
            assert.equal(await member.isVisible('#copy-url'), false);
            assert.equal(await member.getAttribute('#profile-url', 'href'), '/' + username);
            assert.equal(await member.getAttribute('#dash-open', 'href'), '/' + username);
            assert.equal(await member.textContent('#dash-username'), username);
            assert.equal(await member.locator('#dash-banner').isVisible(), false);
            users.push({ member, username, password });
        }

        const [{ member, username }, other] = users;
        await verifyStudio(member, username);
        await member.goto('/dashboard#appearance');
        for (const width of [320, 768, 1440]) {
            await member.setViewportSize({ width, height: 900 });
            if (width <= 768) {
                await member.click('#dash-menu');
                assert.equal(await member.getAttribute('#dash-menu', 'aria-expanded'), 'true');
                await member.keyboard.press('Escape');
                assert.equal(await member.getAttribute('#dash-menu', 'aria-expanded'), 'false');
                await member.click('#dash-menu');
            }
            for (const target of ['edit', 'builder', 'appearance', 'community', 'account-connections', 'account-security', 'dashboard-overview-panel']) {
                await member.click('.dashboard-nav-link[data-dashboard-target=' + target + ']');
                await member.waitForSelector('#heading .grad');
                assert.equal(await member.getAttribute('#dash-menu', 'aria-expanded'), 'false');
                assert.equal(await member.getAttribute('.dashboard-nav-link.active', 'data-dashboard-target'), target);
                assert.ok(await member.evaluate(() => document.documentElement.scrollWidth <= innerWidth), target + ' overflow at ' + width);
            }
        }
        await member.goto('/dashboard#appearance');
        const png = await member.evaluate(() => {
            const canvas = document.createElement('canvas');
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = '#105599';
            ctx.fillRect(0, 0, 180, 150);
            return canvas.toDataURL().split(',')[1];
        });
        for (const key of ['avatar', 'banner', 'background']) {
            await member.setInputFiles('#file-' + key, {
                name: key + '.png', mimeType: 'image/png', buffer: Buffer.from(png, 'base64')
            });
            await member.locator('#image-fields .crop:visible').nth(['avatar', 'banner', 'background'].indexOf(key)).waitFor();
        }
        await member.locator('.crop input').first().press('ArrowRight');
        for (const width of [320, 375, 1440]) {
            await member.setViewportSize({ width, height: 900 });
            assert.equal(await member.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, 'overflow ' + width);
        }
        await member.setViewportSize({ width: 375, height: 900 });
        await member.selectOption('[data-style=shape]', 'rounded');
        await member.selectOption('[data-style=font]', 'mono');
        await member.click('[aria-label="Цвет #79e0cb"]');
        await member.click('#appearance [type=submit]');
        await member.getByText('Оформление сохранено.', { exact: true }).waitFor();
        await member.click('.dashboard-nav-link[href="#dashboard-overview-panel"]');
        await member.waitForSelector('#dash-banner');
        await member.waitForSelector('.dash-cover .dash-avatar img');
        await member.click('.dashboard-nav-link[href="#appearance"]');
        await member.reload();
        await member.waitForSelector('#sample-avatar');
        assert.equal(await member.inputValue('#accent'), '#79e0cb');
        assert.equal((await guest.request.get('/' + username)).status(), 404);
        await member.goto('/dashboard#edit');
        await member.fill('[name=display_name]', 'Первый участник');
        await member.fill('[name=bio]', 'Тестовое описание');
        await member.check('#public-profile');
        await member.click('#toggle-draft');
        await member.click('#hide-sections');
        assert.equal(await member.textContent('#draft-sections'), 'Гости не увидят коллекции');
        await member.check('[name=section_watchlist]');
        assert.equal(await member.textContent('#draft-sections'), 'Watchlist');
        assert.equal((await guest.request.get('/' + username)).status(), 404);
        async function save() {
            const response = member.waitForResponse(r => r.url().endsWith('/api/members/me') && r.request().method() === 'PUT');
            await member.click('#edit button[type=submit]');
            assert.equal((await response).status(), 200);
        }
        await member.click('[data-dashboard-target=builder]');
        await member.locator('#block-list').scrollIntoViewIfNeeded();
        const grip = await member.locator('[data-block=bio] .grip').boundingBox();
        const first = await member.locator('[data-block=collections]').boundingBox();
        await member.mouse.move(grip.x + 8, grip.y + 10);
        await member.mouse.down();
        await member.mouse.move(grip.x + 8, first.y + 10, { steps: 8 });
        await member.mouse.up();
        assert.equal(await member.locator('#block-list li').first().getAttribute('data-block'), 'bio');
        await member.click('#reset-order');
        await member.locator('[aria-label="Описание выше"]').press('Enter');
        for (const key of ['status', 'quote', 'tags', 'clock', 'countdown']) {
            await member.click('#add-' + key);
            assert.equal(await member.isChecked('#show-' + key), false);
            if (key !== 'quote') await member.check('#show-' + key);
        }
        await member.fill('[data-editor=status] input', 'В кино');
        await member.fill('[data-editor=quote] input', 'Скрытый текст');
        await member.fill('[data-editor=tags] input', 'Кино, #Музыка');
        await member.locator('[data-editor=countdown] input').first().fill('Премьера');
        await member.fill('[data-editor=countdown] input[type=date]', '2032-03-12');
        await member.uncheck('#show-links');
        await member.uncheck('#show-collections');
        await save();
        assert.equal((await guest.request.get('/' + username + '/watchlist')).status(), 404);
        await member.check('#show-collections');
        await save();
        await member.reload();
        await member.waitForSelector('#block-list');
        assert.equal(await member.isChecked('#show-links'), false);
        assert.equal(await member.locator('#block-list li').first().getAttribute('data-block'), 'bio');
        assert.ok(await member.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
        await member.waitForSelector('#edit');
        assert.equal(await member.inputValue('[name=display_name]'), 'Первый участник');
        assert.equal(await member.locator('#collections a:not([hidden])').count(), 4);
        assert.equal(await member.getAttribute('#copy-url', 'hidden'), null);
        assert.equal(await member.textContent('#profile-percent'), '67%');
        assert.equal(await member.textContent('#dash-name'), 'Первый участник');
        assert.equal(await member.textContent('#dashboard-sections-count'), '1 из 4');
        await member.check('#show-links');
        await member.click('#add-social-link');
        await member.fill('.social-link-row input[type=url]', 'https://example.org/music');
        await member.fill('[data-label]', 'Моя музыка');
        await member.selectOption('[data-mode]', 'card');
        assert.match(await member.textContent('.link-preview'), /Моя музыка.*example.org/);
        for (const [service, path] of [['Telegram','t.me/testuser'], ['Telegram','t.me/channel'],
            ['Discord','discord.com/users/test'], ['YouTube','youtube.com/@test'],
            ['Instagram','instagram.com/test'], ['TikTok','tiktok.com/@test'], ['X','x.com/test'], ['Steam','steamcommunity.com/id/test']]) {
            await member.click('#add-social-link');
            const row = member.locator('.social-link-row').last();
            await row.locator('[aria-label="Сервис"]').selectOption(service);
            await row.locator('input[type=url]').fill('https://' + path);
            if (path === 't.me/channel') await row.locator('[data-label]').fill('Канал');
        }
        await member.setViewportSize({ width: 320, height: 900 });
        assert.ok(await member.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'editor overflow');
        await save();
        await member.click('#guest-view');
        await member.waitForSelector('#collections a[data-section=watchlist]');
        assert.equal(await member.locator('#collections a:visible').count(), 1);
        assert.equal(await member.textContent('.hero-inner #bio'), 'Тестовое описание');
        assert.equal(await member.textContent('.hero-name'), 'Первый участник');
        assert.equal(await member.locator('#library .social-card').count(), 1);
        assert.equal(await member.locator('#member-links a[href*="/setup"]').count(), 0);
        await member.click('#menu-toggle');
        await member.waitForSelector('#mobile-nav.open');
        await member.click('.mobile-nav-close');
        await member.click('.hero-actions [href="#library"]');
        assert.equal(await member.locator('[data-widget]').count(), 4);
        assert.equal(await member.locator('.tag-list span').count(), 2);
        assert.equal(await member.locator('[data-widget=quote]').count(), 0);
        assert.match(await member.textContent('#socials .social-card'), /Моя музыка.*example.org/);
        const contacts = member.locator('#socials .social-card');
        assert.equal(await contacts.count(), 9);
        assert.equal(await member.locator('#socials svg.ico').count(), 8);
        assert.match(await contacts.nth(2).textContent(), /Канал.*@channel/);
        const home = await member.context().newPage();
        await home.goto('/', { waitUntil: 'domcontentloaded' });
        await home.waitForSelector('#socials .social-card', { state:'attached', timeout:8000 });
        const reference = await member.context().newPage();
        const track = { name:'Трек'.repeat(30), artist:'Исполнитель', is_playing:true };
        await reference.route('**/api/members/profile/' + username + '*', async route => {
            const response = await route.fetch();
            const json = await response.json();
            Object.assign(json.member, { display_name:'krafen', appearance:{}, spotify_public:true, statsfm_public:true,
                block_order:['status','bio','spotify','clock','countdown','statsfm','collections','links'] });
            await route.fulfill({ response, json });
        });
        await reference.route('**/api/members/*/spotify*', route => route.fulfill({ json:{ connected:true, track, recent:[track] } }));
        await reference.route('**/api/members/*/statsfm*', route => route.fulfill({ json:{ connected:true, profile:{ display_name:'Test' }, top_tracks:[track] } }));
        await reference.goto(member.url());
        await reference.waitForSelector('#spotify-widget .track-title');
        await reference.waitForSelector('#statsfm-widget .music-history-row');
        await reference.click('.music-history-toggle');
        await reference.waitForSelector('#spotify-recent .music-history-row');
        await reference.click('.music-history-toggle');
        assert.equal(await reference.isVisible('#spotify-recent'), false);
        const measure = page => page.evaluate(async () => {
            await document.fonts.ready;
            const metrics = {};
            for (const selector of ['#socials', '#socials h2', '#socials .sub', '#socials .social-card', '#socials .name', '#socials .ico']) {
                const style = getComputedStyle(document.querySelector(selector));
                metrics[selector] = [style.fontFamily, style.fontSize, style.padding, style.width, style.borderRadius, style.minHeight];
            }
            return metrics;
        });
        const layout = page => page.evaluate(async () => {
            await document.fonts.ready;
            const status = document.querySelector('.hero-status');
            status.replaceChildren(status.querySelector('.dot'), 'В кино');
            const metrics = {};
            for (const selector of ['.hero','.hero-name','.hero-tagline','.hero-status','.hero-actions','.music-card','.music-body','.music-head','.music-art','.time-value','.time-date','.mini-grid','.social-grid','.social-grid .social-card','.dock','.rail','footer.site']) {
                const s = getComputedStyle(document.querySelector(selector));
                metrics[selector] = [s.fontFamily,s.fontSize,s.lineHeight,s.padding,s.gap,s.borderRadius,s.minHeight,s.width];
            }
            return metrics;
        });
        for (const [width, columns] of [[1440,4], [1024,4], [981,4], [768,2], [390,1], [375,1], [320,1]]) {
            await reference.setViewportSize({ width, height: 900 });
            await member.setViewportSize({ width, height: 900 });
            await home.setViewportSize({ width, height: 900 });
            assert.deepEqual(await measure(member), await measure(home), 'homepage styles at ' + width);
            assert.deepEqual(await layout(reference), await layout(home), 'profile layout at ' + width);
            assert.ok(await reference.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'profile width ' + width);
            const grid = await member.locator('#profile-social-links').evaluate(el => ({
                columns: getComputedStyle(el).gridTemplateColumns.split(' ').length,
                gap: getComputedStyle(el).gap,
                overflow: document.documentElement.scrollWidth > innerWidth
            }));
            assert.deepEqual(grid, { columns, gap:'18px', overflow:false }, 'social grid at ' + width);
        }
        await reference.close();
        await home.close();
        assert.equal(await member.getAttribute('body', 'data-shape'), 'rounded');
        assert.equal(await member.getAttribute('body', 'data-font'), 'mono');
        assert.ok(await member.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'profile overflow');
        await member.waitForSelector('#profile-avatar');
        await member.waitForSelector('#profile-banner');
        assert.equal(await member.evaluate(() => getComputedStyle(document.body).backgroundImage.includes('data:image/jpeg')), true);
        await member.click('#collections a[data-section=watchlist]');
        await member.waitForSelector('#stats-row .watching');
        assert.equal(await member.isVisible('#add-btn'), false);
        assert.equal(await member.locator('.links a[href*="/setup"]').count(), 0);
        await member.goto('/dashboard#edit');
        for (const visitor of [other.member, guest]) {
            await visitor.goto('/' + username);
            await visitor.waitForSelector('#collections a[data-section=watchlist]');
            assert.equal(await visitor.locator('#collections a:visible').count(), 1);
            await visitor.click('#collections a[data-section=watchlist]');
            await visitor.waitForSelector('#stats-row .watching');
            assert.equal(await visitor.isVisible('#add-btn'), false);
            assert.equal((await visitor.request.get('/' + username + '/setup')).status(), 404);
        }
        await other.member.goto('/' + username);
        await other.member.click('#profile-actions [data-action=request]');
        await other.member.waitForSelector('#profile-actions [data-action=cancel]');
        await member.click('[data-dashboard-target=community]');
        await member.click('#contacts [data-action=accept]');
        await member.waitForSelector('#contacts [data-action=remove]');
        assert.equal(await member.locator('#visits-chart span').count(), 30);
        assert.ok(Number(await member.locator('#view-totals strong').first().textContent()) > 0);
        await member.check('#badge-options [value=friend]');
        await member.click('#badge-form button');
        await member.getByText('Значки сохранены.', { exact: true }).waitFor();
        await guest.goto('/' + username);
        await guest.waitForSelector('#public-awards span');
        assert.ok(await member.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'community overflow');
        await member.click('.dashboard-nav-link[data-dashboard-target=edit]');
        await member.check('[name=friends_only]');
        await save();
        assert.equal((await guest.request.get('/' + username)).status(), 404);
        assert.equal((await other.member.request.get('/' + username)).status(), 200);
        await member.uncheck('#public-profile');
        await save();
        assert.equal((await guest.request.get('/' + username + '/watchlist')).status(), 404);
        await member.click('[data-dashboard-target=appearance]');
        await member.locator('#image-fields button').first().click();
        await member.click('#undo-style');
        assert.equal(await member.isVisible('#sample-avatar'), true);
        await member.locator('#image-fields button').first().click();
        await member.click('#appearance [type=submit]');
        await member.getByText('Оформление сохранено.', { exact: true }).waitFor();
        const style = (await (await member.request.get('/api/members/me')).json()).member.appearance;
        assert.ok(!style.avatar && style.banner && style.background && style.accent === '#79e0cb');
        await member.click('.dashboard-nav-link[data-dashboard-target=edit]');
        await member.click('#logout');
        await member.waitForSelector('#auth');
        // Back returns to the preview of the now-private Watchlist.
        const back = await member.goBack();
        assert.equal(back.status(), 404);
        assert.equal(await member.isVisible('#add-btn'), false);
        await member.goto('/dashboard#edit');
        await member.waitForSelector('#auth');
        assert.equal(await member.isVisible('#edit'), false);
        await signIn(member, username, users[0].password);
        await verifyConcurrentEdits(other, errors, [member, guest]);
        assert.deepEqual(errors, []);
        console.log('Passed invitations, registration, profile editing, visibility, logout and back navigation');
    } finally {
        await browser.close();
    }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
