// node tests/frontend_youtube_url.mjs — 프론트 YouTube URL 식별·수동 녹화/채널 등록 플로우를 Node 격리로 검증한다.
// 대상: frontend/api.js (parseChannelUrl, submitManualRecord, submitChannel)

const failures = [];
function check(name, cond, extra) {
    if (cond) return;
    failures.push(`${name}${extra ? ` :: ${extra}` : ''}`);
}

// ─── DOM/브라우저 전역 격리 스텁 ───────────────────────────────
function makeElement(tag = '') {
    const el = {
        tag, children: [], _text: '', value: '', checked: false,
        style: {}, dataset: {}, innerHTML: '', className: '',
        classList: { add() {}, remove() {}, contains: () => false },
        contains: () => false,
        appendChild(c) { el.children.push(c); },
        append(...cs) { el.children.push(...cs); },
        replaceChildren(...cs) { el.children = cs; },
        cloneNode() { return makeElement(tag); },
        remove() {}, removeAttribute() {}, setAttribute() {}, focus() {},
        addEventListener() {}, querySelector: () => null, querySelectorAll: () => [],
        get textContent() {
            return el.children.length ? el.children.map(c => c.textContent).join('') : el._text;
        },
        set textContent(v) { el._text = String(v); el.children = []; },
    };
    return el;
}

const elements = new Map();
globalThis.document = {
    getElementById: (id) => {
        if (!elements.has(id)) elements.set(id, makeElement(id));
        return elements.get(id);
    },
    createElement: (tag) => makeElement(tag),
    createTextNode: (text) => ({ textContent: String(text) }),
    querySelectorAll: () => [], querySelector: () => null,
    addEventListener() {}, contains: () => false, activeElement: null,
};
globalThis.window = { addEventListener() {} };
globalThis.location = { hash: '' };
globalThis.localStorage = { getItem: () => 'test-only', setItem() {} };

const el = (id) => document.getElementById(id);
const toastContainer = el('toast-container');
const toastTexts = () => toastContainer.children.map(c => c.textContent);
const resetUi = () => { toastContainer.children = []; calls.length = 0; };

let scriptedResponse = null; // POST 계열 응답 스크립트
const calls = [];
globalThis.fetch = async (url, options = {}) => {
    const call = { url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null };
    calls.push(call);
    if (call.method !== 'GET') return scriptedResponse;
    // 폴링/조회용 GET — 빈 데이터
    return {
        ok: true, status: 200,
        json: async () => ({ status: 'success', data: [], recent: null, disk_seconds: null, downloads: [] }),
    };
};

const api = await import('../frontend/api.js');
const P = api.parseChannelUrl;

// ─── 1. YouTube 동영상 URL 식별 (정확한 호스트, 전체 URL 유지, VOD 단정 금지) ───
const ytCases = [
    ['https://youtube.com/live/abcdefghI_k/', 'https://youtube.com/live/abcdefghI_k/'],
    ['https://music.youtube.com/watch?v=abcdefghI_k', 'https://music.youtube.com/watch?v=abcdefghI_k'],
    ['https://www.youtube.com/watch?v=dQw4w9WgXcQ', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'],
    ['https://youtube.com/watch?v=abc_-9', 'https://youtube.com/watch?v=abc_-9'],
    ['https://m.youtube.com/watch?v=abc123', 'https://m.youtube.com/watch?v=abc123'], // 모바일
    ['www.youtube.com/watch?v=abc123', 'https://www.youtube.com/watch?v=abc123'], // 스킴 생략
    ['m.youtube.com/live/XYZ789', 'https://m.youtube.com/live/XYZ789'],
    ['https://youtu.be/dQw4w9WgXcQ', 'https://youtu.be/dQw4w9WgXcQ'],
    ['https://www.youtube.com/live/XYZ789', 'https://www.youtube.com/live/XYZ789'],
    ['https://www.youtube.com/live/XYZ789?feature=share', 'https://www.youtube.com/live/XYZ789?feature=share'],
    ['https://www.youtube.com/shorts/abc123XYZ', 'https://www.youtube.com/shorts/abc123XYZ'],
    ['https://m.youtube.com/shorts/abc123XYZ', 'https://m.youtube.com/shorts/abc123XYZ'],
    ['https://www.youtube.com/embed/abc123', 'https://www.youtube.com/embed/abc123'],
];
for (const [input, expectedUrl] of ytCases) {
    const r = P(input, 'auto');
    check(`식별: ${input}`,
        r.platform === 'youtube' && r.ch_id === expectedUrl && r.is_vod === false,
        JSON.stringify(r));
}

// ─── 2. 정확한 호스트가 아니면 YouTube 동영상 URL로 위장 불가 ───
const nonHostCases = [
    'https://notyoutube.com/live/abcdefghI_k',
    'https://notyoutube.com/watch?v=abc',        // 호스트 불일치
    'https://youtube.com.evil.com/watch?v=abc',  // 접미사 위장
    'https://evil.com/?u=https://youtu.be/abc',  // 경로에 포함(기존 substring 오탐 제거)
    'https://fake-youtu.be/abc',
];
for (const input of nonHostCases) {
    const r = P(input, 'chzzk');
    check(`호스트 엄격: ${input}`,
        r.platform !== 'youtube' && r.is_vod === false && r.ch_id !== input.split('/').pop(),
        JSON.stringify(r));
}

// ─── 3. 기존 채널 파싱·다른 플랫폼 동작 보존 ───
const preserved = [
    ['https://www.youtube.com/@handle_name', 'auto', { platform: 'youtube', ch_id: 'handle_name', is_vod: false }],
    ['https://www.youtube.com/channel/UCxyz123', 'auto', { platform: 'youtube', ch_id: 'UCxyz123', is_vod: false }],
    ['https://chzzk.naver.com/abc123', 'auto', { platform: 'chzzk', ch_id: 'abc123', is_vod: false }],
    ['https://twitch.tv/someone', 'auto', { platform: 'twitch', ch_id: 'someone', is_vod: false }],
    ['https://kick.com/demo', 'auto', { platform: 'kick', ch_id: 'demo', is_vod: false }],
    ['@demo', 'youtube', { platform: 'youtube', ch_id: 'demo', is_vod: false }],
    ['https://www.tiktok.com/@demo/live', 'auto', { platform: 'tiktok', ch_id: 'demo', is_vod: false }],
    ['https://chzzk.naver.com/video/777', 'auto', { platform: 'chzzk', ch_id: 'https://chzzk.naver.com/video/777', is_vod: true }],
    ['plainchannel', 'chzzk', { platform: 'chzzk', ch_id: 'plainchannel', is_vod: false }],
];
for (const [input, fallback, expected] of preserved) {
    const r = P(input, fallback);
    check(`보존: ${input}`,
        r.platform === expected.platform && r.ch_id === expected.ch_id && r.is_vod === expected.is_vod,
        JSON.stringify(r));
}

// ─── 헬퍼: 수동 녹화 폼 세팅 ───
function setManualInput(url) {
    el('manual_url_input').value = url;
    el('manual_platform').value = 'auto';
    el('manual_resolution').value = '';
    resetUi();
}

// ─── 4. 수동 녹화: YouTube 전체 URL → manual/start (VOD 엔드포인트 미사용) ───
setManualInput('https://www.youtube.com/watch?v=live123');
scriptedResponse = { ok: true, status: 200, json: async () => ({ status: 'success', code: 'started', message: '수동 녹화 시작' }) };
await api.submitManualRecord();
const startCall = calls.find(c => c.url.endsWith('/records/manual/start'));
check('manual/start 호출', !!startCall && startCall.method === 'POST');
check('요청 본문: platform youtube + ch_id 전체 URL',
    !!startCall && startCall.body.platform === 'youtube' && startCall.body.id === 'https://www.youtube.com/watch?v=live123',
    JSON.stringify(startCall && startCall.body));
check('VOD 엔드포인트 미사용', !calls.some(c => c.url.endsWith('/vod/download')));
check('확인 중 안내 표시', toastTexts().some(t => t.includes('확인 중')), JSON.stringify(toastTexts()));
check('진행 안내는 완료로 표시하지 않음', toastTexts()[0].startsWith('진행'));
check('성공(code started) 후 입력 비움', el('manual_url_input').value === '', el('manual_url_input').value);

// ─── 5. code already_recording ───
setManualInput('https://youtu.be/live456');
scriptedResponse = { ok: true, status: 200, json: async () => ({ status: 'success', code: 'already_recording' }) };
await api.submitManualRecord();
check('already_recording 안내', toastTexts().some(t => t.includes('이미 녹화 중')), JSON.stringify(toastTexts()));
check('already_recording 입력 비움', el('manual_url_input').value === '');

// ─── 6. code vod_queued ───
setManualInput('https://www.youtube.com/watch?v=ended789');
scriptedResponse = { ok: true, status: 200, json: async () => ({ status: 'success', code: 'vod_queued' }) };
await api.submitManualRecord();
check('vod_queued 안내', toastTexts().some(t => t.includes('VOD')), JSON.stringify(toastTexts()));
check('vod_queued 시 VOD 엔드포인트 미사용', !calls.some(c => c.url.endsWith('/vod/download')));
check('vod_queued 입력 비움', el('manual_url_input').value === '');

// ─── 7. 오류(HTTP detail) 시 안내 + 입력 보존 ───
setManualInput('https://www.youtube.com/watch?v=offline1');
scriptedResponse = { ok: false, status: 400, json: async () => ({ detail: '방송이 오프라인이거나 연결할 수 없습니다.' }) };
await api.submitManualRecord();
check('HTTP detail 노출', toastTexts().some(t => t.includes('방송이 오프라인이거나 연결할 수 없습니다.')), JSON.stringify(toastTexts()));
check('오류 시 입력 보존', el('manual_url_input').value === 'https://www.youtube.com/watch?v=offline1', el('manual_url_input').value);

for (const url of ['https://www.twitch.tv/videos/1234', 'https://twitch.tv/demo/clip/abc',
    'https://tiktok.com/@demo/video/123', 'https://example.org/demo', '@demo']) {
    setManualInput(url);
    await api.submitManualRecord();
    check(`잘못된 녹화 방지: ${url}`, calls.length === 0 && el('manual_url_input').value === url);
}
setManualInput('https://chzzk.naver.com/video/12345');
scriptedResponse = { ok: true, status: 200, json: async () => ({ status: 'success' }) };
await api.submitManualRecord();
check('치지직 VOD /vod/download 보존', calls.some(c => c.url.endsWith('/vod/download')), JSON.stringify(calls.map(c => c.url)));

// ─── 9. 채널 등록: YouTube 전체 URL + 실패 시 detail·입력 보존 ───
function setModalInput(url) {
    el('modal_platform').value = 'auto';
    el('modal_channel_id').value = url;
    el('modal_channel_name').value = '내 채널';
    el('modal_resolution').value = 'best';
    el('modal_scheduled_check').checked = false;
    el('modal_check_interval').value = '10';
    el('modal_duration').value = '0';
    resetUi();
}
setModalInput('https://www.youtube.com/watch?v=live123');
scriptedResponse = { ok: false, status: 400, json: async () => ({ detail: 'Invalid channel_id: URL too long' }) };
await api.submitChannel();
const chCall = calls.find(c => c.method === 'POST' && c.url.endsWith('/api/channels'));
check('채널 등록 호출 본문', !!chCall && chCall.body.platform === 'youtube' && chCall.body.id === 'https://www.youtube.com/watch?v=live123',
    JSON.stringify(chCall && chCall.body));
check('채널 등록 실패 detail 노출', toastTexts().some(t => t.includes('Invalid channel_id: URL too long')), JSON.stringify(toastTexts()));
check('채널 등록 실패 시 입력 보존', el('modal_channel_id').value === 'https://www.youtube.com/watch?v=live123', el('modal_channel_id').value);

// ─── 10. 채널 등록 성공 ───
setModalInput('https://youtu.be/live456');
scriptedResponse = { ok: true, status: 200, json: async () => ({ status: 'success' }) };
await api.submitChannel();
const chOk = calls.find(c => c.method === 'POST' && c.url.endsWith('/api/channels'));
check('채널 등록 성공 본문', !!chOk && chOk.body.platform === 'youtube' && chOk.body.id === 'https://youtu.be/live456',
    JSON.stringify(chOk && chOk.body));
check('채널 등록 성공 시 입력 비움', el('modal_channel_id').value === '', el('modal_channel_id').value);

// ─── 결과 ───
const originalFetch = globalThis.fetch;
for (const [free_gb, label] of [[116, '사용량 주의'], [9, '공간 부족'], [4, '신규 녹화 차단']]) {
    const disk = { percent_used: 87.48, free_gb, total_gb: 930 };
    globalThis.fetch = async (url, options) => url.endsWith('/health')
        ? { json: async () => ({ components: { disk } }) } : originalFetch(url, options);
    await api.fetchSummary();
    check(label, el('stat-disk-sub').textContent.includes(label));
}
globalThis.fetch = originalFetch;

if (failures.length) {
    console.error(`실패 ${failures.length}건:`);
    for (const f of failures) console.error(`  - ${f}`);
    process.exit(1);
}
console.log('모든 검증 통과');
