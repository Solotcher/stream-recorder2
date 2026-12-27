import { CONFIG } from './config.js';
import { showToast, escapeHtml, closeModal, openModal } from './ui.js';
import { bindHistory, clearDashboard, detailHtml, estimateStep, liveHtml, sampleRates, spark } from './dashboard.js';

const RESOLUTIONS = ['best', '1080p60', '1080p', '720p60', '720p', '480p', 'worst'];

/**
 * API 키 저장·조회 및 X-API-Key 헤더 자동 부착 fetch 래퍼.
 * 401 수신 시 키를 재입력받아 1회 재시도한다(ADR-006 대응).
 */
const getApiKey = () => localStorage.getItem('sr2_api_key') || '';

let authErrorShown = false;
let authVersion = 0;
export function needsAuthentication() { return authErrorShown; }

export async function apiFetch(path, { promptForKey = true, ...options } = {}) {
    const sentKey = getApiKey();
    const version = authVersion;
    const res = await fetch(path, {
        ...options,
        headers: { ...(options.headers || {}), 'X-API-Key': sentKey }
    });
    if (res.ok && sentKey !== getApiKey() && (!options.method || options.method === 'GET')) {
        throw Error('인증 변경 전 응답');
    }
    if (res.status === 401 && promptForKey) {
        if (authErrorShown) return res;
        if (version !== authVersion || sentKey !== getApiKey()) {
            if (!getApiKey()) return res;
            return options.method && options.method !== 'GET' ? res :
                apiFetch(path, { ...options, promptForKey: false });
        }
        const retryVersion = ++authVersion;
        resetBoard();
        const key = prompt('API Key를 입력하세요:');
        if (key !== null && key.trim()) {
            localStorage.setItem('sr2_api_key', key.trim());
            if (options.method && options.method !== 'GET') return res;
            const retry = await apiFetch(path, { ...options, promptForKey: false });
            if (retryVersion !== authVersion || key.trim() !== getApiKey()) {
                if (retry.ok) throw Error('인증 변경 전 응답');
                return retry;
            }
            if (retry.status === 401) showAuthRetry();
            else authErrorShown = false;
            return retry;
        }
        showAuthRetry();
    }
    return res;
}

function showAuthRetry() {
    authErrorShown = true;
    resetBoard();
    _lastFailedPaths = [];
    visibleFailures = [];
    previousWork.clear();
    const button = document.getElementById('authRetry');
    if (button) button.hidden = false;
    for (const id of ['channelTbody','channelTbodyScheduled','activeJobsTbody','recentRecordings',
        'work-jobs-list','vod-downloads-list']) document.getElementById(id)?.replaceChildren();
    for (const key of ['recording','channels','vod','work']) _setText(`stat-${key}-value`, '–');
}

/** 주소의 호스트와 경로를 함께 확인하고, 모호하면 녹화하지 않는다. */
export function parseChannelUrl(inputStr, fallbackPlatform = 'auto') {
    const raw = inputStr.trim();
    const fail = error => ({ error, is_vod: false });
    const result = (platform, ch_id, is_vod = false) =>
        fallbackPlatform !== 'auto' && fallbackPlatform !== platform
            ? fail('선택한 플랫폼과 주소가 다릅니다. 자동 인식을 선택해 주세요.')
            : { platform, ch_id, is_vod };
    if (!raw) return fail('방송 주소를 입력해 주세요.');
    if (!raw.includes('/')) {
        if (raw.startsWith('@') && fallbackPlatform === 'auto') {
            return fail('핸들만 입력할 때는 플랫폼을 선택해 주세요.');
        }
        if (!/^@?[\w.-]+$/.test(raw)) return fail('주소나 채널 ID를 확인해 주세요.');
        return result(fallbackPlatform === 'auto' ? 'chzzk' : fallbackPlatform, raw.replace(/^@/, ''));
    }
    let url;
    try {
        url = new URL(raw.includes('://') ? raw : `https://${raw}`);
    } catch {
        return fail('주소 형식을 확인해 주세요.');
    }
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password || url.port) {
        return fail('일반 웹 주소만 사용할 수 있습니다.');
    }
    const host = url.hostname.replace(/^www\./, '');
    const path = url.pathname.replace(/\/$/, '');
    if (host === 'youtu.be') return result('youtube', url.href);
    if (['youtube.com', 'm.youtube.com', 'music.youtube.com'].includes(host)) {
        if (/^\/(watch|(?:live|shorts|embed)\/[^/]+)$/.test(path)) return result('youtube', url.href);
        const channel = path.match(/^\/(?:@|channel\/)([\w.-]+)(?:\/live)?$/);
        if (channel) return result('youtube', channel[1]);
    }
    if (host === 'chzzk.naver.com') {
        if (/^\/video\/\d+$/.test(path)) return result('chzzk', url.href, true);
        const channel = path.match(/^\/(?:live\/)?([\w.-]+)$/);
        if (channel) return result('chzzk', channel[1]);
    }
    if (['twitch.tv', 'm.twitch.tv', 'clips.twitch.tv'].includes(host)) {
        if (host !== 'clips.twitch.tv' && /^\/\w+$/.test(path) && !/^\/(videos|clips|directory)$/i.test(path)) {
            return result('twitch', path.slice(1));
        }
        return fail('Twitch는 라이브만 지원합니다. 채널 주소를 입력해 주세요.');
    }
    if (host === 'kick.com' && /^\/[\w-]+$/.test(path)) return result('kick', path.slice(1));
    if (['tiktok.com', 'm.tiktok.com'].includes(host)) {
        const channel = path.match(/^\/@([\w.-]+)(?:\/live)?$/);
        if (channel) return result('tiktok', channel[1]);
        return fail('TikTok은 프로필 또는 라이브 주소를 입력해 주세요.');
    }
    return fail('지원하지 않는 주소입니다. 방송 채널 링크를 확인해 주세요.');
}

function stopButton(ch) {
    const stopping = ch.capture_state === 'stopping';
    return `<button class="btn stop-capture" data-action="stop-channel" data-id="${escapeHtml(ch.id)}"
        data-run="${escapeHtml(ch.recording_id || '')}" ${stopping ? 'disabled' : ''}>
        ${stopping ? '종료 중' : '<svg class="icon" aria-hidden="true"><use href="#i-x"/></svg> 중지'}</button>`;
}

function patchRows(body, rows) {
    const old = new Map(Array.from(body.children, row => [row.dataset.key, row]));
    rows.forEach((next, i) => {
        const prev = old.get(next.dataset.key);
        old.delete(next.dataset.key);
        if (prev) {
            for (const cell of next.cells) {
                const current = prev.cells[cell.cellIndex];
                if (current.isEqualNode(cell)) continue;
                const active = document.activeElement;
                const hasFocus = current.contains(active);
                if (hasFocus && active.matches('select')) continue;
                // 녹화와 중지는 같은 위치의 버튼이므로 상태가 바뀌어도 초점을 이어 준다.
                const focused = hasFocus ? Array.from(current.children).indexOf(active) : -1;
                const replacement = cell.cloneNode(true);
                current.replaceWith(replacement);
                if (focused >= 0) replacement.children[focused]?.focus({ preventScroll: true });
            }
        }
        const row = prev || next;
        if (body.children[i] !== row) body.insertBefore(row, body.children[i] || null);
    });
    old.forEach(row => row.remove());
    syncPendingButtons();
}

export function fetchChannels() { return refresh('channels', loadChannels); }
async function loadChannels() {
    const seq = ++_pollSeq.channels;
    try {
        const data = await readList('/channels', 'data');
        const scheduled = data.data.filter(ch => ch.is_active !== false && ch.scheduled_check).length;
        _setText('stat-channels-value', String(scheduled));
        _setText('stat-channels-sub', `전체 ${data.data.length}개`);
        if (seq !== _pollSeq.channels) return; // 느린 이전 응답 폐기(검수 I11)
        // 대시보드 + 예약 뷰 양쪽 tbody에 동일 렌더링 (없는 쪽은 건너뜀)
        const tbodies = ['channelTbody', 'channelTbodyScheduled']
            .map(id => document.getElementById(id))
            .filter(Boolean);
        if (tbodies.length === 0) return;
        const rows = data.data.map(ch => {
            const tr = document.createElement('tr');
            tr.dataset.key = ch.id;
            let badgeClass = 'status-offline';
            let statusText = '대기';
            if (ch.is_recording) {
                badgeClass = 'status-recording';
                statusText = '녹화 중';
            }

            let actionButtons = `
                <button class="btn" style="color:var(--accent); border-color:var(--accent); margin-right:4px;" data-action="start-channel" data-id="${escapeHtml(ch.id)}"><svg class="icon" aria-hidden="true"><use href="#i-play"/></svg> 녹화</button>
                <button class="btn" data-action="edit-schedule" data-id="${escapeHtml(ch.id)}" data-active="${ch.is_active !== false}" data-scheduled="${ch.scheduled_check}" data-interval="${ch.check_interval_minutes || 10}" data-duration="${ch.duration_seconds || 0}" title="자동 녹화 설정">${ch.is_active === false ? '자동 녹화 꺼짐' : ch.scheduled_check ? '주기 검사' : '자동 감지'} · 변경</button>
                <button class="btn" style="color:var(--danger); border-color:rgba(218,54,51,0.5);" data-action="delete-channel" data-id="${escapeHtml(ch.id)}">삭제</button>
            `;

            if (ch.is_recording) {
                actionButtons = `
                    ${stopButton(ch)}
                    <button class="btn" data-action="edit-schedule" data-id="${escapeHtml(ch.id)}" data-active="${ch.is_active !== false}" data-scheduled="${ch.scheduled_check}" data-interval="${ch.check_interval_minutes || 10}" data-duration="${ch.duration_seconds || 0}" title="자동 녹화 설정">${ch.is_active === false ? '자동 녹화 꺼짐' : ch.scheduled_check ? '주기 검사' : '자동 감지'} · 변경</button>
                    <button class="btn" style="color:var(--danger); border-color:rgba(218,54,51,0.5);" data-action="delete-channel" data-id="${escapeHtml(ch.id)}">삭제</button>
                `;
            }

            const rawResolution = RESOLUTIONS.includes(ch.resolution) ? ch.resolution : 'best';

            const scheduleTitle = `주기 ${ch.check_interval_minutes || 10}분`
                + (ch.duration_seconds ? ` · ${ch.duration_seconds}초 후 자동 종료` : '');
            const schedBadge = ch.is_active !== false && ch.scheduled_check
                ? `<span class="sched-note" title="${scheduleTitle}">예약</span>`
                : '';

            const resultLabel = { live: '녹화 시작', recording: '녹화 중', offline: '오프라인', error: '오류' };
            const resultColor = {
                live: '#7ee787', recording: '#7ee787', offline: 'var(--text-secondary)', error: 'var(--danger)'
            };
            let lastCheckLine = '';
            if (ch.is_active !== false && ch.scheduled_check && ch.last_check) {
                const mins = Math.floor((Date.now() - new Date(ch.last_check.checked_at).getTime()) / 60000);
                const ago = mins < 1 ? '방금' : `${mins}분 전`;
                const label = resultLabel[ch.last_check.result] || ch.last_check.result;
                lastCheckLine = `<br><small style="color:${resultColor[ch.last_check.result] || 'var(--text-secondary)'};" `
                    + `title="${escapeHtml(ch.last_check.checked_at)} ${escapeHtml(ch.last_check.detail || '')}">`
                    + `⏱ ${ago}: ${escapeHtml(label)}</small>`;
            }

            tr.innerHTML = `
                <td><span class="platform-name">${escapeHtml(ch.platform).toUpperCase()}</span> ${schedBadge}</td>
                <td><strong>${escapeHtml(ch.name)}</strong><br><small style="color:var(--text-secondary)">${escapeHtml(ch.external_id ?? ch.id)}</small>${lastCheckLine}</td>
                <td><select class="ch-resolution" data-id="${escapeHtml(ch.id)}" aria-label="녹화 화질" style="width: 130px;">
                    ${RESOLUTIONS.map(q => `<option value="${q}" ${rawResolution === q ? 'selected' : ''}>${
                        q === 'best' ? '최고 화질' : q === 'worst' ? '최저 화질' : q.toUpperCase()
                    }</option>`).join('')}
                </select></td>
                <td><span class="status-badge ${badgeClass}">${statusText}</span></td>
                <td>${actionButtons}</td>
            `;
            return tr;
        });
        for (const body of tbodies) {
            if (!rows.length) body.innerHTML = '<tr><td colspan="5">등록된 채널이 없습니다.</td></tr>';
            else patchRows(body, rows.map(row => row.cloneNode(true)));
        }
    } catch (e) {
        throw e;
    }
}

const inspectionLabels = new Map([
    ['basic_ok', '기본 검사 통과'],
    ['ok', '정상'], ['pending', '검사 대기'], ['checking', '검사 중'],
    ['partial', '부분 녹화'], ['damaged', '손상'], ['failed', '검사 실패']
]);

function storageText(bytes) {
    if (!Number.isFinite(bytes)) return '—';
    const unit = bytes >= 1e9 ? 3 : bytes >= 1e6 ? 2 : bytes >= 1e3 ? 1 : 0;
    return `${+(bytes / 1000 ** unit).toFixed(2)} ${['B', 'KB', 'MB', 'GB'][unit]}`;
}

function recoveryText(job) {
    if (!Number.isInteger(job.reconnects)) return '재연결 정보 없음 · 누락 미상';
    const seconds = n => Number.isFinite(n) ? `${+n.toFixed(2)}초` : '미상';
    return `재연결 ${job.reconnects}회 · 누락 ${seconds(job.missing_seconds)} · 복구 ${seconds(job.recovered_seconds)} · 미복구 ${seconds(job.remaining_seconds)}`;
}

let historySnapshot, selectedKey;
let recentRows = [], liveJobs = [], workFilter = 'all';
const samples = new Map();
const labelFor = row => row.state==='ok' ? '전체 검사 통과' : inspectionLabels.get(row.state) ?? '미확인';
const detailsFor = (row,live=false) => detailHtml(row,labelFor(row),recoveryText(row),storageText,live);
const recentKey = row => row.recording_id || JSON.stringify([row.name,row.ended_at]);
const liveKey = job => job.recording_id || JSON.stringify([job.kind,job.path]);
const activeJob = job => ['running','remuxing','queued'].includes(job.state);

function resetBoard() {
    clearDashboard();
    samples.clear();
    recentRows = [];
    liveJobs = [];
    selectedKey = historySnapshot = undefined;
    for (const id of ['activeJobsTbody','recentRecordings','work-jobs-list','recordingNotice']) {
        document.getElementById(id)?.replaceChildren();
    }
}

function updateSelection() {
    const panel = document.getElementById('work-details');
    if (!panel) return;
    const visible = new Map();
    for (const button of document.querySelectorAll('[data-live-index],[data-recent-index]')) {
        const job = liveJobs[button.dataset.liveIndex], row = recentRows[button.dataset.recentIndex];
        if (!job && !row) continue;
        const key = job ? liveKey(job) : recentKey(row);
        const recent = row || recentRows.find(r=>recentKey(r)===key);
        const partial = recent?.state==='partial';
        const active = job ? activeJob(job) : ['running','waiting'].includes(row.copy_state) ||
            ['running','waiting'].includes(row.recovery_result) || ['pending','checking'].includes(row.state);
        const done = job ? job.state==='completed' : ['ok','basic_ok'].includes(row.state);
        const show = workFilter==='all' || (workFilter==='active' && active) ||
            (workFilter==='partial' && partial) || (workFilter==='done' && done);
        const container = button.closest('li,.work-item');
        container.hidden = !show || visible.has(key);
        if (!container.hidden) visible.set(key,{button,job,recent});
    }
    if (!visible.has(selectedKey)) selectedKey=visible.keys().next().value;
    for (const [key,{button}] of visible) button.setAttribute('aria-pressed',String(key===selectedKey));
    const failures=document.querySelectorAll('#work-jobs-list .vod-dl-card');
    for (const entry of failures) entry.hidden=workFilter!=='all';
    const count=visible.size+(workFilter==='all'?failures.length:0);
    _setText('work-count',String(count));
    const empty=document.getElementById('work-empty');
    if (empty) empty.hidden=count>0 || !historySnapshot;
    const current=visible.get(selectedKey);
    if (!current) {
        panel.textContent='작업을 선택하면 검사 결과를 볼 수 있습니다.';
        return;
    }
    const {job,recent}=current;
    const live = job ? liveHtml(job,stageName(job),jobProgress(job,escapeHtml(job.name || _basename(job.path))),
        serverNow(),formatSeconds) : '';
    const content=live+(recent ? detailsFor(recent,!!job) : '')+'<button type="button" class="btn" id="return-to-list">목록으로 돌아가기</button>';
    if (panel.innerHTML!==content) {
        const restore=document.activeElement?.id==='return-to-list';
        panel.innerHTML=content;
        if (restore) document.getElementById('return-to-list')?.focus({preventScroll:true});
    }
}

function selectWork(e) {
    const button=e.target.closest('button');
    if (!button) return;
    const {filter,liveIndex,recentIndex}=button.dataset;
    if (filter) {
        workFilter=filter;
        for (const item of document.querySelectorAll('[data-filter]')) item.setAttribute('aria-pressed',String(item===button));
    } else if (liveIndex!=null) selectedKey=liveKey(liveJobs[liveIndex]);
    else if (recentIndex!=null) selectedKey=recentKey(recentRows[recentIndex]);
    else return;
    updateSelection();
    if (!filter && matchMedia('(max-width: 900px)').matches) document.getElementById('work-details').focus();
}

export function bindDashboard() {
    bindHistory(readList,labelFor,detailsFor);
    document.getElementById('work-jobs-section')?.addEventListener('click',selectWork);
    document.getElementById('work-details')?.addEventListener('click',e=>{
        if (e.target.id==='return-to-list') document.querySelector('.work-select[aria-pressed="true"]:not([hidden] *)')?.focus();
    });
}

function renderHistory(rows, seconds) {
    let estimate = '—';
    if (Number.isFinite(seconds)) {
        const hours = Math.floor(seconds / 3600);
        const mins = Math.floor(seconds % 3600 / 60);
        estimate = seconds < 60 ? '1분 미만' : `${hours ? hours + '시간 ' : ''}${mins}분`;
    }
    _setText('diskEstimate', `예상 녹화 가능 ${estimate}`);
    const list = document.getElementById('recentRecordings');
    if (!list) return;
    if (rows?.some(row=>row.history_unavailable)) _setText('recordingNotice','이력 저장 지연 · 최근 결과만 표시합니다.');
    const snapshot = JSON.stringify(rows ?? null);
    if (historySnapshot === snapshot && list.children.length) return;
    historySnapshot = snapshot;
    const focus = list.contains?.(document.activeElement) && document.activeElement?.dataset;
    const focusedKey = focus && recentRows[focus.recentIndex] && recentKey(recentRows[focus.recentIndex]);
    recentRows=(rows ?? []).slice(0,10);
    const items = recentRows.map((row,index) => {
        const item = document.createElement('li');
        const name = document.createElement('strong');
        const time = document.createElement('time');
        const state = document.createElement('b');
        const detail = document.createElement('span');
        name.textContent = row.name;
        if (document.getElementById('work-details')) {
            const choose = document.createElement('button');
            choose.type='button';
            choose.className='work-select';
            choose.dataset.recentIndex=index;
            choose.setAttribute('aria-controls','work-details');
            choose.textContent=row.name;
            name.replaceChildren(choose);
            if (row.parts?.length===1 && Number.isFinite(row.parts[0].size_bytes)) {
                const size=document.createElement('small');
                size.textContent=storageText(row.parts[0].size_bytes);
                name.append(size);
            }
        }
        const end = new Date(row.ended_at * 1000);
        time.dateTime = end.toISOString();
        time.textContent = end.toLocaleString('ko-KR', {
            month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
        });
        state.textContent = labelFor(row);
        state.dataset.result = row.state;
        const reason = {end_unknown: '종료 확인 불가 · 원본 보존', reconnect_failed: '재연결 실패',
            user_stop: '사용자 중지', deadline: '예약 시간 종료', confirmed_end: '방송 종료 확인'}[row.end_reason];
        const recovery = {waiting: '병합 대기', running: '복구 진행 중', needs_review: '복구 확인 필요 · 원본 보존',
            joined_partial: 'MP4 생성 완료 · 실제 누락 미상'}[row.recovery_result];
        const copy = {waiting: row.copy_error === 'space' ? '공간 부족 · 대기' : '변환 대기',
            running: '변환 중', completed: '생성', review: row.copy_done ? '일부 실패' : '확인 필요'}[row.copy_state];
        const result = copy ? `개별 MP4 ${row.copy_done}/${row.copy_total} ${copy} · 원본 보존` : recovery;
        detail.textContent = [reason, result, row.copy_error, recoveryText(row)].filter(Boolean).join(' · ');
        item.append(name, state, time, detail);
        if (row.retryable && /^[a-f0-9]{32}$/.test(row.recording_id)) {
            const retry = document.createElement('button');
            retry.type = 'button';
            retry.dataset.copyRun = row.recording_id;
            retry.className = 'btn';
            retry.textContent = '변환 재시도';
            retry.onclick = async () => {
                if (retry.disabled) return;
                retry.disabled = true;
                try {
                    const res = await apiFetch(`${CONFIG.API_BASE}/remux/preserved/${row.recording_id}/retry`, {method:'POST'});
                    if (!res.ok) throw new Error();
                    showToast('재시도를 요청했습니다.', 'info');
                    await fetchActiveJobs();
                } catch {
                    showToast('재시도 접수를 확인하지 못했습니다.', 'error');
                } finally { retry.disabled = false; }
            };
            item.append(retry);
        }
        return item;
    });
    if (!items.length && (!rows || !document.getElementById('work-empty'))) {
        const empty = document.createElement('li');
        empty.textContent = rows ? '아직 종료된 녹화가 없습니다.' : '검사 결과를 확인할 수 없습니다.';
        items.push(empty);
    }
    list.replaceChildren(...items);
    updateSelection();
    if (focus?.copyRun) list.querySelector(`[data-copy-run="${focus.copyRun}"]`)?.focus({preventScroll:true});
    if (focusedKey) list.querySelector(`[data-recent-index="${recentRows.findIndex(r=>recentKey(r)===focusedKey)}"]`)?.focus({preventScroll:true});
}

function elapsedTime(start) {
    const s = Math.floor((Date.now() - Date.parse(start)) / 1000);
    return formatSeconds(s);
}

function formatSeconds(seconds) {
    const s = Math.floor(seconds);
    return Number.isFinite(s) && s >= 0 ? [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60]
        .map(n => String(n).padStart(2, '0')).join(':') : '—';
}

export function updateTimers() {
    if (document.hidden) return;
    for (const clock of document.querySelectorAll('[data-started]')) {
        clock.textContent = elapsedTime(clock.dataset.started);
    }
    for (const meter of document.querySelectorAll('[data-sampled-at]')) {
        if (serverNow() - Number(meter.dataset.sampledAt) >= STALE_SECONDS) {
            meter.textContent = '진행 정보 갱신 지연';
            delete meter.dataset.sampledAt;
        }
    }
}

export function fetchActiveJobs() { return refresh('jobs', loadJobs); }
async function loadJobs() {
    const seq = ++_pollSeq.jobs;
    try {
        const data = await readList('/records/active', 'data');
        if (seq !== _pollSeq.jobs) return; // 느린 이전 응답 폐기(검수 I11)
        const tbody = document.getElementById('activeJobsTbody');
        if (!tbody) return;
        _setText('recordingNotice', '');
        const count = data.data.length;
        _setText('stat-recording-value', String(count));
        _setText('stat-recording-sub', count ? '녹화 진행 중' : '대기 중');
        const dot = document.getElementById('stat-recording-dot');
        if (dot) dot.hidden = !count;
        returnInterval.jobs = count ? CONFIG.POLL_ACTIVE : CONFIG.POLL_IDLE;
        renderHistory(data.recent, data.disk_seconds);

        const activeChannels = data.data;
        sampleRates(activeChannels);

        if (activeChannels.length === 0) {
            tbody.innerHTML = '<tr><td colspan="6" class="table-empty">진행 중인 녹화가 없습니다. 위 입력창에 URL을 붙여넣어 바로 시작할 수 있습니다.</td></tr>';
            return;
        }

        const rows = activeChannels.map(ch => {
            const tr = document.createElement('tr');
            tr.dataset.key = ch.id;

            const badgeLabel = ch.record_type === 'manual' ?
                '<span class="status-badge" style="background-color: var(--accent); color: black;">수동</span>' :
                '<span class="status-badge" style="background-color: #238636; color: white;">예약</span>';

            tr.innerHTML = `
                <td><span class="platform-name">${escapeHtml(ch.platform).toUpperCase()}</span> ${badgeLabel}</td>
                <td><strong tabindex="0" title="${escapeHtml(ch.name)}">${escapeHtml(ch.name)}</strong></td>
                <td>${escapeHtml(ch.title) || '<span style="color:var(--text-secondary)">제목 없음</span>'}</td>
                <td>${escapeHtml(ch.category) || '<span style="color:var(--text-secondary)">-</span>'}</td>
                <td>
                    <span class="tally-dot" aria-hidden="true"></span> ${ch.capture_state === 'stop_failed' ? '중지 실패 · 재시도 필요' : ch.capture_state === 'stopping' ? '종료 중' : ch.capture_state === 'reconnecting' ? '재연결 중' : ch.capture_state === 'preparing' ? '준비 중' : '녹화 중'}
                    <time data-started="${escapeHtml(ch.started_at)}">${elapsedTime(ch.started_at)}</time>
                    <span class="file-size">${storageText(ch.size_bytes)}</span>
                </td><td>
                    ${stopButton(ch)}
                </td>
            `;
            const rate = Number.isFinite(ch.bytes_per_second) ? `${storageText(ch.bytes_per_second)}/s` : '측정 중';
            const details = document.createElement('div');
            details.className = 'recording-metrics';
            const speed = document.createElement('span');
            speed.className = ch.storage_delayed ? 'rate-line storage-delay' : 'rate-line';
            speed.textContent = `저장 속도 ${rate}${ch.storage_delayed ? ' · 저장 지연' : ''}`;
            const quality = document.createElement('small');
            quality.className='stream-quality';
            quality.textContent = ch.requested_resolution ? `요청 ${ch.requested_resolution==='best'?'최고 화질':ch.requested_resolution}` :
                ch.quality?.height ? '' : '화질 미확인';
            tr.cells[3].append(quality);
            const measured = ch.quality;
            if (measured?.video_codec) {
                const codecs=document.createElement('small');
                codecs.className='stream-quality';
                codecs.textContent=[measured.height && `${measured.height}p`,measured.video_codec,measured.audio_codec].filter(Boolean).join(' / ');
                tr.cells[3].append(codecs);
            }
            details.innerHTML=spark(ch.recording_id);
            details.append(speed);
            for (const text of recoveryText(ch).split(' · ')) {
                const metric = document.createElement('span');
                metric.className = 'metric';
                metric.textContent = text;
                details.append(metric);
            }
            tr.cells[4].append(details);
            return tr;
        });
        patchRows(tbody, rows);
    } catch (e) {
        if (seq !== _pollSeq.jobs) return;
        throw e;
    }
}

const pendingCommands = new Map();
function syncPendingButtons() {
    for (const btn of document.querySelectorAll('#btn_manual_record,[data-action="start-channel"],[data-action="stop-channel"]')) {
        const label = pendingCommands.get(btn.dataset.id ?? null);
        if (label && !btn.disabled && !btn.dataset.original) {
            btn.dataset.original = btn.innerHTML;
            btn.disabled = true;
            btn.textContent = label;
        } else if (!label && btn.dataset.original) {
            btn.innerHTML = btn.dataset.original;
            delete btn.dataset.original;
            btn.disabled = false;
        }
    }
}

async function command(id, label, run) {
    if (pendingCommands.has(id)) return;
    pendingCommands.set(id, label);
    syncPendingButtons();
    try {
        await run(id);
    } finally {
        pendingCommands.delete(id);
        syncPendingButtons();
    }
}

export function submitManualRecord() { return command(null, '요청 중…', manualRecord); }
export function startChannel(id) { return command(id, '녹화 준비 중…', requestStart); }
export function stopChannel(id, run) { return command(id, '종료 중', () => requestStop(id, run)); }

function checkCommandResult() {
    showToast('응답을 확인하지 못해 녹화 상태를 다시 조회합니다.', 'info');
    fetchActiveJobs();
    fetchChannels();
    fetchVodDownloads();
}

async function manualRecord() {
    const rawInput = document.getElementById('manual_url_input').value;
    const rawPlatform = document.getElementById('manual_platform').value;
    const resolution = document.getElementById('manual_resolution')?.value || 'best';

    if (!rawInput) return showToast('방송국 URL 또는 ID를 입력하세요.', 'error');

    const { platform, ch_id, is_vod, error } = parseChannelUrl(rawInput, rawPlatform);
    if (error) return showToast(error, 'error');

    try {
        // VOD 다운로드 전용 패스 (수동 녹화 라우터 우회)
        if (is_vod) {
            const res = await apiFetch(`${CONFIG.API_BASE}/vod/download`, {
                signal: AbortSignal.timeout(30000),
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: ch_id })
            });
            if (res.ok) {
                showToast('다시보기 다운로드를 요청했습니다.', 'success');
                if (document.getElementById('manual_url_input').value === rawInput) document.getElementById('manual_url_input').value = '';
                fetchVodDownloads();
            } else {
                showToast('VOD 다운로드 명령에 실패했습니다.', 'error');
            }
            return;
        }

        // YouTube는 서버가 라이브 여부를 확인하는 데 수 초가 걸릴 수 있어 진행 안내를 먼저 표시
        if (platform === 'youtube') {
            showToast('YouTube 방송 상태를 확인 중입니다.', 'info');
        }

        const startRes = await apiFetch(`${CONFIG.API_BASE}/records/manual/start`, {
            signal: AbortSignal.timeout(30000),
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                platform: platform,
                id: ch_id,
                name: `수동녹화_${ch_id}`,
                resolution
            })
        });

        // 응답 code 분기: started / vod_queued / already_recording (예약·오류는 HTTP detail)
        const startData = await startRes.json().catch(() => ({}));
        if (startData.code === 'already_recording') {
            showToast('이미 녹화 중인 채널입니다. 현황을 확인하세요.', 'success');
        } else if (startData.code === 'vod_queued') {
            showToast('라이브가 아닌 영상으로 판단되어 VOD 대기열에 등록했습니다.', 'success');
        } else if (startRes.ok) {
            showToast('녹화 시작을 요청했습니다. 현황을 확인하세요.', 'success');
        } else {
            const errorMsg = startData.detail
                ? `오류: ${startData.detail}`
                : '녹화 명령 실패. 오프라인이거나 이미 녹화 중일 수 있습니다.';
            showToast(errorMsg, 'error');
            return; // 오류 시 입력 보존
        }
        if (document.getElementById('manual_url_input').value === rawInput) document.getElementById('manual_url_input').value = '';
        if (startData.code === 'vod_queued') fetchVodDownloads();
        fetchActiveJobs();
    } catch (e) {
        checkCommandResult();
    }
}

export async function submitChannel() {
    const rawPlatform = document.getElementById('modal_platform').value;
    const rawInput = document.getElementById('modal_channel_id').value;
    const name = document.getElementById('modal_channel_name').value;
    const resolution = document.getElementById('modal_resolution').value;
    const mode = document.getElementById('modal_scheduled_check').value;
    const checkInterval = parseInt(document.getElementById('modal_check_interval')?.value, 10) || 10;
    const rawDuration = parseInt(document.getElementById('modal_duration')?.value, 10) || 0;

    if (!rawInput) return showToast('채널 ID 또는 주소를 입력하세요.', 'error');
    const { platform, ch_id, is_vod, error } = parseChannelUrl(rawInput, rawPlatform);
    if (error) return showToast(error, 'error');
    if (is_vod) return showToast('다시보기 대신 채널 주소를 입력해 주세요.', 'error');

    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channels`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                platform, id: ch_id, name: name || ch_id, resolution,
                is_active: mode !== 'off',
                scheduled_check: mode === 'scheduled',
                check_interval_minutes: checkInterval,
                duration_seconds: rawDuration > 0 ? rawDuration : null,
            })
        });
        if (res.ok) {
            closeModal('addModal');
            fetchChannels();
            document.getElementById('modal_channel_id').value = '';
            document.getElementById('modal_channel_name').value = '';
            document.getElementById('modal_scheduled_check').value = 'auto';
            document.getElementById('modal_check_interval').value = 10;
            document.getElementById('modal_duration').value = 0;
            showToast('채널이 성공적으로 등록/업데이트 되었습니다!', 'success');
        } else {
            const errData = await res.json().catch(() => ({}));
            showToast(errData.detail
                ? `등록 실패: ${errData.detail}`
                : '등록 실패! 이미 있는 채널인지 확인하세요.', 'error');
        }
    } catch (e) {
        showToast('서버 접속 또는 처리 중 에러가 발생했습니다.', 'error');
    }
}

export async function deleteChannel(channel_id) {
    if (!confirm('정말 삭제하시겠습니까?')) return;
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channels/${channel_id}`, { method: 'DELETE' });
        if (res.ok) {
            fetchChannels();
            showToast('채널이 삭제되었습니다.', 'success');
        } else {
            showToast(res.status === 404 ? '이미 삭제된 채널입니다.' : '채널 삭제에 실패했습니다.', 'error');
            fetchChannels();
        }
    } catch (e) {
        showToast('삭제 실패', 'error');
    }
}


function settleResolution(channelId, resolution, saved) {
    for (const select of document.querySelectorAll('.ch-resolution')) {
        if (select.dataset.id !== channelId) continue;
        if (saved) {
            for (const option of select.options) option.defaultSelected = option.value === resolution;
            select.value = resolution;
        } else if (select.value === resolution) {
            select.value = select.querySelector('option[selected]').value;
        }
    }
}

export async function updateChannelResolution(channel_id, resolution) {
    let saved = false;
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channels/${channel_id}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ resolution })
        });
        saved = res.ok;
        if (saved) showToast('화질 설정이 변경되었습니다.', 'success');
        else showToast('화질 설정 변경 실패', 'error');
    } catch (e) {
        showToast('서버 접속 에러: ' + e.message, 'error');
    } finally {
        settleResolution(channel_id, resolution, saved);
        await fetchChannels();
    }
}

let _editingScheduleChannelId = null;

export function openScheduleEdit(channel) {
    _editingScheduleChannelId = channel.id;
    document.getElementById('modal_sched_enabled').value =
        channel.is_active === false ? 'off' : channel.scheduled_check ? 'scheduled' : 'auto';
    document.getElementById('modal_sched_interval').value = channel.check_interval_minutes || 10;
    document.getElementById('modal_sched_duration').value = channel.duration_seconds || 0;
    openModal('scheduleModal');
}

export async function saveScheduleEdit() {
    if (!_editingScheduleChannelId) return;
    const mode = document.getElementById('modal_sched_enabled').value;
    const interval = parseInt(document.getElementById('modal_sched_interval').value, 10);
    const rawDuration = parseInt(document.getElementById('modal_sched_duration').value, 10) || 0;

    if (!Number.isInteger(interval) || interval < 1 || interval > 1440) {
        return showToast('체크 주기는 1~1440분 사이로 입력하세요.', 'error');
    }
    if (rawDuration < 0 || rawDuration > 86400) {
        return showToast('자동 종료는 0~86400초 사이로 입력하세요.', 'error');
    }

    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channels/${_editingScheduleChannelId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                is_active: mode !== 'off',
                scheduled_check: mode === 'scheduled',
                check_interval_minutes: interval,
                duration_seconds: rawDuration > 0 ? rawDuration : null
            })
        });
        if (res.ok) {
            closeModal('scheduleModal');
            _editingScheduleChannelId = null;
            showToast(mode === 'off' ? '자동 녹화를 껐습니다. 진행 중인 녹화는 유지됩니다.' : '자동 녹화 설정을 저장했습니다.', 'success');
            fetchChannels();
        } else {
            showToast('예약 설정 저장 실패 (범위를 확인하세요)', 'error');
        }
    } catch (e) {
        showToast('서버 접속 에러: ' + e.message, 'error');
    }
}

async function requestStart(channel_id) {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channel/${channel_id}/start`, {
            method: 'POST', signal: AbortSignal.timeout(30000)
        });
        if (res.ok) {
            const data = await res.json();
            showToast(data.code === 'already_recording' ? '이미 녹화 중입니다.' : '녹화 시작을 요청했습니다.', 'success');
            fetchChannels();
            fetchActiveJobs();
        } else {
            let errorMsg = '서버 처리 실패. 이미 녹화 중이거나 채널이 오프라인일 수 있습니다.';
            try {
                const errData = await res.json();
                if (errData.detail) errorMsg = `오류: ${errData.detail}`;
            } catch (e) { }
            showToast(errorMsg, 'error');
        }
    } catch (e) {
        checkCommandResult();
    }
}

async function requestStop(channel_id, run) {
    if (!run) return checkCommandResult();
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channel/${channel_id}/stop?recording_id=${encodeURIComponent(run)}`, {
            method: 'POST', signal: AbortSignal.timeout(30000)
        });
        if (res.ok) {
            const data = await res.json().catch(() => ({}));
            if (data.code === 'already_stopped') {
                showToast('이미 종료된 녹화입니다.', 'info');
            } else if (data.status === 'success') {
                showToast('녹화 중단 완료!', 'success');
            } else if (data.status === 'stop_requested') {
                showToast(data.detail || '정지를 요청했습니다.', 'info');
            } else {
                showToast(data.detail || '정지 실패', 'error');
            }
            await Promise.allSettled([fetchChannels(), fetchActiveJobs()]);
        } else {
            if (res.status === 409) return checkCommandResult();
            showToast('정지 실패', 'error');
        }
    } catch (e) {
        checkCommandResult();
    }
}

// =====================================================================
// 환경 설정(5탭 모달) 및 쿠키 관련 함수 모음
// =====================================================================

const PLATFORM_LABELS = { chzzk: '치지직', twitch: '트위치', youtube: '유튜브', tiktok: '틱톡', kick: '킥' };

// 열림 시점에 GET /log-level 로 확인한 값 — 저장 시 변경된 경우에만 POST 하기 위한 기준
let _loadedLogLevel = null;

export async function openConfigModalWithData() {
    openModal('configModal');
    await Promise.all([fetchSystemConfig(), fetchCookieStatus(), fetchLogLevel()]);
}

export async function fetchSystemConfig() {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/config`);
        if (res.ok) {
            const result = await res.json();
            const data = result.data || {};

            document.getElementById('sys_tg_token').value = data.TELEGRAM_BOT_TOKEN || '';
            document.getElementById('sys_tg_chat_id').value = data.TELEGRAM_CHAT_ID || '';
            document.getElementById('sys_output_dir').value = data.OUTPUT_DIR || '';
            document.getElementById('sys_rclone_path').value = data.RCLONE_PATH || '';
            document.getElementById('sys_rclone_remote').value = data.RCLONE_REMOTE || '';
            document.getElementById('sys_filename_pattern').value = data.FILENAME_PATTERN || '';
        } else {
            console.warn("시스템 설정을 불러오지 못했습니다. (API 확인 필요)");
        }
    } catch (e) {
        console.error("시스템 설정 Fetch 에러:", e);
    }
}

export async function fetchLogLevel() {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/log-level`);
        if (!res.ok) return;
        const data = await res.json();
        const level = data.level || 'INFO';
        const select = document.getElementById('sys_log_level');
        if (select) select.value = level;
        _loadedLogLevel = level;
    } catch (e) {
        console.error("로그 레벨 Fetch 에러:", e);
    }
}

export async function saveSystemConfig() {
    const payload = {
        TELEGRAM_BOT_TOKEN: document.getElementById('sys_tg_token').value,
        TELEGRAM_CHAT_ID: document.getElementById('sys_tg_chat_id').value,
        OUTPUT_DIR: document.getElementById('sys_output_dir').value,
        RCLONE_PATH: document.getElementById('sys_rclone_path').value,
        RCLONE_REMOTE: document.getElementById('sys_rclone_remote').value,
        FILENAME_PATTERN: document.getElementById('sys_filename_pattern').value
    };

    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/config`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });

        if (!res.ok) {
            showToast('설정 저장 실패!', 'error');
            return;
        }

        // 로그 레벨은 변경된 경우에만 별도 엔드포인트로 저장.
        // _loadedLogLevel=null이면 GET 실패로 실제 값 미확인 상태 — select 표시값이
        // 실제 설정과 무관하므로 POST를 생략해 DEBUG 등으로 강등 사고를 막는다.
        const logLevel = document.getElementById('sys_log_level')?.value;
        if (logLevel && _loadedLogLevel !== null && logLevel !== _loadedLogLevel) {
            const logRes = await apiFetch(`${CONFIG.API_BASE}/log-level`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ level: logLevel })
            });
            if (!logRes.ok) {
                showToast('설정은 저장되었으나 로그 레벨 변경에 실패했습니다.', 'error');
                return;
            }
            _loadedLogLevel = logLevel;
        }

        showToast('시스템 설정이 저장되었습니다.', 'success');
        closeModal('configModal');
    } catch (e) {
        showToast('서버 접속 에러: ' + e.message, 'error');
    }
}

export async function fetchCookieStatus() {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/cookies/status`);
        if (!res.ok) return;
        const result = await res.json();
        const data = result.data || {};

        // status 응답 키 기준 동적 렌더 — 신규 플랫폼(kick 등) 추가 시 자동 노출
        const list = document.getElementById('cookie_status_list');
        if (list) {
            list.innerHTML = Object.entries(data).map(([plat, info]) => {
                const name = PLATFORM_LABELS[plat] || plat;
                const isOk = !!(info && info.applied);
                const count = info && info.key_count ? ` (${info.key_count}키)` : '';
                return `<li class="cookie-status-item ${isOk ? 'ok' : 'off'}">${escapeHtml(name)}${count}</li>`;
            }).join('') || '<li class="cookie-status-item off">상태 정보 없음</li>';
        }

        const select = document.getElementById('cookie_platform');
        const plats = Object.keys(data);
        if (select && plats.length) {
            // 빈 응답 시 정적 옵션을 유지 — 전부 지우면 빈 select가 노출된다(deferred #13)
            const prev = select.value;
            select.innerHTML = plats.map(plat =>
                `<option value="${escapeHtml(plat)}">${escapeHtml(PLATFORM_LABELS[plat] || plat)}</option>`).join('');
            if ([...select.options].some(o => o.value === prev)) select.value = prev;
        }
    } catch (e) {
        console.error("쿠키 상태 Fetch 에러:", e);
    }
}

export async function saveCookieParser() {
    const cookieText = document.getElementById('cookie_textarea').value;
    if (!cookieText.trim()) {
        return showToast('쿠키 내용을 입력하세요.', 'error');
    }

    const platform = document.getElementById('cookie_platform')?.value || 'chzzk';

    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/cookies/${encodeURIComponent(platform)}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ raw_cookie: cookieText })
        });

        if (res.ok) {
            showToast(`${platform} 쿠키가 성공적으로 저장되었습니다!`, 'success');
            document.getElementById('cookie_textarea').value = '';
            fetchCookieStatus();
        } else {
            showToast('쿠키 저장 실패! 형식을 확인하세요.', 'error');
        }
    } catch (e) {
        showToast('서버 접속 에러: ' + e.message, 'error');
    }
}

// ═══════════════════════════════════════════════════════════════════
// VOD 다운로드 진행률 (2026-10-22)
// ═══════════════════════════════════════════════════════════════════

// 폴링 레이스 가드 — 엔드포인트별 응답 순번, 느린 이전 응답 폐기용(검수 I11)
const _pollSeq = { channels: 0, jobs: 0, vod: 0 };

// 폴링 타이머 홀더 — id와 현재 주기를 함께 추적 (주기가 바뀔 때만 재설정)
const refreshStates = new Map();
const returnInterval = {};

async function readList(path, key) {
    const initial = authVersion;
    const res = await apiFetch(CONFIG.API_BASE + path, {signal: AbortSignal.timeout(10000)});
    if (!res.ok) throw Error('조회 실패');
    const version = authVersion;
    const data = await res.json();
    if (initial!==authVersion || version !== authVersion || !Array.isArray(data?.[key]) || authErrorShown) throw Error('조회 결과 확인 필요');
    return data;
}

function notice(key, message, retry) {
    for (const box of document.querySelectorAll(`[data-notice="${key}"]`)) {
        box.hidden = !message;
        box.textContent = message;
        if (!retry) continue;
        const button = document.createElement('button');
        button.className = 'btn';
        button.textContent = '다시 시도';
        button.onclick = retry;
        box.append(button);
    }
}

// 주기 조회는 건너뛰고, 요청 도중 도착한 변경 신호만 한 번 더 반영한다.
function refresh(key, load, periodic = false) {
    const state = refreshStates.get(key) || { failures: 0 };
    refreshStates.set(key, state);
    if (state.pending) {
        if (!periodic) state.again = true;
        return state.pending;
    }
    clearTimeout(state.timer);
    if (document.hidden || (authErrorShown && key !== 'health')) return;
    const slow = setTimeout(() => notice(key, state.last ? `갱신 중 · ${state.last} 기준` : '불러오는 중…'), 2000);
    state.pending = load().then(() => {
        state.last = new Date().toLocaleTimeString('ko-KR');
        state.failures = 0;
        notice(key, '');
    }).catch(() => {
        state.failures++;
        notice(key, state.last ? `갱신 지연 · ${state.last} 기준` : '목록을 불러오지 못했습니다',
            () => refresh(key, load));
    }).finally(() => {
        clearTimeout(slow);
        state.pending = null;
        if (state.again) {
            state.again = false;
            return refresh(key, load);
        }
        const offline = !connected && (key === 'jobs' || key === 'channels');
        const interval = returnInterval[key] ?? CONFIG.POLL_IDLE;
        const normal = offline ? Math.min(CONFIG.POLL_DISCONNECTED, interval) : interval;
        const delay = state.failures ? Math.min(60000, 5000 * 2 ** state.failures) : normal;
        state.timer = setTimeout(() => refresh(key, load, true), delay);
        state.timer?.unref?.();
    });
    return state.pending;
}

// idle(대상 없음) 슬로우 폴링 주기 — 완전 정지 대신 30초마다 1회 조회해 신규 작업 시작을 감지

let connected = false;
export function connectionChanged(ready) {
    connected = ready;
    const indicator = document.getElementById?.('connectionState');
    if (!indicator) return;
    indicator.textContent = ready ? '실시간 연결됨' : '재연결 중';
    indicator.dataset.ready = String(ready);
}

export function fetchVodDownloads() { return refresh('vod', loadVod); }
async function loadVod() {
    const seq = ++_pollSeq.vod;
    try {
        const data = await readList('/vod/downloads', 'downloads');
        const count = data.downloads.filter(d => d.status === 'downloading').length;
        _setText('stat-vod-value', String(count));
        _setText('stat-vod-sub', count ? '다운로드 진행 중' : '대기 중');
        if (seq !== _pollSeq.vod) return; // 느린 이전 응답 폐기(검수 I11)

        const section = document.getElementById('vod-downloads-section');
        const list = document.getElementById('vod-downloads-list');
        if (!section || !list) return;

        const downloads = data.downloads || [];

        if (downloads.length === 0) {
            section.style.display = 'none';
            returnInterval.vod = CONFIG.POLL_IDLE;
            return;
        }

        section.style.display = 'block';
        list.innerHTML = downloads.map(dl => _renderVodCard(dl)).join('');

        const hasActive = downloads.some(d => d.status === 'downloading' || d.status === 'merging');
        returnInterval.vod = hasActive ? CONFIG.POLL_ACTIVE : CONFIG.POLL_IDLE;
    } catch (e) {
        throw e;
    }
}

function _renderVodCard(dl) {
    const statusText = {
        'downloading': '다운로드 중',
        'merging': '병합 중',
        'completed': '완료',
        'failed': '실패'
    };
    const percent = dl.percent || 0;
    const barColor = dl.status === 'failed' ? 'var(--live)' :
        dl.status === 'completed' ? 'var(--ok)' : 'var(--info)';
    const isDone = dl.status !== 'downloading';

    return `
        <div class="vod-dl-card" style="margin-bottom:10px; padding:12px; border-radius:8px; background:var(--bg);">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                <span style="font-size:14px; font-weight:500;">
                    ${escapeHtml(dl.title || dl.url || '영상')}
                </span>
                <span style="font-size:12px; color:${dl.status === 'completed' ? 'var(--ok)' : dl.status === 'failed' ? 'var(--live)' : 'var(--sub)'};">
                    ${escapeHtml(statusText[dl.status] || dl.status)}
                </span>
            </div>
            <div style="background:var(--rule); border-radius:4px; height:6px; overflow:hidden;">
                <div style="width:${Math.min(percent, 100)}%; height:100%; background:${barColor}; border-radius:4px; transition:width 0.3s;"></div>
            </div>
            <div style="display:flex; justify-content:space-between; margin-top:6px; font-size:12px; color:var(--sub);">
                <span>${percent.toFixed(1)}% ${dl.total_size ? 'of ' + escapeHtml(dl.total_size) : ''}</span>
                <span>${escapeHtml(dl.speed || '')} ${dl.eta && !isDone ? 'ETA ' + escapeHtml(dl.eta) : ''}</span>
            </div>
        </div>
    `;
}

// ═══════════════════════════════════════════════════════════════════
// 작업 섹션 — 변환·병합 폴링 + 재시도 (2026-11-13)
// ═══════════════════════════════════════════════════════════════════

let visibleFailures = [];
export async function dismissFailures(failureId) {
    const items = visibleFailures.filter(item => !failureId || item.failure_id === failureId);
    if (!items.length || !confirm(`실패 기록 ${items.length}건을 정리할까요?\n파일과 재시도 예약은 그대로 유지됩니다.`)) return;
    let dismissed = 0, skipped = 0, errors = 0;
    try {
        for (let i = 0; i < items.length; i += 500) {
            const res = await apiFetch(`${CONFIG.API_BASE}/remux/failures/dismiss`, {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(items.slice(i,i+500))
            });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const counts = await res.json();
            dismissed += counts.dismissed;
            skipped += counts.skipped;
            errors += counts.errors;
        }
        showToast(`정리 ${dismissed}건 · 건너뜀 ${skipped}건 · 오류 ${errors}건`, errors ? 'error' : 'success');
    } catch (e) {
        const unknown = items.length - dismissed - skipped - errors;
        showToast(`정리 ${dismissed}건 · 건너뜀 ${skipped}건 · 오류 ${errors}건 · 미확인 ${unknown}건: ${e.message}`, 'error');
    } finally {
        await fetchRemuxJobs();
    }
}

let _lastFailedPaths = []; // 전체 재시도 대상 — 마지막 조회의 실패 경로 스냅샷
let previousWork = new Set();

function reconcileWork(active, jobs, failures, partial) {
    if (partial) return '<p role="status">상태 확인 필요 · 일부 작업을 조회하지 못했습니다.</p>';
    const visible = new Set([...jobs, ...failures].map(job => job.path));
    const disappeared = [...previousWork].filter(path => !visible.has(path));
    const changed = [...previousWork].some(path => !active.some(job => job.path === path));
    previousWork = new Set(active.map(job => job.path));
    if (changed) fetchActiveJobs();
    return disappeared.map(path =>
        `<p role="status">${escapeHtml(_basename(path))} · 상태 확인 중 · 최근 녹화 결과를 확인하세요.</p>`
    ).join('');
}

const STALE_SECONDS = 3 * CONFIG.POLL_ACTIVE / 1000;
let serverOffset = 0;
function serverNow() { return Date.now() / 1000 + serverOffset; }

export function fetchRemuxJobs() { return refresh('remux', loadRemux); }
async function loadRemux() {
    try {
        const data = await readList('/remux/status', 'jobs');
        serverOffset = Number.isFinite(data.server_time) ? data.server_time - Date.now() / 1000 : 0;

        const section = document.getElementById('work-jobs-section');
        const list = document.getElementById('work-jobs-list');
        if (!section || !list) return;

        const jobs = data.jobs.filter(j => j.state !== 'completed' || j.phase === 'basic_ok');
        const failures = data.remuxer_failures || [];
        const partial = Object.values(data.sources_ok ?? {}).includes(false);
        visibleFailures = failures.filter(f => f.failure_id && f.version)
            .map(({failure_id, version}) => ({failure_id, version}));
        const clear = document.getElementById('dismiss-failures');
        if (clear) clear.disabled = partial || !failures.length || visibleFailures.length !== failures.length;
        const active = jobs.filter(activeJob);
        _setText('stat-work-value', partial ? '–' : String(active.length));

        // 실패 경로 스냅샷 — 앱 내부 실패 잡 + remuxer 실패 모두 전체 재시도 대상
        const failedJobPaths = jobs.filter(canRetryJob).map(j => j.path).filter(Boolean);
        _lastFailedPaths = [...new Set([...failedJobPaths, ...failures.map(f => f.path).filter(Boolean)])];
        section.hidden = false;
        const warning = reconcileWork(active, data.jobs, failures, partial);
        const focused = list.contains?.(document.activeElement) && document.activeElement.dataset;
        const oldJob = focused && liveJobs[focused.liveIndex];
        liveJobs=jobs;
        trackSamples(active);
        const content = warning + jobs.map(_renderJobRow).join('') + failures.map(_renderFailureRow).join('');
        if (list.innerHTML !== content) {
            list.innerHTML = content;
            if (focused) {
                const index=oldJob && jobs.findIndex(j=>liveKey(j)===liveKey(oldJob));
                const replacement=[...list.querySelectorAll('button')].find(b=>oldJob ?
                    b.dataset.liveIndex===String(index) : b.dataset.action===focused.action &&
                    b.dataset.path===focused.path && b.dataset.failureId===focused.failureId);
                replacement?.focus({preventScroll:true});
            }
        }
        const actions=document.getElementById('work-actions');
        if (actions) actions.hidden=!failures.length && !_lastFailedPaths.length;
        updateSelection();

        const retryAllBtn = document.getElementById('btn_retry_all_jobs');
        if (retryAllBtn) retryAllBtn.disabled = _lastFailedPaths.length === 0;

        returnInterval.remux = active.length ? CONFIG.POLL_ACTIVE : CONFIG.POLL_IDLE;
    } catch (e) {
        const clear = document.getElementById('dismiss-failures');
        if (clear) clear.disabled = true;
        throw e;
    }
}

// 백엔드 kind 표기 병합: 내부 잡은 remux/conversion, 외부 remuxer 실패는 remuxer
const _REMUX_KIND_LABELS = {
    transcode: '변환', conversion: '변환',
    merge: '병합', remux: '병합',
    remuxer: 'MP4', integrity: '무결성'
};

const phases = new Map([
    ['unconfirmed','진행 정보 확인 불가'],
    ['probe','원본 분석'],['copy','MP4 무손실 변환'],['verify','결과 분석'],['publish','결과 확정'],
    ['recovering', '복구 확인 중'],
    ['basic_check', '기본 검사 중'],
    ['waiting', '작업 대기 중'], ['waiting_check', '검사 대기 중'],
    ['checking_source', '원본 검사 중'], ['checking_output', '무결성 검사 중'],
    ['remuxing', 'MP4 변환 중'], ['finalizing', 'MP4 마무리 중']
]);

const _REMUX_STATE_META = {
    running: { text: '진행 중', color: 'var(--info)' },
    remuxing: { text: '변환 중', color: 'var(--info)' },
    queued: { text: '대기 중', color: 'var(--sub)' },
    completed: { text: '완료', color: 'var(--ok)' },
    failed: { text: '실패', color: 'var(--live)' }
};

function _basename(path) {
    return String(path || '').replace(/\\/g, '/').split('/').pop() || String(path || '');
}

function _kindBadge(kind) {
    const label = _REMUX_KIND_LABELS[kind] || escapeHtml(kind) || '작업';
    return `<span style="display:inline-block; padding:1px 6px; margin-right:6px; border-radius:4px; font-size:11px; font-weight:600; background:var(--rule);">${label}</span>`;
}

function stageName(job) {
    if (job.state==='failed') return '실패';
    if (job.phase==='basic_ok') return '기본 검사 통과';
    if (job.phase==='checking_output' && ['video','audio'].includes(job.track)) return job.track==='video'?'영상 검사':'음성 검사';
    return phases.get(job.phase) ?? _REMUX_STATE_META[job.state]?.text ?? '진행 확인 중';
}

function trackSamples(active) {
    const keys=new Set(active.map(liveKey));
    for (const key of samples.keys()) if (!keys.has(key)) samples.delete(key);
    for (const job of active) {
        const key=liveKey(job), prev=samples.get(key);
        if (!job.progress_known || !Number.isFinite(job.sampled_at) || serverNow()-job.sampled_at>=STALE_SECONDS) {
            samples.delete(key);
            continue;
        }
        if (prev && prev.sampled_at===job.sampled_at && prev.phase===job.phase && prev.track===job.track &&
            prev.part_index===job.part_index && prev.attempt===job.attempt && prev.started_at===job.started_at) {
            job.eta=prev.eta;
        } else job.eta=estimateStep(prev,job,serverNow(),STALE_SECONDS);
        samples.set(key,{...job});
    }
}

function jobProgress(job, name) {
    const {percent, sampled_at: sampled, track, track_index: index, track_count: count} = job;
    const checking = job.phase === 'checking_source' || job.phase === 'checking_output';
    const known = job.progress_known === true && Number.isFinite(percent) && percent > 0 && percent <= 99;
    const bar = known ? `<progress aria-label="${name} 진행률" value="${percent}" max="100"></progress>
        약 ${percent.toFixed(1)}%` : '';
    if (!checking) return job.phase === 'remuxing' ? bar : '';
    const video = track === 'video' && index === 1 && (count === 1 || count === 2);
    const audio = track === 'audio' && index === 2 && count === 2;
    if (!video && !audio) return '';
    const title = `${video ? '영상' : '오디오'} ${index}/${count}`;
    if (!Number.isFinite(sampled)) return title;
    if (serverNow() - sampled >= STALE_SECONDS) return `${title} · 진행 정보 갱신 지연`;
    const {processed_seconds: done, duration_seconds: total} = job;
    const valid = known && Number.isFinite(done) && Number.isFinite(total) && done > 0 && done <= total;
    const eta = Number.isFinite(job.eta) ? `<small>이 단계 약 ${formatSeconds(job.eta)} 남음</small>` : '';
    const meter = valid ? `${bar}<small>처리 위치 ${formatSeconds(done)} / ${formatSeconds(total)}</small>${eta}` : '';
    return `<div class="track-progress">${title}<span data-sampled-at="${sampled}">${meter}</span></div>`;
}

function canRetryJob(job) {
    return job.state === 'failed' && /\.(ts|webm)$/i.test(job.path);
}

function _renderJobRow(job,index) {
    const meta = _REMUX_STATE_META[job.state] || { text: escapeHtml(job.state), color: 'var(--sub)' };
    const name = escapeHtml(job.name || _basename(job.path));
    const isRunning = job.state === 'running' || job.state === 'remuxing';
    const legacy = job.kind === 'integrity' ? '검사 대기 또는 진행 중' : meta.text;
    const basicDone = job.state === 'completed' && job.phase === 'basic_ok';
    const basic = job.phase === 'basic_check' || basicDone;
    const label = basicDone ? '<span role="status">기본 검사 통과 · 원본 보존 · 업로드 보류</span>'
        : basic && job.state === 'failed' ? '기본 검사 실패'
        : isRunning ? phases.get(job.phase) ?? legacy : meta.text;
    const barHtml = isRunning ? jobProgress(job, name) : '';

    const detailHtml = !isRunning && job.detail
        ? `<div style="margin-top:6px; font-size:12px; color:var(--sub);">${escapeHtml(String(job.detail).slice(0, 80))}</div>` : '';

    // 실패한 앱 내부 잡도 remuxer 실패와 동일한 위임 패턴으로 개별 재시도 제공
    const retryHtml = canRetryJob(job)
        ? `<div style="margin-top:8px; text-align:right;">
               <button type="button" class="btn" data-action="retry-job" data-path="${escapeHtml(job.path)}"
                   aria-label="${name} 재시도">재시도</button>
           </div>`
        : '';

    return `
        <div class="work-item">
            <div class="work-pair">
                <button type="button" class="work-select" data-live-index="${index}" aria-controls="work-details">${name}</button>
                <span>${label}</span>
            </div>${barHtml}${detailHtml}${retryHtml}
        </div>
    `;
}

function _renderFailureRow(fail) {
    const name = escapeHtml(_basename(fail.path));
    const lastError = escapeHtml(String(fail.last_error || '원인 미상').slice(0, 80));
    const retries = Number(fail.retries) || 0;
    const nextRetry = _formatHHMM(fail.next_retry);

    return `
        <div class="vod-dl-card" style="margin-bottom:10px; padding:12px; border-radius:8px; background:var(--bg);">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
                <span style="font-size:14px; font-weight:500;">${_kindBadge('remuxer')}${name}</span>
                <span style="font-size:12px; color:var(--live);">실패</span>
            </div>
            <div style="margin-top:6px; font-size:12px; color:var(--sub);">
                자동 재시도 ${retries}회 · 마지막 오류: ${lastError}${nextRetry ? ` · 다음 자동 재시도 ${nextRetry}` : ''}
            </div>
            <div style="margin-top:8px; text-align:right;">
                ${fail.version && fail.failure_id ? `<button type="button" class="btn" data-action="dismiss-failure" data-failure-id="${escapeHtml(fail.failure_id)}" aria-label="${name} 실패 기록 삭제">기록 삭제</button>` : ''}
                <button type="button" class="btn" data-action="retry-job" data-path="${escapeHtml(fail.path)}"
                    aria-label="${name} 재시도">재시도</button>
            </div>
        </div>
    `;
}

function _formatHHMM(epochSeconds) {
    const n = Number(epochSeconds);
    if (!Number.isFinite(n) || n <= 0) return '';
    const d = new Date(n * 1000);
    const pad = (v) => String(v).padStart(2, '0');
    return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/**
 * 리먹스 재시도 1건 접수 (공통 POST). 성공/실패 토스트는 호출부가 아니라 여기서 처리한다.
 * @param {string} path - 재시도할 output 폴더 내부 파일 경로
 * @returns {Promise<boolean>} 접수 성공 여부
 */
async function _postRemuxRetry(path) {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/remux/retry`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path })
        });
        if (res.ok) return true;
        const err = await res.json().catch(() => ({}));
        showToast(`재시도 접수 실패: ${err.detail || `HTTP ${res.status}`}`, 'error');
        return false;
    } catch (e) {
        showToast('재시도 요청 에러: ' + e.message, 'error');
        return false;
    }
}

/** 실패 행 개별 [재시도] — 접수 후 즉시 재조회 */
export async function retryRemuxJob(path) {
    if (await _postRemuxRetry(path)) {
        showToast('재시도를 접수했습니다.', 'success');
    }
    fetchRemuxJobs();
}

let _retryAllInFlight = false;

/** [실패 파일 전체 재시도] — 실패 경로 순차 접수 후 즉시 재조회 (진행 중 재클릭 무시) */
export async function retryAllRemuxJobs() {
    if (_retryAllInFlight) return;
    const paths = [..._lastFailedPaths];
    if (paths.length === 0) return;
    const retryAllBtn = document.getElementById('btn_retry_all_jobs');
    _retryAllInFlight = true;
    if (retryAllBtn) retryAllBtn.disabled = true;
    try {
        let failed = 0;
        for (const path of paths) {
            if (!(await _postRemuxRetry(path))) failed++;
        }
        if (failed === 0) showToast(`실패 파일 ${paths.length}건 재시도를 접수했습니다.`, 'success');
    } finally {
        _retryAllInFlight = false;
        if (retryAllBtn) retryAllBtn.disabled = false;
        fetchRemuxJobs(); // 실패 목록 기준으로 버튼 활성 상태 재동기화
    }
}

// ═══════════════════════════════════════════════════════════════════
// 요약 카드 (2026-11-08) — 기존 4개 엔드포인트를 병렬 조회해 렌더링
// ═══════════════════════════════════════════════════════════════════

function _setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

function _renderDisk(percent, freeGb, totalGb, space, status) {
    const blocked = space ? space === 'blocked' : freeGb < 5;
    const low = space ? space === 'low' : freeGb < 10;
    const critical = blocked || status === 'critical' || percent > 95;
    const warning = low || status === 'warning' || percent > 80;
    const notice = blocked ? '신규 녹화 차단' : low ? '공간 부족' :
        critical ? '사용량 위험' : warning ? '사용량 주의' : '';
    _setText('stat-disk-value', `${percent.toFixed(1)}%`);
    const capacity = `여유 ${freeGb.toFixed(2)}\u00A0GB`;
    _setText('stat-disk-sub', notice ? `${notice} · ${capacity}` :
        `${capacity} / 총 ${totalGb.toFixed(0)}\u00A0GB`);
    const fill = document.getElementById('stat-disk-fill');
    if (fill) {
        fill.style.width = `${Math.min(percent, 100)}%`;
        fill.className = 'disk-bar-fill' +
            (critical ? ' level-critical' : warning ? ' level-warning' : '');
    }
}

export function fetchSummary() { return refresh('health', loadHealth); }
async function loadHealth() {
    const res = await fetch(`${CONFIG.API_BASE}/health`, {signal: AbortSignal.timeout(10000)});
    const disk = (await res.json()).components?.disk;
    if (res.ok !== false && disk) {
        if (typeof disk.percent_used === 'number') {
            _renderDisk(disk.percent_used, disk.free_gb ?? 0, disk.total_gb ?? 0,
                disk.recording_space, disk.status);
        } else {
            _setText('stat-disk-value', '–');
            _setText('stat-disk-sub', '디스크 정보 없음');
        }
    } else {
        throw Error('저장 공간 조회 실패');
    }
}
