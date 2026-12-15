const {chromium}=require('playwright');
// Run against a disposable local KF_BASE with CHROME_PATH set.
// Compare rendered pixels of the shared sections, with fixed content and time.
const assert=require('node:assert/strict');
const base=process.env.KF_BASE;
if(new URL(base).hostname!=='127.0.0.1') throw Error('local fixture only');
(async()=>{
    const browser=await chromium.launch({args:["--disable-gpu"],executablePath:process.env.CHROME_PATH});
    try {
        for(const w of [320,375,390,430,620,621,768,980,981,1024,1368,1440,1920]){
            const ctx=await browser.newContext({viewport:{width:w,height:w<800?844:900},isMobile:w<800,hasTouch:w<800,reducedMotion:'reduce',serviceWorkers:'block'});
            const home=await ctx.newPage(),profile=await ctx.newPage();
            for(const p of [home,profile]){
                p.setDefaultTimeout(5000);
                await p.clock.setFixedTime(new Date('2026-06-01T09:34:56Z'));
                p.on('pageerror',e=>console.error(e.message));
                await p.route('**/*',r=>new URL(r.request().url()).origin===base?r.continue():r.abort());
            }
            await home.route('**/api/**',r=>r.fulfill({json:{}}));
            await home.goto(base+'/'); await home.waitForLoadState('networkidle');
            await home.waitForSelector('#socials .social-card',{state:'attached'});
            const member=await home.evaluate(()=>({
                username:'krafen',partner:'danonsha',display_name:'krafen',bio:document.querySelector('.hero-tagline').innerText,
                badges:[],visible_sections:['watchlist','gamelist','setup','wishlist'],appearance:{},
                block_order:['status','bio','spotify','clock','countdown','collections','links'],
                widgets:{status:'offline',clock:180,countdown:{title:'День рождения',date:'2030-01-13'}},
                spotify_public:true,social_links:[...document.querySelectorAll('#socials a')].map(a=>({service:'Website',url:a.href,label:a.querySelector('.name').textContent}))
            }));
            await profile.route(base+'/sample',async r=>r.fulfill({response:await r.fetch({url:base+'/dashboard'})}));
            await profile.route('**/api/members/profile/sample',r=>r.fulfill({json:{member}}));
            await profile.route('**/api/members/*/spotify',r=>r.fulfill({json:{connected:true,track:{name:'Track',artist:'Artist'}}}));
            await profile.route('**/api/members/profile/*/view',r=>r.fulfill({json:{}}));
            await profile.goto(base+'/sample');
            await profile.waitForSelector('.track-title');
            const shots=[], menus=[];
            for(const [i,p] of [home,profile].entries()){
                await p.evaluate(async i=>{
                    const q=s=>document.querySelector(s);
                    const remove=s=>document.querySelectorAll(s).forEach(n=>n.remove());
                    // Only compare blocks supported by both profiles. Freeze content, not geometry.
                    remove('#rain,.grain,#support,#live .grid-2-eq,#collections-grid a:nth-child(n+5),.rail a[href="#support"],footer details');

                    q('.hero-status').replaceChildren(q('.hero-status .dot'),'offline');
                    q('.hero-status').classList.remove('live');
                    if(!i){

                        q('.music-eyebrow').textContent='Spotify';
                        q('.music-art').textContent='♪';
                        q('.track-title').textContent='Track';q('.track-artist').textContent='Artist';
                        q('.status-badge').replaceChildren(q('.status-badge .dot'),'недавно играло');
                        q('#live .pad-card .music-eyebrow').textContent='UTC+3:00';
                        q('#live .sub').textContent='Spotify · Локальное время';
                        [...q('#collections-grid').children].forEach((a,j)=>a.querySelector('.num').textContent='0'+(j+1));
                    }
                    q('.time-date').textContent='понедельник, 1 июня';
                    q('.mini-grid strong').textContent='13 января';
                    q('.mini-grid strong.mono').textContent='123 дн.';
                    q('.time-value').textContent='12:34:56';
                    for(const el of document.querySelectorAll('.mini-grid,.time-date,.time-value'))el.replaceWith(el.cloneNode(true));
                    const style=document.createElement('style');style.nonce=q('style').nonce;
                    style.textContent='*,*::before,*::after{animation:none!important;transition:none!important}.reveal{opacity:1!important;transform:none!important}';
                    document.head.append(style);
                    document.body.offsetHeight; await document.fonts.ready;
                    await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
                },i);
                shots.push(await p.screenshot({fullPage:true}));
                if (w <= 980) {
                    await p.click('#menu-toggle');
                    await p.waitForSelector('#mobile-nav.open');
                    menus.push(await p.screenshot());
                }
            }
            const compare = buffers => home.evaluate(async images=>{
                const canvas=document.createElement('canvas');
                const ctx=canvas.getContext('2d',{willReadFrequently:true});
                const pixels=[];
                for(const src of images){
                    const img=new Image();
                    img.src='data:image/png;base64,'+src;
                    await img.decode();
                    canvas.width=img.width;
                    canvas.height=img.height;
                    ctx.drawImage(img,0,0);
                    pixels.push(new Uint32Array(ctx.getImageData(0,0,img.width,img.height).data.buffer));
                }
                const [a,b]=pixels;
                let changed=Math.abs(a.length-b.length);
                let maxDelta = 0;
                for (let i=0; i<Math.min(a.length,b.length); i++) {
                    if (a[i] === b[i]) continue;
                    changed++;
                    for (const shift of [0,8,16,24]) {
                        maxDelta = Math.max(maxDelta, Math.abs(((a[i] >>> shift) & 255) - ((b[i] >>> shift) & 255)));
                    }
                }
                return { changed, maxDelta };
            },buffers.map(s=>s.toString('base64')));
            const diff = await compare(shots);
            if (menus.length) assert.equal((await compare(menus)).changed, 0, 'mobile menu at ' + w);
            console.log(w, diff.changed, 'different pixels, maximum channel delta', diff.maxDelta);
            // Keep reporting raw differences, including single-level gradient rounding.
            assert.ok(diff.changed <= 3 && diff.maxDelta <= 1, 'profile at ' + w);
            await ctx.close();
        }
    }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
