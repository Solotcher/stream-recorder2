// node tests/ws_reconnect.mjs — 네트워크 없이 실제 연결 모듈의 재인증을 확인한다.
globalThis.document = globalThis.window = {addEventListener() {}};
const { initWebSocket } = await import('../frontend/ws.js');

globalThis.location = {protocol: 'https:', host: 'test.invalid'};
globalThis.localStorage = {getItem: () => 'test-only'};
let issued = 0;
let retry;
let socket;
globalThis.setTimeout = fn => { retry = fn; };
globalThis.fetch = async (url, options) => {
    if (url !== '/api/ws-ticket' || options.method !== 'POST' ||
        options.headers['X-API-Key'] !== 'test-only') throw Error('발급 요청 오류');
    return {ok: true, json: async () => ({ticket: `one-time-${++issued}`})};
};
globalThis.WebSocket = class {
    constructor(url) {
        this.url = url;
        socket = this;
    }
    send(message) { this.sent = message; }
};

await initWebSocket();
for (let attempt = 1; attempt <= 2; attempt++) {
    if (socket.url !== 'wss://test.invalid/ws') throw Error('연결 URL에 인증정보 포함');
    socket.onopen();
    if (socket.sent !== `one-time-${attempt}`) throw Error('새 티켓 미사용');
    socket.onmessage({data: '{"event":"ready"}'});
    if (attempt === 1) {
        socket.onclose();
        await retry();
    }
}
