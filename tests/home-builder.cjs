const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const {randomBytes} = require('node:crypto');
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
        for (const width of [375]) {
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
            users.push({ member, username, password });
        }

        const [{ member, username }] = users;
        await member.goto('/dashboard#builder');
        await member.click('#apply-home');
        await member.check('#public-profile');
        await member.fill('[name=bio]', 'Home profile');
        await member.click('#add-social-link');
        await member.fill('.social-link-row input[type=url]', 'https://t.me/testuser');
        await member.check('#spotify-public');
        const values = {twitch:'test_stream', discord:'code123', birthday:'01-13', friend:'danonsha',
            wrapped:'https://example.org/year', TON:'example.ton', label0:'Support', url0:'https://example.org/gift'};
        for (const [k,v] of Object.entries(values)) await member.fill('#home-'+k, v);
        async function save(){
            const result = member.waitForResponse(r => r.url().endsWith('/api/members/me') && r.request().method()==='PUT');
            await member.click('#edit button[type=submit]');
            assert.equal((await result).status(),200);
        }
        const summary = member.locator('#publication-summary');
        assert.match(await summary.textContent(), /Все посетители.*Watchlist.*Spotify.*реквизиты/);
        await member.uncheck('#public-profile');
        assert.match(await summary.textContent(), /только тебе/);
        await member.check('#public-profile');
        await save();
        await member.reload();
        await member.waitForSelector('#home-twitch');
        for (const [k,v] of Object.entries(values)) assert.equal(await member.inputValue('#home-'+k),v);
        await guest.route('**/api/twitch?*',r=>r.fulfill({json:{live:true,displayName:'Test',stream:{title:'Demo'}}}));
        await guest.route('**/api/discord?*',r=>r.fulfill({json:{name:'Server',onlineCount:2,memberCount:7}}));
        await guest.route('**/api/members/*/spotify', r=>r.fulfill({json:{connected:true, track:{name:'Track',artist:'Artist'}}}));
        await guest.goto('/'+username);
        await guest.waitForSelector('#spotify-widget .track-title',{state:'attached'});
        assert.equal(await guest.locator('#socials .social-card').count(),1);
        await guest.waitForSelector('.home-channels .channel-name');
        await guest.waitForSelector('.discord-name');
        assert.equal(await guest.locator('.section').count(),5);
        assert.equal(await guest.locator('#collections .social-card').count(),6);
        assert.equal(await guest.textContent('#support .crypto-addr'),'example.ton');
        assert.equal(await guest.getAttribute('.donate-pills a','href'),values.url0);
        assert.ok(await guest.isVisible('.hero-status.live'));
        assert.ok(await guest.isVisible('.mini-grid .mono'));
        for (const width of [320,390,768,1440]) {
            await guest.setViewportSize({width,height:900});
            assert.ok(await guest.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'overflow '+width);
        }
        await member.uncheck('#home-enabled');
        await save();
        const data = await (await guest.request.get('/api/members/profile/'+username)).json();
        assert.equal(data.member.home,undefined);
        await guest.reload();
        await guest.waitForSelector('#library');
        assert.equal(await guest.locator('#support,.home-channels,[data-extra]').count(),0);
        assert.deepEqual(errors,[]);
        console.log('Passed home preset, save, reload, guest view and hidden settings');
    } finally { await browser.close(); }
}
run().catch(e=>{console.error(e);process.exitCode=1;});
