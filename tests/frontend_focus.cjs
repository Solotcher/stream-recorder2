// Playwright와 Edge가 있는 환경에서 node tests/frontend_focus.cjs 로 실행.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');

(async () => {
    const browser = await chromium.launch(process.env.SR2_CHROMIUM === '1' ? {} : { channel: 'msedge' });
    try {
        const page = await browser.newPage();
        await page.route('**/*', route => {
            const url = new URL(route.request().url());
            if (url.host !== 'mock.invalid') return route.abort();
            if (url.pathname === '/') return route.fulfill({
                contentType: 'text/html',
                body: '<table><tbody id="channelTbody"></tbody><tbody id="channelTbodyScheduled"></tbody></table>'
            });
            if (!/^\/\w+\.js$/.test(url.pathname)) return route.abort();
            return route.fulfill({ path: path.join(__dirname, '../frontend', url.pathname.slice(1)) });
        });
        await page.goto('http://mock.invalid/');
        const states = await page.evaluate(async () => {
            const { fetchChannels } = await import('/api.js');
            const channel = { id: 'demo', name: '테스트', platform: 'youtube', is_recording: false };
            window.fetch = async () => ({ ok: true, json: async () => ({ data: [channel] }) });
            await fetchChannels();
            const results = [];
            for (const body of document.querySelectorAll('tbody')) {
                body.querySelector('button').focus();
                for (const running of [true, false]) {
                    channel.is_recording = running;
                    await fetchChannels();
                    const button = body.querySelector('button');
                    results.push([button.dataset.action, button.textContent.trim(), document.activeElement === button]);
                }
                const select = body.querySelector('select');
                select.focus();
                channel.resolution = channel.resolution === '720p' ? 'best' : '720p';
                await fetchChannels();
                results.push(document.activeElement === select);
            }
            return results;
        });
        const expected = [['stop-channel', '중지', true], ['start-channel', '녹화', true], true];
        assert.deepEqual(states, [...expected, ...expected]);
        const restored = await page.evaluate(async () => {
            const { fetchChannels, updateChannelResolution } = await import('/api.js');
            const channel = { id:'demo', name:'테스트', platform:'youtube', resolution:'720p' };
            const results = [];
            for (const failure of ['http', 'network', 'success', 'http']) {
                window.fetch = async (_, options) => {
                    if (options.method !== 'PATCH') return {ok:true, json:async () => ({data:[channel]})};
                    if (failure === 'network') throw Error('offline');
                    if (failure === 'success') {
                        channel.resolution = JSON.parse(options.body).resolution;
                        return {ok:true};
                    }
                    return {ok:false, status:503};
                };
                document.activeElement.blur();
                await fetchChannels();
                const select = document.querySelector('#channelTbody select');
                select.focus();
                select.value = channel.resolution === '480p' ? '720p' : '480p';
                await updateChannelResolution(select.dataset.id, select.value);
                results.push([select.value, document.activeElement === select]);
                select.blur();
                await fetchChannels();
                results.push([...document.querySelectorAll('select')].map(el => el.value));
            }
            return results;
        });
        const expectedValues = value => [[value, true], [value, value]];
        assert.deepEqual(restored, ['720p', '720p', '480p', '480p'].flatMap(expectedValues));
        await page.addStyleTag({path:path.join(__dirname,'../frontend/style.css')});
        await page.evaluate(() => {
            document.body.innerHTML = `<main class="main-content"><section class="panel"><div class="table-container">
                <table><thead><tr>${['플랫폼','채널명','방송제목','카테고리','상태 · 경과 시간 · 용량','작업'].map(h=>`<th>${h}</th>`).join('')}</tr></thead>
                <tbody id="activeJobsTbody"></tbody></table></div></section></main>`;
        });
        for (const [width,zoom] of [[390,1],[1280,1],[1440,1],[1920,1],[1440,1.25],[1440,1.5]]) {
            await page.setViewportSize({width,height:900});
            await page.evaluate(z => {document.body.style.zoom=z;},zoom);
            for (const theme of ['light','dark']) {
                const sizes = await page.evaluate(async theme => {
                    document.documentElement.dataset.theme=theme;
                    const {fetchActiveJobs}=await import('/api.js');
                    const ch={id:'demo',platform:'kick',name:'quin69',title:'긴 제목 '.repeat(60),
                        category:'test',size_bytes:12345678,reconnects:0,recording_id:'r'};
                    window.fetch=async()=>({ok:true,json:async()=>({data:[ch]})});
                    const sizes=[];
                    for(const rate of [0,987654,1234567890]){
                        ch.bytes_per_second=rate;
                        await fetchActiveJobs();
                        const row=document.querySelector('#activeJobsTbody tr');
                        const button=row.querySelector('button');
                        sizes.push([button.offsetTop,row.offsetHeight,...Array.from(row.cells,c=>c.offsetWidth)]);
                    }
                    return {sizes,overflow:document.querySelector('.table-container').scrollWidth >
                        document.querySelector('.table-container').clientWidth,
                        layout:getComputedStyle(document.querySelector('table')).tableLayout};
                },theme);
                assert.equal(sizes.overflow,false);
                if(width/zoom>=1280) assert.equal(sizes.layout,'fixed');
                assert.deepEqual(sizes.sizes[0],sizes.sizes[1]);
                assert.deepEqual(sizes.sizes[0],sizes.sizes[2]);
            }
        }
        const elapsed=await page.evaluate(async()=>{
            const {stopChannel}=await import('/api.js');
            let finish;
            const wait=new Promise(resolve=>{finish=resolve;});
            window.fetch=async()=>{await wait;return {ok:true,json:async()=>({status:'stop_requested',data:[]})};};
            const btn=document.querySelector('#activeJobsTbody button');
            const start=performance.now();
            const request=stopChannel(btn.dataset.id,btn.dataset.run);
            const locked=btn.disabled && btn.textContent.includes('종료 중');
            const elapsed=performance.now()-start;
            finish();
            await request;
            return locked ? elapsed : -1;
        });
        assert.ok(elapsed>=0 && elapsed<=100);
        const outcome = await page.evaluate(async () => {
            const {fetchActiveJobs} = await import('/api.js');
            const list=document.createElement('ul');
            list.id='recentRecordings';
            document.body.append(list);
            const row={name:'sample',state:'partial',ended_at:1,recording_id:'a'.repeat(32),
                end_reason:'end_unknown',copy_done:1,copy_total:2,copy_state:'review',retryable:true};
            const calls=[];
            window.fetch=async url=>{
                if(url.includes('/retry')) calls.push(url);
                return {ok:true,json:async()=>({data:[],recent:[row]})};
            };
            await fetchActiveJobs();
            list.querySelector('button').focus();
            row.ended_at=2;
            await fetchActiveJobs();
            const button=list.querySelector('button');
            const focused=document.activeElement===button;
            button.click();
            button.click();
            const label=list.textContent;
            row.recording_id='b'.repeat(32);
            await fetchActiveJobs();
            return {calls,label,focused,replaced:!button.isConnected};
        });
        assert.match(outcome.label,/개별 MP4 1\/2 일부 실패.*누락 미상/);
        assert.deepEqual(outcome.calls,[`/api/remux/preserved/${'a'.repeat(32)}/retry`]);
        assert.ok(outcome.focused && outcome.replaced);
        for (const width of [486, 300, 900, 901, 1100]) {
            const layout = await page.evaluate(width => {
                document.body.style.zoom = 1;
                const list = document.querySelector('#recentRecordings');
                list.className = 'recording-history';
                list.style.width = `${width}px`;
                const [name, state, time, detail] = list.firstElementChild.children;
                name.textContent = '복구 작업';
                const single = el => el.offsetHeight <= Math.ceil(parseFloat(getComputedStyle(el).lineHeight));
                return {
                    readable: single(name) && single(time) && name.offsetTop === state.offsetTop,
                    stacked: detail.offsetTop > time.offsetTop,
                    fits: list.scrollWidth <= list.clientWidth,
                };
            }, width);
            assert.deepEqual(layout, {readable:true, stacked:width <= 900, fits:true});
        }
        console.log('중지 버튼 잠금(ms)', elapsed);
    } finally {
        await browser.close();
    }
})();
