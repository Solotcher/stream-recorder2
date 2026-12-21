import { CONFIG } from './config.js';
import { apiFetch, fetchActiveJobs, fetchChannels, fetchSummary } from './api.js';

let wsReconnectDelay = CONFIG.WS_INITIAL_RECONNECT_DELAY;

function reconnect() {
    setTimeout(initWebSocket, wsReconnectDelay);
    wsReconnectDelay = Math.min(wsReconnectDelay * 2, CONFIG.WS_MAX_RECONNECT_DELAY);
}

export async function initWebSocket() {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/ws-ticket`, {
            method: 'POST', promptForKey: false, signal: AbortSignal.timeout(10000)
        });
        if (!res.ok) return reconnect();
        const { ticket } = await res.json();
        if (!ticket) return reconnect();
        const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
        const ws = new WebSocket(`${protocol}//${location.host}/ws`);
        ws.onopen = () => ws.send(ticket);
        ws.onclose = reconnect;
        ws.onmessage = onMessage;
    } catch {
        reconnect();
    }
}

function onMessage(event) {
    try {
        const msg = JSON.parse(event.data);
        if (msg.event === 'ready') {
            wsReconnectDelay = CONFIG.WS_INITIAL_RECONNECT_DELAY;
        } else if (msg.event === 'ping') {
            event.target.send('pong');
        } else {
            handleWsEvent(msg.event, msg.data);
        }
    } catch {
        console.error('[WS] 메시지 처리 실패');
    }
}

function handleWsEvent(eventType, data) {
    switch (eventType) {
        case 'recording_started':
        case 'recording_stopped':
            fetchActiveJobs();
            fetchChannels();
            fetchSummary();
            break;
        case 'channel_added':
        case 'channel_deleted':
            fetchChannels();
            fetchSummary();
            break;
        default:
            console.log('[WS] 알 수 없는 이벤트:', eventType);
    }
}
