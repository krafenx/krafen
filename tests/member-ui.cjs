// Runs only against a disposable local server with its own DATA_DIR.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { randomBytes } = require('node:crypto');

async function run() {
    const base = new URL(process.env.KF_BASE).origin;
    assert.equal(new URL(base).hostname, '127.0.0.1');
    const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH });
    const errors = [];
    async function page(width) {
        const tab = await browser.newPage({ baseURL: base, viewport: { width, height: 900 } });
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
            await member.fill('#auth [name=password]', randomBytes(18).toString('hex'));
            await member.press('#auth [name=password]', 'Enter');
            await member.waitForSelector('#dashboard-overview-cards');
            assert.equal((await guest.request.get('/' + username)).status(), 404);
            assert.equal(await member.isVisible('#copy-url'), false);
            assert.equal(await member.getAttribute('#profile-url', 'href'), '/' + username);
            users.push({ member, username });
        }

        const [{ member, username }, other] = users;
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
        await member.check('#show-links');
        await member.click('#add-social-link');
        await member.fill('.social-link-row input[type=url]', 'https://example.org/music');
        await member.fill('[data-label]', 'Моя музыка');
        await member.selectOption('[data-mode]', 'card');
        assert.match(await member.textContent('.link-preview'), /Моя музыка.*example.org/);
        await member.setViewportSize({ width: 320, height: 900 });
        assert.ok(await member.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'editor overflow');
        await save();
        await member.click('#guest-view');
        await member.waitForSelector('#collections a[data-section=watchlist]');
        assert.equal(await member.locator('#collections a:visible').count(), 1);
        assert.equal(await member.locator('#profile-blocks > :visible').first().getAttribute('id'), 'bio');
        assert.equal(await member.locator('[data-widget]').count(), 4);
        assert.equal(await member.locator('.tag-list span').count(), 2);
        assert.equal(await member.locator('[data-widget=quote]').count(), 0);
        assert.match(await member.textContent('.link-card'), /Моя музыка.*example.org/);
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
        assert.deepEqual(errors, []);
        console.log('Passed invitations, registration, profile editing, visibility, logout and back navigation');
    } finally {
        await browser.close();
    }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
