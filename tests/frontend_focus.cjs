// Playwright와 Edge가 있는 환경에서 node tests/frontend_focus.cjs 로 실행.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');

(async () => {
    const browser = await chromium.launch({ channel: 'msedge' });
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
    } finally {
        await browser.close();
    }
})();
