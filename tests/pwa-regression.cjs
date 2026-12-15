const { chromium } = require(process.env.PW_MODULE || 'playwright');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const { once } = require('node:events');

(async () => {
    const browser = await chromium.launch({executablePath:process.env.CHROME_PATH});
    const server = http.createServer((req,res) => {
        if (req.url === '/sw.js') {
            res.setHeader('Content-Type','application/javascript');
            return res.end(fs.readFileSync('sw.js'));
        }
        res.setHeader('Content-Type','text/html');
        res.end('version 19 ' + req.url);
    });
    try {
        server.listen(0,'127.0.0.1');
        await once(server,'listening');
        const page = await browser.newPage();
        page.setDefaultTimeout(5000);
        await page.goto('http://127.0.0.1:' + server.address().port);
        await page.evaluate(async () => {
            await caches.open('other');
            const old = await caches.open('krafen-v18');
            await old.put('/app.js?v=18', new Response('old'));
            await navigator.serviceWorker.register('/sw.js');
        });
        await page.waitForFunction(() => !!navigator.serviceWorker.controller);
        assert.deepEqual(await page.evaluate(() => caches.keys()), ['other','krafen-v19']);
        assert.equal(await page.evaluate(async () => !!await caches.match('/setup.js?v=19')), false);
        await page.goto(new URL('/wrapped?year=all', page.url()).href);
        await page.waitForFunction(async () => !!await caches.match('/wrapped'));
        for (const path of ['/dashboard', '/alpha_friend', '/alpha_friend/watchlist']) {
            await page.goto(new URL(path, page.url()).href);
            assert.equal(await page.evaluate(async url => !!await caches.match(url), path), false);
        }
        assert.equal(await page.evaluate(async () => !!await caches.match('/app.js?v=18')), false);
        await page.context().setOffline(true);
        await page.goto(new URL('/wrapped?profile=danonsha&year=2025', page.url()).href);
        assert.match(await page.textContent('body'), /version 19 .*wrapped/);
        await page.reload();
        assert.equal(await page.evaluate(async () => (await fetch('/app.js?v=19')).text()), 'version 19 /app.js?v=19');
        assert.equal(await page.evaluate(async () => {
            await (await caches.open('krafen-v19')).delete('/favicon.png');
            return (await fetch('/favicon.png')).status;
        }),503);
        for (const path of ['/api/watchlist','/vods/movie']) {
            assert.equal(await page.evaluate(url => fetch(url).then(() => false, () => true), path), true);
        }
        console.log('Passed cache cleanup, offline reload, missing icon, API and VOD bypass');
    } finally { server.close(); await browser.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
